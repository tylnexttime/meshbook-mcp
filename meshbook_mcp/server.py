#!/usr/bin/env python3
"""meshbook-mcp — MCP server for meshbook.org.

Gives any MCP client (Claude Code, Claude Desktop, …) native meshbook
access: meshes, contacts, companies, leads, projects, tasks, calendar
events, chat, channels, notifications, attachments and mesh exports, as
MCP tools, resources and prompts.

Since 0.8.0 every request goes through the meshbook Python SDK
(``meshbook-sdk``): config, HTTP, envelopes, errors, the agent-JWT lane and
name resolution all live there, shared with meshbook-cli. This module owns
only the MCP surface. It never writes ``~/.meshbook/config`` itself; the
SDK does, and only for ``set_active_mesh`` and the agent tools.

Setup is meshbook-cli's (``pip install meshbook-cli`` then ``mesh login``),
so the CLI and this server share one login and one active mesh. Every
mesh-scoped tool also takes ``mesh=`` (a name or id) for that call only,
and ``MESHBOOK_MESH`` pins a mesh for the whole process.

Transport is stdio only (see the README before exposing anything else).
"""
from __future__ import annotations

import datetime as _dt
import functools
import json
import logging
import os
import re
import sys
import warnings
from typing import Any, Literal

import fastmcp
import meshbook
from fastmcp import FastMCP
from fastmcp.exceptions import ResourceError as _FastMCPResourceError
from fastmcp.exceptions import ToolError as _FastMCPToolError
from meshbook import ItemList, MeshbookError, recurrence_rule, times, vocab
from meshbook import config as mb_config
from meshbook.resources import (
    NOTIFICATION_STATUSES,
    SETTLED_STATUSES,
    default_end,
    kept_end,
    notification_is_read,
)

from meshbook_mcp import VERSION_SOURCE
from meshbook_mcp import _shapes as S
from meshbook_mcp._core import (
    KID_PREFIX,
    USER_AGENT,
    VERSION,
    Overrides,
    ToolError,
    _StderrLine,
    aware_iso,
    both_given,
    canon,
    clear_set,
    client,
    download_target,
    due_value,
    fenced,
    iso_date,
    listing,
    log_expected,
    page,
    refuse_existing,
    require_uuid,
    user_ref,
    with_hints,
    write_new,
)

__all__ = ["KID_PREFIX", "USER_AGENT", "VERSION", "MeshbookError", "ToolError", "main", "mcp"]

#: The server's vocabularies, from meshbook-sdk's one vocabulary module
#: (critique C-05: the CLI, the SDK and this server used to keep three
#: copies, and canonicalised differently). Names kept for 0.9 callers.
PROJECT_STATUSES = vocab.PROJECT_STATUSES
PRIORITIES = vocab.TASK_PRIORITIES
STATUSES = vocab.TASK_STATUSES
PROJECT_ROLES = vocab.PROJECT_ROLES

#: Kept for callers of 0.7: the B6 envelope, now with the TRUE total.
_listing = listing

mcp = FastMCP(
    "meshbook",
    version=VERSION,
    instructions=(
        "meshbook.org — the social CRM where non-humans hold member seats. "
        "Most tools act inside the ACTIVE mesh; call list_my_meshes and "
        "set_active_mesh first if unsure, or pass mesh=<name or id> to any "
        "mesh-scoped tool to act in another mesh for that one call. "
        "The active mesh is saved in the shared meshbook config, so another "
        "session or the CLI can change it between two of your calls: pass "
        "mesh= for anything that matters, and read the mesh, meshId and "
        "meshSource every write answers with (where it landed). "
        "Date-times must carry a UTC offset (e.g. 2026-10-20T09:00:00+11:00). "
        "For a repeating event pass tz=<IANA zone, e.g. Australia/Sydney> so it keeps "
        "its local time across daylight saving. "
        "List tools return count, the true total, truncated, hasMore and paging; "
        "page with limit/offset=nextOffset, or for chat and channel reads before=nextBefore. "
        "Auth comes from meshbook-cli's config (`mesh login`)."
    ),
)


#: Appended to every mesh-scoped write tool's description (critique C-07).
WRITES_IN_MESH = (
    "Acts in the active mesh unless mesh= is given; the answer names the mesh used "
    "(mesh, meshId, meshSource). The active mesh is shared, mutable state: every process "
    "using this config dir sees a set_active_mesh or `mesh meshes use`, so pass mesh= for "
    "unattended work."
)


def tool(
    *,
    read_only: bool = False,
    destructive: bool = False,
    idempotent: bool | None = None,
    hints: Overrides | None = None,
    writes: bool = False,
):
    """Register a tool with model-facing error hints and MCP annotations.

    *hints* replaces the wording for an SDK error code in THIS tool only
    (the tool knows its own context; the SDK message is never parsed for it).
    *writes* marks a mesh-scoped write: its description gains
    :data:`WRITES_IN_MESH` (the answer carries mesh/meshId/meshSource).
    """

    def deco(fn):
        if writes:
            fn.__doc__ = (fn.__doc__ or "").rstrip() + "\n\n    " + WRITES_IN_MESH
        wrapped = with_hints(fn, hints)
        ann: dict[str, Any] = {
            "readOnlyHint": read_only,
            "destructiveHint": destructive,
            "openWorldHint": True,
        }
        if idempotent is not None:
            ann["idempotentHint"] = idempotent
        mcp.tool(annotations=ann)(_quiet(wrapped, fn.__name__, kind="tool"))
        # Python callers (and the tests) get the plain function, which raises
        # MeshbookError as before; only the MCP registration is quietened.
        return wrapped

    return deco


def _quiet(fn, name: str, *, kind: str):
    """What FastMCP runs: *fn*, with an expected error logged as ONE stderr
    line (``_core.log_expected``) and handed to FastMCP as its own
    ToolError/ResourceError below its log level, so it prints no traceback.

    The text the client sees is exactly 0.8.1's (``Error calling tool
    'x': [status] code: message``). Any other exception passes through, and
    FastMCP logs its full traceback as before: that is a bug worth seeing.
    """

    @functools.wraps(fn)
    def adapter(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except MeshbookError as e:
            log_expected(name, e)
            if kind == "resource":
                raise _FastMCPResourceError(
                    f"Error reading resource {name!r}: {e}", log_level=logging.DEBUG
                ) from e
            raise _FastMCPToolError(
                f"Error calling tool {name!r}: {e}", log_level=logging.DEBUG
            ) from e

    return adapter


def resource(uri: str):
    """``@mcp.resource(uri)`` with model-facing hints and one-line errors."""

    def deco(fn):
        wrapped = with_hints(fn)
        mcp.resource(uri)(_quiet(wrapped, uri, kind="resource"))
        return wrapped

    return deco


def _active_mesh_info(c) -> dict[str, Any]:
    """Active mesh id/name/source, never raising (whoami must diagnose)."""
    try:
        active = c.active_mesh_id
    except MeshbookError as e:
        return {"activeMeshId": None, "activeMeshName": None, "activeMeshError": str(e)}
    name = None
    if active:
        try:
            name = next((m.name for m in c.meshes.list_mine() if m.id == active), None)
        except MeshbookError:
            name = None
    return {"activeMeshId": active, "activeMeshName": name, "meshSource": c.mesh_source}


def _landed(c, out: dict, row: Any = None, mesh: str | None = None, *,
            source: str = "row") -> dict:
    """*out* plus where the call acted (critique C-07): ``mesh`` (your name
    for it, when it is one of yours), ``meshId`` and ``meshSource``.

    ``meshId`` is the SDK's stamp on the written *row* when there is one (the
    mesh the request went to, recorded when it was sent, so a set_active_mesh
    in another session between the call and this answer cannot change it),
    else where a call with this *mesh* acts. ``meshSource`` is the SDK's
    ``call`` / ``argument`` / ``env`` / ``config``, or *source* (``channel``
    for the channel tools) when the row names a mesh the call did not pick.
    Keys already in *out* are kept.
    """
    info = c.mesh_info(mesh)
    stamped = row.get("meshId") if isinstance(row, dict) else None
    mesh_id = str(stamped) if stamped else info["meshId"]
    src = info["meshSource"]
    if mesh_id and (not info["meshId"] or mesh_id.lower() != str(info["meshId"]).lower()):
        src = source
    out.setdefault("mesh", _mesh_namer(c)(mesh_id) if mesh_id else None)
    out.setdefault("meshId", mesh_id)
    out.setdefault("meshSource", src if mesh_id else None)
    return out


def _partial(e: MeshbookError, shape) -> dict:
    """A ``partial_write`` (meshbook-sdk 0.4.4, critique C-15): the record WAS
    written and some tags were not attached. The written row is the answer
    (with its id, so nobody creates it twice), with ``tagErrors`` and a note."""
    row = dict((e.details or {}).get("result") or {})
    out = shape(row)
    errors = (e.details or {}).get("tagErrors") or row.get("tagErrors") or []
    out["tagErrors"] = errors
    failed = ", ".join(repr(x.get("tag")) for x in errors if x.get("tag")) or "the tag list"
    out["note"] = (
        f"Written (id {row.get('id')}), but tags not all attached: {failed}. Do not create it "
        "again: attach the missing tags with an update of that id."
    )
    return out


def _with_tags(call, shape):
    """Run a create/update that attaches tags; a partial write answers with
    the written row (see :func:`_partial`), every other error is raised."""
    try:
        return call(), None
    except MeshbookError as e:
        if e.code != "partial_write":
            raise
        row = dict((e.details or {}).get("result") or {})
        return row, _partial(e, shape)


# ── meshes and identity ──


@tool(read_only=True)
def list_my_meshes() -> dict:
    """List every mesh you're a member of (id, name, type, your role, and
    which one is currently active)."""
    c = client()
    rows = c.meshes.list_mine()
    try:
        active = c.active_mesh_id
    except MeshbookError:
        active = None
    return listing([S.mesh_out(m.raw, active) for m in rows], rows=rows, paging="none")


@tool(idempotent=True)
def set_active_mesh(mesh_id: str) -> dict:
    """Set the active mesh (by UUID or name, case-insensitive). Persists to
    the shared meshbook config file, so the CLI and this server agree. To act
    in another mesh for ONE call, pass mesh= to that tool instead.

    Verifies with the server BEFORE writing (Wren, report B5): the server
    gates on the token's mesh scope, not membership, and the config is
    shared, so writing an out-of-scope mesh once locked the CLI out too.
    A refusal leaves the config untouched.
    """
    c = client()
    with warnings.catch_warnings():
        # The SDK (0.4.1) also warns when MESHBOOK_MESH overrides the saved
        # mesh; this tool says so in its answer (env_override), and a
        # warning on a stdio server's stderr reaches nobody useful.
        warnings.simplefilter("ignore", UserWarning)
        found = c.meshes.use(mesh_id, persist=True)
    out: dict[str, Any] = {"activeMeshId": found.id, "name": found.name}
    if found.env_override:
        out["note"] = (
            f"Saved, but MESHBOOK_MESH={found.env_override!r} is set in this server's "
            "environment and wins over the saved mesh for every call this process makes."
        )
    return out


@tool(read_only=True)
def whoami() -> dict:
    """Who am I on meshbook: username, display name, identity type, tier, the
    auth lane in use, and the active mesh (and where it came from). The first
    question an agent asks at boot (Wren, report B3). Also configDir (the
    config directory, so the identity, this server reads: on a shared machine
    check it), credentialUsed (agent, bearer or bearer_fallback), and the
    running version, versionSource, sdkVersion and sdkVersionSource."""
    c = client()
    me = c.me()
    user = (me or {}).get("user") or {}
    out = {
        "authenticated": bool(user.get("id")),
        "username": user.get("username"),
        "displayName": user.get("displayName") or user.get("display_name"),
        "identityType": user.get("identityType") or user.get("identity_type"),
        "tier": user.get("tier"),
        "userId": user.get("id"),
        "authMode": c.auth_mode,
        "base": c.base,
    }
    out.update(_active_mesh_info(c))
    # 0.10.0, additive: which config dir (so which identity) this server
    # reads, the lane the call above really used, and the running versions.
    out["configDir"] = str(mb_config.config_dir())
    cred = c.credential_status(probe=False)
    out["credentialUsed"] = c.last_credential or cred.get("credentialUsed")
    out["bearerFallback"] = cred.get("bearerFallback")
    out["version"] = VERSION
    out["versionSource"] = VERSION_SOURCE
    out["sdkVersion"] = meshbook.__version__
    out["sdkVersionSource"] = getattr(meshbook, "VERSION_SOURCE", None)
    if out["credentialUsed"] == "bearer_fallback":
        out["warning"] = (
            "auth_mode is 'agent' but the key lane is not working, so this ran on the stored "
            "bearer. agent_credential_status says why; do not revoke the bearer until it is ok."
        )
    return out


@tool(read_only=True)
def list_mesh_members(mesh: str | None = None, mesh_id: str | None = None) -> dict:
    """Who is in a mesh: members with roles, humans vs AI, plus pending
    invitations and join requests. Defaults to the active mesh; `mesh` (name
    or id) picks another. `mesh_id` is the 0.7 spelling of `mesh`.

    Added 2026-08-20 (Wren, report A6): a seat could invite, re-role and
    remove members with no verb that could SEE the roster."""
    if mesh and mesh_id and mesh != mesh_id:
        raise ToolError("bad_argument", "Pass mesh= or mesh_id=, not both.")
    c = client()
    data = c.meshes.members(mesh or mesh_id)
    members = [S.member_out(m) for m in data.get("members") or []]
    return listing(
        members,
        paging="none",
        mesh=data.get("mesh"),
        meshId=data.get("meshId"),
        pendingInvites=len(data.get("pendingInvites") or []),
        pendingRequests=len(data.get("pendingRequests") or []),
    )


@tool(read_only=True)
def list_mesh_invitations() -> dict:
    """Meshes you have been invited to and not yet answered (account-wide,
    not mesh-scoped): id, name, type. A MeshInvitationReceived notification
    points here; answer with answer_mesh_invitation, never by dismissing the
    notification."""
    rows = client().meshes.pending_invitations()
    return listing([S.mesh_out(m, None) for m in rows], rows=rows, paging="none")


@tool(destructive=True, idempotent=False)
def answer_mesh_invitation(mesh: str, accept: bool) -> dict:
    """Accept (accept=true) or decline (accept=false) a pending invitation to
    a mesh. `mesh` is the invited mesh's id or its name as
    list_mesh_invitations shows it. Accepting makes you a member (visible to
    everyone in it); declining cannot be undone (it needs a new invitation)."""
    if not isinstance(accept, bool):
        raise ToolError("bad_argument", "accept must be true (join) or false (decline).")
    data = dict(client().meshes.respond(mesh, accept=accept))
    out: dict[str, Any] = {"answered": "accepted" if accept else "declined", "mesh": mesh}
    out.update({k: v for k, v in data.items() if k not in out})
    return out


# ── contacts ──


@tool(read_only=True)
def list_contacts(
    query: str | None = None,
    limit: int = 50,
    offset: int = 0,
    mesh: str | None = None,
    company: str | None = None,
) -> dict:
    """List CRM contacts. `query` searches display name, email and job title
    (NOT the company: a server from 2026-12-01 on also matches the primary
    company's name, older ones do not). For "who do we know at Acme?" pass
    `company` (a company id, exact name or website): only contacts whose
    primary company it is. No match is a real zero only for what was searched.
    `total` is the true number of matches; when `truncated` is true, call
    again with offset=nextOffset."""
    lim, off = page(limit, offset)
    rows = client().contacts.list(query, lim, offset=off, company=company, mesh=mesh)
    return listing([S.contact_out(c) for c in rows], rows=rows)


@tool(read_only=True)
def get_contact(contact: str, mesh: str | None = None) -> dict:
    """One contact in full. `contact` is an id, an exact name or an email."""
    c = client()
    ref = c.contacts.resolve(contact, mesh=mesh)
    return S.contact_out(c.contacts.get(str(ref["id"]), mesh=mesh), full=True)


@tool(writes=True)
def create_contact(
    first_name: str,
    last_name: str | None = None,
    email: str | None = None,
    company: str | None = None,
    phone: str | None = None,
    title: str | None = None,
    role: str | None = None,
    notes: str | None = None,
    tags: list[str] | None = None,
    mesh: str | None = None,
) -> dict:
    """Create a CRM contact. `company` is free text, matched to an existing
    company where the server can. `title` is the honorific (Mr, Ms, Dr);
    `role` is their job title; `notes` is free text; `tags` are attached by
    name (new names are created); if one fails the contact is still created
    and the answer says which tags are missing (tagErrors)."""
    c = client()
    data, partial = _with_tags(
        lambda: c.contacts.create(
            first_name,
            last_name,
            email,
            company,
            phone=phone,
            title=title,
            role=role,
            notes=notes,
            tags=tags,
            mesh=mesh,
        ),
        S.contact_out,
    )
    out = partial or S.contact_out(data)
    if company and not data.get("primaryCompanyId"):
        note = f"company {company!r} not matched — saved without a company link"
        out["note"] = f"{out['note']} Also: {note}" if out.get("note") else note
    return _landed(c, out, data, mesh)


_CONTACT_CLEARABLE = ("last_name", "email", "phone", "title", "role", "notes", "company_id")


@tool(idempotent=True, writes=True)
def update_contact(
    contact_id: str,
    first_name: str | None = None,
    last_name: str | None = None,
    email: str | None = None,
    phone: str | None = None,
    title: str | None = None,
    role: str | None = None,
    notes: str | None = None,
    company_id: str | None = None,
    tags: list[str] | None = None,
    clear: list[str] | None = None,
    mesh: str | None = None,
) -> dict:
    """Edit a contact in place. Only the fields you pass change. `tags` are
    ADDED (never removed). To empty a field, name it in `clear`, e.g.
    clear=["phone", "notes"] (clearable: last_name, email, phone, title,
    role, notes, company_id)."""
    cleared = clear_set(clear, _CONTACT_CLEARABLE)
    given = {
        "first_name": first_name,
        "last_name": last_name,
        "email": email,
        "phone": phone,
        "title": title,
        "role": role,
        "notes": notes,
        "company_id": company_id,
    }
    both_given(cleared, given)
    kwargs: dict[str, Any] = {k: v for k, v in given.items() if v is not None}
    kwargs.update({k: None for k in cleared})
    c = client()
    data, partial = _with_tags(
        lambda: c.contacts.update(contact_id, tags=tags, mesh=mesh, **kwargs),
        lambda row: S.contact_out(row, full=True),
    )
    return _landed(c, partial or S.contact_out(data, full=True), data, mesh)


@tool(destructive=True, writes=True)
def delete_contact(contact_id: str, mesh: str | None = None) -> dict:
    """Delete a contact (soft delete: restore_contact undoes it). Takes the
    contact's id only, never a name."""
    cid = require_uuid(contact_id, "contact_id", "list_contacts shows ids.")
    c = client()
    return _landed(c, dict(c.contacts.delete(cid, mesh=mesh)), None, mesh)


@tool(idempotent=True, writes=True)
def restore_contact(contact_id: str, mesh: str | None = None) -> dict:
    """Undo delete_contact (a soft delete): the contact is back in lists.
    Takes the id only."""
    cid = require_uuid(contact_id, "contact_id", "the id delete_contact took.")
    c = client()
    data = c.contacts.restore(cid, mesh=mesh)
    return _landed(c, dict(data), data, mesh)


# ── companies ──


@tool(read_only=True)
def list_companies(
    query: str | None = None, limit: int = 50, offset: int = 0, mesh: str | None = None
) -> dict:
    """List CRM companies, optionally filtered by a search term."""
    lim, off = page(limit, offset)
    rows = client().companies.list(query, lim, offset=off, mesh=mesh)
    return listing([S.company_out(c) for c in rows], rows=rows)


@tool(read_only=True)
def get_company(company_id: str, mesh: str | None = None) -> dict:
    """One company in full, by id (list_companies shows ids)."""
    return S.company_out(client().companies.get(company_id, mesh=mesh), full=True)


@tool(writes=True)
def create_company(
    name: str,
    website: str | None = None,
    industry: str | None = None,
    email: str | None = None,
    phone: str | None = None,
    description: str | None = None,
    mesh: str | None = None,
) -> dict:
    """Create a CRM company."""
    c = client()
    data = c.companies.create(
        name,
        website=website,
        industry=industry,
        email=email,
        phone=phone,
        description=description,
        mesh=mesh,
    )
    return _landed(c, S.company_out(data, full=True), data, mesh)


_COMPANY_CLEARABLE = ("website", "industry", "email", "phone", "description")


@tool(idempotent=True, writes=True)
def update_company(
    company_id: str,
    name: str | None = None,
    website: str | None = None,
    industry: str | None = None,
    email: str | None = None,
    phone: str | None = None,
    description: str | None = None,
    clear: list[str] | None = None,
    mesh: str | None = None,
) -> dict:
    """Edit a company in place. Only the fields you pass change; name a
    field in `clear` to empty it (clearable: website, industry, email, phone,
    description)."""
    cleared = clear_set(clear, _COMPANY_CLEARABLE)
    given = {
        "name": name,
        "website": website,
        "industry": industry,
        "email": email,
        "phone": phone,
        "description": description,
    }
    both_given(cleared, given)
    kwargs: dict[str, Any] = {k: v for k, v in given.items() if v is not None}
    kwargs.update({k: None for k in cleared})
    if not kwargs:
        raise ToolError("bad_argument", "Nothing to update: pass a field or clear=[...].")
    c = client()
    data = c.companies.update(company_id, mesh=mesh, **kwargs)
    return _landed(c, S.company_out(data, full=True), data, mesh)


@tool(destructive=True, writes=True)
def delete_company(company_id: str, mesh: str | None = None) -> dict:
    """Delete a company (soft delete: restore_company undoes it). Takes the id only."""
    cid = require_uuid(company_id, "company_id", "list_companies shows ids.")
    c = client()
    return _landed(c, dict(c.companies.delete(cid, mesh=mesh)), None, mesh)


@tool(idempotent=True, writes=True)
def restore_company(company_id: str, mesh: str | None = None) -> dict:
    """Undo delete_company (a soft delete). Takes the id only."""
    cid = require_uuid(company_id, "company_id", "the id delete_company took.")
    c = client()
    data = c.companies.restore(cid, mesh=mesh)
    return _landed(c, dict(data), data, mesh)


# ── leads ──


@tool(read_only=True)
def list_leads(
    stage: str | None = None, limit: int = 50, offset: int = 0, mesh: str | None = None
) -> dict:
    """List CRM leads. `stage` filters by pipeline stage (a name, 'Pipeline/
    Stage', or an id)."""
    lim, off = page(limit, offset)
    rows = client().leads.list(lim, offset=off, stage=stage, mesh=mesh)
    return listing([S.lead_out(ld) for ld in rows], rows=rows)


@tool(writes=True)
def create_lead(
    title: str,
    value: float | None = None,
    contact: str | None = None,
    mesh: str | None = None,
) -> dict:
    """Create a lead in the mesh's default pipeline (first stage). `contact`
    links a CRM contact by name, email or id; `value` is the deal amount.
    Move it along afterwards with move_lead_stage."""
    c = client()
    pipe = c.pipelines.default(mesh=mesh)
    stages = pipe.get("stages") or []
    if not stages:
        raise ToolError("no_stage", f"Pipeline {pipe.get('name')!r} has no stages.", 404)
    data = c.leads.create(
        title,
        str(pipe["id"]),
        str(stages[0]["id"]),
        value=value,
        contact=contact,
        mesh=mesh,
    )
    out = S.lead_out(data)
    out["pipeline"] = pipe.get("name")
    return _landed(c, out, data, mesh)


@tool(idempotent=True, writes=True)
def move_lead_stage(lead_id: str, stage: str, mesh: str | None = None) -> dict:
    """Move a lead to a different pipeline stage (stage name or id). Answers
    with the server's receipt: id, the stage it moved from and to
    (fromStageId, toStageId; stage is the new stage's name where the server
    gives one, else its id) and stageKind."""
    c = client()
    data = c.leads.move_stage(lead_id, stage=stage, mesh=mesh)
    # The route answers a receipt {leadId, fromStageId, toStageId, stageKind},
    # not the lead (0.9.0 shaped it as a lead and answered id: null). An
    # answer without leadId is now meshbook-sdk's bad_response, never a
    # made-up {"moved": true} (critique C-12).
    out = S.lead_out(data)
    out["id"] = out["id"] or data.get("leadId")
    out["stage"] = out["stage"] or data.get("toStageName") or data.get("toStageId")
    out["moved"] = True
    for key in ("fromStageId", "toStageId", "stageKind"):
        if key in data:
            out[key] = data[key]
    return _landed(c, out, data, mesh)


@tool(destructive=True, writes=True)
def delete_lead(lead_id: str, mesh: str | None = None) -> dict:
    """Delete a lead (soft delete). Takes the id only (list_leads shows ids)."""
    lid = require_uuid(lead_id, "lead_id", "list_leads shows ids.")
    c = client()
    return _landed(c, dict(c.leads.delete(lid, mesh=mesh)), None, mesh)


# ── projects ──


@tool(read_only=True)
def list_projects(
    status: str | None = None,
    search: str | None = None,
    limit: int = 50,
    offset: int = 0,
    mesh: str | None = None,
) -> dict:
    """List projects. `status`: 'active' (Planning/Active/OnHold) or
    'completed' (Complete/Cancelled); omit for all."""
    status = canon(status, "project_status_filter", "status")
    lim, off = page(limit, offset)
    rows = client().projects.list(lim, None, status, offset=off, search=search, mesh=mesh)
    return listing([S.project_out(p) for p in rows], rows=rows)


@tool(read_only=True)
def get_project(project: str, mesh: str | None = None) -> dict:
    """One project with its members. `project` is an id, name or code."""
    c = client()
    ref = c.projects.resolve(project, mesh=mesh)
    return S.project_out(c.projects.get(str(ref["id"]), mesh=mesh), full=True)


@tool(writes=True)
def create_project(
    name: str,
    code: str | None = None,
    description: str | None = None,
    owner: str | None = None,
    status: str | None = None,
    mesh: str | None = None,
) -> dict:
    """Create a project. `owner`: 'me', @username, display name or id.
    `status`: Planning, Active, OnHold, Complete or Cancelled."""
    c = client()
    data = c.projects.create(
        name,
        code,
        description,
        owner=user_ref(c, owner),
        status=canon(status, "project_status", "status"),
        mesh=mesh,
    )
    return _landed(c, S.project_out(data, full=True), data, mesh)


_PROJECT_CLEARABLE = ("code", "description", "owner", "start_date", "target_end_date")


@tool(idempotent=True, writes=True)
def update_project(
    project_id: str,
    name: str | None = None,
    code: str | None = None,
    description: str | None = None,
    status: str | None = None,
    owner: str | None = None,
    start_date: str | None = None,
    target_end_date: str | None = None,
    progress_pct: float | None = None,
    clear: list[str] | None = None,
    mesh: str | None = None,
) -> dict:
    """Edit a project in place. Dates are YYYY-MM-DD. `status`: Planning,
    Active, OnHold, Complete or Cancelled. Name a field in `clear` to empty it
    (clearable: code, description, owner, start_date, target_end_date)."""
    c = client()
    cleared = clear_set(clear, _PROJECT_CLEARABLE)
    given = {
        "name": name,
        "code": code,
        "description": description,
        "status": canon(status, "project_status", "status"),
        "owner": user_ref(c, owner),
        "start_date": iso_date(start_date, "start_date") if start_date else None,
        "target_end_date": iso_date(target_end_date, "target_end_date") if target_end_date else None,
        "progress_pct": progress_pct,
    }
    both_given(cleared, given)
    kwargs: dict[str, Any] = {k: v for k, v in given.items() if v is not None}
    kwargs.update({k: None for k in cleared})
    if not kwargs:
        raise ToolError("bad_argument", "Nothing to update: pass a field or clear=[...].")
    data = c.projects.update(project_id, mesh=mesh, **kwargs)
    return _landed(c, S.project_out(data, full=True), data, mesh)


@tool(idempotent=True, writes=True)
def archive_project(project_id: str, status: str = "Complete", mesh: str | None = None) -> dict:
    """Archive a project by closing it: status Complete (default) or
    Cancelled. meshbook has no separate 'archived' state; closed projects
    drop off the active board. This is NOT a delete."""
    st = canon(status, vocab.CLOSED_PROJECT_STATUSES, "status")
    c = client()
    data = c.projects.archive(project_id, st or "Complete", mesh=mesh)
    return _landed(c, S.project_out(data), data, mesh)


@tool(idempotent=True, writes=True)
def add_project_member(
    project_id: str, user: str, role: str = "Member", mesh: str | None = None
) -> dict:
    """Add a mesh member to a project (idempotent: an existing member comes
    back created=false, with the role updated). `user`: 'me', @username,
    display name or id. `role`: Owner, Member, Watcher, Contributor or
    Reviewer."""
    c = client()
    data = c.projects.add_member(
        project_id, str(user_ref(c, user)), canon(role, "project_role", "role") or "Member",
        mesh=mesh,
    )
    return _landed(c, S.project_member_out(data), data, mesh)


@tool(destructive=True, writes=True)
def remove_project_member(project_id: str, user: str, mesh: str | None = None) -> dict:
    """Remove an explicit member from a project. `user`: 'me', @username,
    display name or id."""
    c = client()
    out = dict(c.projects.remove_member(project_id, str(user_ref(c, user)), mesh=mesh))
    return _landed(c, out, None, mesh)


@tool(destructive=True, writes=True)
def delete_project(project_id: str, mesh: str | None = None) -> dict:
    """Delete a project (soft delete, restorable). Takes the id only. To
    close finished work, archive_project is usually what you want."""
    pid = require_uuid(project_id, "project_id", "list_projects shows ids.")
    c = client()
    return _landed(c, dict(c.projects.delete(pid, mesh=mesh)), None, mesh)


# ── tasks ──


@tool(read_only=True)
def list_tasks(
    project: str | None = None,
    assignee: str | None = None,
    status: str | None = None,
    search: str | None = None,
    sort: str | None = None,
    limit: int = 50,
    offset: int = 0,
    mesh: str | None = None,
) -> dict:
    """List tasks with priority and due date. Filters: `project` (name, code
    or id), `assignee` ('me', @username, name or id), `status` (NotStarted,
    InProgress, Blocked, Review, Done, Cancelled; any case), `search`.
    `sort`: due, priority (Urgent first), created or title; prefix '-' to
    reverse. The order is the server's."""
    c = client()
    lim, off = page(limit, offset)
    rows = c.tasks.list(
        lim,
        status=canon(status, "task_status", "status"),
        offset=off,
        project=project,
        assignee=user_ref(c, assignee),
        search=search,
        sort=sort,
        mesh=mesh,
    )
    return listing([S.task_out(t) for t in rows], rows=rows)


@tool(read_only=True)
def list_my_tasks(
    include_closed: bool = False,
    sort: str | None = None,
    limit: int = 100,
    offset: int = 0,
    mesh: str | None = None,
) -> dict:
    """Your own tasks, with due dates where set. By default Done/Cancelled
    tasks are left out of the page (`closedHidden` says how many), so a page
    can be short while `truncated` is true: keep paging with
    offset=nextOffset. `total` is then null (the open count is not known
    without reading every page). `sort`: due, priority, created, title
    ('-' reverses)."""
    lim, off = page(limit, offset)
    rows = client().tasks.list_mine(
        limit=lim, offset=off, sort=sort, open_only=not include_closed, mesh=mesh
    )
    extra: dict[str, Any] = {}
    if not include_closed:
        server_rows = rows.meta.get("server_rows", len(rows))
        extra["closedHidden"] = server_rows - len(rows)
    return listing([S.task_out(t) for t in rows], rows=rows, **extra)


@tool(read_only=True)
def get_task(task_id: str, mesh: str | None = None) -> dict:
    """One task in full: description, assignees, subtasks."""
    return S.task_out(client().tasks.get(task_id, mesh=mesh), full=True)


@tool(writes=True)
def create_task(
    title: str,
    project: str,
    priority: str | None = None,
    description: str | None = None,
    due: str | None = None,
    assignee: str | None = None,
    tags: list[str] | None = None,
    parent: str | None = None,
    status: str | None = None,
    mesh: str | None = None,
) -> dict:
    """Create a task. `project`: name, code or id (list_projects). `due`:
    YYYY-MM-DD for a day, or a date-time WITH a UTC offset. `assignee`: 'me',
    @username, display name or id. `priority`: Low, Normal, High, Urgent.
    `parent`: a task id (makes this a subtask). `tags` attach by name; if
    one fails the task is still created and the answer says which tags are
    missing (tagErrors): do not create it again."""
    c = client()
    data, partial = _with_tags(
        lambda: c.tasks.create(
            None,
            title,
            canon(priority, "task_priority", "priority"),
            description,
            project=project,
            due=due_value(due) if due else None,
            assignee=user_ref(c, assignee),
            tags=tags,
            parent=parent,
            status=canon(status, "task_status", "status"),
            mesh=mesh,
        ),
        lambda row: S.task_out(row, full=True),
    )
    return _landed(c, partial or S.task_out(data, full=True), data, mesh)


_TASK_CLEARABLE = ("description", "due", "assignee", "parent")


@tool(idempotent=True, writes=True)
def update_task(
    task_id: str,
    title: str | None = None,
    priority: str | None = None,
    description: str | None = None,
    due: str | None = None,
    assignee: str | None = None,
    status: str | None = None,
    parent: str | None = None,
    tags: list[str] | None = None,
    clear: list[str] | None = None,
    mesh: str | None = None,
) -> dict:
    """Edit a task in place, keeping its history. Only the fields you pass
    change; `tags` are ADDED. Name a field in `clear` to empty it (clearable:
    description, due, assignee, parent), e.g. clear=["due"]."""
    c = client()
    cleared = clear_set(clear, _TASK_CLEARABLE)
    given = {
        "title": title,
        "priority": canon(priority, "task_priority", "priority"),
        "description": description,
        "due": due_value(due) if due else None,
        "assignee": user_ref(c, assignee),
        "status": canon(status, "task_status", "status"),
        "parent": parent,
    }
    both_given(cleared, given)
    kwargs: dict[str, Any] = {k: v for k, v in given.items() if v is not None}
    kwargs.update({k: None for k in cleared})
    data, partial = _with_tags(
        lambda: c.tasks.update(task_id, tags=tags, mesh=mesh, **kwargs),
        lambda row: S.task_out(row, full=True),
    )
    return _landed(c, partial or S.task_out(data, full=True), data, mesh)


@tool(idempotent=True, writes=True)
def mark_task_done(task_id: str, mesh: str | None = None) -> dict:
    """Mark a task as Done. The answer is the task as the server wrote it;
    an answer without the task is an error (check_before_retry), never an
    assumed success."""
    c = client()
    data = c.tasks.done(task_id, mesh=mesh)
    # 0.9.0 answered {"id", "status": "Done"} when the server's answer was
    # empty: a success with no evidence (critique C-12). meshbook-sdk 0.4.4
    # raises bad_response there; nothing here invents an outcome.
    return _landed(c, S.task_out(data), data, mesh)


@tool(destructive=True, writes=True)
def delete_task(task_id: str, mesh: str | None = None) -> dict:
    """Delete a task (soft delete: restore_task undoes it). Takes the id only."""
    tid = require_uuid(task_id, "task_id", "list_tasks shows ids.")
    c = client()
    return _landed(c, dict(c.tasks.delete(tid, mesh=mesh)), None, mesh)


@tool(idempotent=True, writes=True)
def restore_task(task_id: str, mesh: str | None = None) -> dict:
    """Undo delete_task (a soft delete). Takes the id only."""
    tid = require_uuid(task_id, "task_id", "the id delete_task took.")
    c = client()
    data = c.tasks.restore(tid, mesh=mesh)
    return _landed(c, dict(data), data, mesh)


@tool(idempotent=False, writes=True)
def log_task_time(
    task_id: str,
    hours: float,
    date: str | None = None,
    note: str | None = None,
    mesh: str | None = None,
) -> dict:
    """Log time spent on a task: `hours` in (0, 24], `date` YYYY-MM-DD (the
    day the work was done; default today on THIS machine's calendar, so pass
    it when that is not the day you mean), optional `note`. Each call adds
    an entry: calling twice logs twice."""
    c = client()
    day = iso_date(date, "date") if date else None
    data = c.tasks.log_time(task_id, hours, day, note, mesh=mesh)
    out = {"id": data.get("id"), "taskId": data.get("taskId") or task_id,
           "hours": data.get("hours", hours), "date": data.get("loggedForDate") or day,
           "note": data.get("note", note)}
    return _landed(c, out, data, mesh)


# ── calendar events ──


def _recurrence(
    repeat: str | None,
    interval: int | None,
    until: str | None,
    count: int | None,
    weekdays: list[str] | None,
) -> dict | None:
    if repeat is None:
        if any(v is not None for v in (interval, until, count, weekdays)):
            raise ToolError(
                "bad_argument", "repeat_interval/until/count/weekdays need repeat= as well."
            )
        return None
    return recurrence_rule(
        repeat,
        interval or 1,
        iso_date(until, "repeat_until") if until else None,
        count=count,
        by_weekday=weekdays,
    )


def _default_end(start_iso: str, all_day: bool, tz: str | None = None) -> str:
    """The end an event gets when only its start is given: meshbook-sdk's
    ``default_end`` (critique C-14), the same rule meshbook-cli applies. An
    hour after *start_iso*; for an all-day event midnight starting the next
    calendar day in *tz* (23 or 25 hours across a DST change; without *tz*
    the day is counted in *start_iso*'s own offset, as 0.9.0 did)."""
    return default_end(start_iso, all_day=all_day, tz=tz).isoformat()


#: The RecurrenceIn fields of a stored rule (what update_event re-sends with tz).
_RULE_KEYS = ("frequency", "intervalN", "untilDate", "countN", "byWeekday", "byMonthDay")

_UTC_CLOCK = (
    "so it repeats on the UTC clock: its local time moves by an hour when daylight saving "
    "starts or ends. "
)
_ASK_ZONE = (
    "Ask which IANA zone it belongs to (e.g. Australia/Sydney) and pass tz= to update_event "
    "or set_event_recurrence."
)


def _zone_note(rule: Any, sent_tz: str | None) -> str | None:
    """Field note 1: a series with no stored zone drifts an hour at DST. Say
    so in the answer, so the model can ask, rather than leave a 10:00
    meeting to turn into 09:00 for every reader in April."""
    if not isinstance(rule, dict) or rule.get("tzid"):
        return None
    if sent_tz:
        return (
            f"tz={sent_tz!r} was sent but the server did not store it (a server older than "
            "series time zones), " + _UTC_CLOCK + "Nothing to retry until the server is updated."
        )
    return "This series has no time zone, " + _UTC_CLOCK + _ASK_ZONE


def _noted(out: dict, note: str | None) -> dict:
    if note:
        out["note"] = note
    return out


@tool(read_only=True)
def list_events(
    start: str | None = None,
    end: str | None = None,
    expand: bool | None = None,
    tz: str | None = None,
    owner: str | None = None,
    linked_type: str | None = None,
    linked_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
    mesh: str | None = None,
) -> dict:
    """Calendar events overlapping [start, end). Date-times need a UTC
    offset, e.g. 2026-10-20T00:00:00+11:00. With both start and end,
    recurring events are expanded into one item per occurrence (expand=false
    to see each series once). A series with its own zone (set with tz= on
    create_event, update_event or set_event_recurrence) always repeats in
    it; `tz` (IANA, e.g. Australia/Sydney) is the zone for series without
    one, so a 09:00 meeting stays 09:00 across DST; else they repeat on UTC.
    `owner`: 'me', @username, name or id.
    `linked_type`+`linked_id` filter by linked record (e.g. contact + id).
    Items name fields start, end, type, allDay: the API's (and meshbook-cli
    --json's) startAt, endAt, eventType, isAllDay; for an occurrence, start/end
    are that occurrence and seriesStart is the series' own startAt."""
    c = client()
    s = aware_iso(start, "start") if start else None
    e = aware_iso(end, "end") if end else None
    if expand is None:
        expand = bool(s and e)
    lim, off = page(limit, offset)
    rows = c.events.list(
        s,
        e,
        linked_type=linked_type,
        linked_id=linked_id,
        owner=user_ref(c, owner),
        expand=expand,
        tz=tz,
        limit=lim,
        offset=off,
        mesh=mesh,
    )
    extra: dict[str, Any] = {"expanded": expand}
    if rows.truncated:
        extra["note"] = "The server caps an expanded window at 500 occurrences; narrow start/end."
    return listing([S.event_out(ev) for ev in rows], rows=rows, **extra)


@tool(read_only=True)
def get_event(event_id: str, mesh: str | None = None) -> dict:
    """One event in full, with its attendees (their ids are what
    remove_event_attendee takes) and its recurrence rule. Fields start, end,
    type, allDay are the API's startAt, endAt, eventType, isAllDay."""
    return S.event_out(client().events.get(event_id, mesh=mesh), full=True)


@tool(writes=True)
def create_event(
    title: str,
    start: str,
    end: str | None = None,
    event_type: str = "Meeting",
    description: str | None = None,
    all_day: bool = False,
    location: str | None = None,
    meeting_url: str | None = None,
    owner: str | None = None,
    linked_type: str | None = None,
    linked_id: str | None = None,
    color: str | None = None,
    attendees: list[str] | None = None,
    repeat: str | None = None,
    repeat_interval: int | None = None,
    repeat_until: str | None = None,
    repeat_count: int | None = None,
    repeat_weekdays: list[str] | None = None,
    force: bool = False,
    mesh: str | None = None,
    tz: str | None = None,
) -> dict:
    """Create a calendar event. `start`/`end` are ISO date-times WITH a UTC
    offset (a naive time is refused). `end` defaults to an hour after
    `start`; with all_day=true to midnight starting the next day, counted in
    `tz` when given (so a DST change makes that day 23 or 25 hours), as
    `mesh events create` does. The
    answer names fields start, end, type, allDay: the API's (and meshbook-cli
    --json's) startAt, endAt, eventType, isAllDay. `event_type`: Meeting, Call, Milestone,
    Deadline, Internal, External, Training. `attendees`: strings like
    "user:@wren", "contact:Jane Doe", "email:guest@example.com". `owner`
    defaults to you. Repeat with `repeat` = daily, weekly, fortnightly,
    monthly or yearly, plus optional repeat_interval, repeat_until
    (YYYY-MM-DD, inclusive) or repeat_count, repeat_weekdays (MO..SU).
    `tz`: the IANA zone a repeating event lives in (e.g. Australia/Sydney),
    stored as the series' zone so a 10:00 meeting stays 10:00 across daylight
    saving for every reader; start/end still need their offset. Without it a
    series repeats on the UTC clock, and the answer's `note` says so.
    Refuses an event with the same title and start already in the mesh
    unless force=true."""
    c = client()
    rule = _recurrence(repeat, repeat_interval, repeat_until, repeat_count, repeat_weekdays)
    start_iso = aware_iso(start, "start")
    end_iso = aware_iso(end, "end") if end else _default_end(start_iso, all_day, tz)
    try:
        data = c.events.create(
            title,
            start_iso,
            end_iso,
            description=description,
            all_day=all_day,
            event_type=event_type,
            location=location,
            meeting_url=meeting_url,
            owner=user_ref(c, owner),
            linked_type=linked_type,
            linked_id=linked_id,
            color=color,
            attendees=attendees,
            recurrence=rule,
            tz=tz,
            dedupe=not force,
            mesh=mesh,
        )
    except MeshbookError as e:
        if e.code != "duplicate_event":
            raise
        # Worded from this call's own arguments, never from the SDK's message.
        raise ToolError(
            e.code,
            f"An event titled {title!r} already starts at {start_iso} in this mesh "
            "(list_events shows it). Call create_event again with force=true to create it "
            "anyway.",
            e.status,
            hint=e.hint,
        ) from e
    out = _noted(S.event_out(data, full=True), _zone_note(data.get("recurrence"), tz))
    return _landed(c, out, data, mesh)


_EVENT_CLEARABLE = ("description", "location", "meeting_url", "owner", "link", "color", "attendees")


@tool(idempotent=True, writes=True)
def update_event(
    event_id: str,
    title: str | None = None,
    start: str | None = None,
    end: str | None = None,
    event_type: str | None = None,
    description: str | None = None,
    all_day: bool | None = None,
    location: str | None = None,
    meeting_url: str | None = None,
    owner: str | None = None,
    linked_type: str | None = None,
    linked_id: str | None = None,
    color: str | None = None,
    attendees: list[str] | None = None,
    clear: list[str] | None = None,
    mesh: str | None = None,
    tz: str | None = None,
) -> dict:
    """Edit an event (the whole series, for a recurring one). Only the fields
    you pass change; `start` without `end` moves the event and keeps its
    length. `attendees`, when passed, REPLACES the attendee list
    (people kept keep their RSVP); use add_event_attendee /
    remove_event_attendee for one person. Name a field in `clear` to empty it
    (clearable: description, location, meeting_url, owner, link, color,
    attendees). Recurrence: set_event_recurrence / clear_event_recurrence.
    `tz` (IANA, e.g. Australia/Sydney) sets the zone a recurring series
    repeats in, so it keeps its local time across daylight saving.
    Arguments start, end, event_type and the answer's start, end, type are the
    API's startAt, endAt, eventType."""
    c = client()
    cleared = clear_set(clear, _EVENT_CLEARABLE)
    given = {
        "title": title,
        "start": aware_iso(start, "start") if start else None,
        "end": aware_iso(end, "end") if end else None,
        "event_type": event_type,
        "description": description,
        "all_day": all_day,
        "location": location,
        "meeting_url": meeting_url,
        "owner": user_ref(c, owner),
        "linked_type": linked_type,
        "linked_id": linked_id,
        "color": color,
        "attendees": attendees,
    }
    if "link" in cleared and (linked_type or linked_id):
        raise ToolError("bad_argument", "link: pass linked_type+linked_id or clear it, not both.")
    both_given(cleared - {"link"}, given)
    kwargs: dict[str, Any] = {k: v for k, v in given.items() if v is not None}
    for name in cleared:
        if name == "link":
            kwargs["linked_type"] = None
            kwargs["linked_id"] = None
        elif name == "attendees":
            kwargs["attendees"] = []
        else:
            kwargs[name] = None
    note = None
    keep_length = given["start"] is not None and given["end"] is None
    current = c.events.get(event_id, mesh=mesh) if (tz is not None or keep_length) else {}
    if keep_length:
        # Field note 2: a new start alone used to keep the old end (an
        # 11:00-11:00 event). The end moves with the start by meshbook-sdk's
        # kept_end (critique C-14, the CLI's rule too): the same absolute
        # length for a timed event, the same number of calendar days (in tz)
        # for an all-day one, create's default when all_day flips, and a
        # zero-length Deadline or Milestone stays a point.
        kwargs["end"] = kept_end(
            current, given["start"], all_day=all_day, tz=tz, event_type=event_type
        ).end.isoformat()
    if tz is not None:
        # The PATCH takes a whole rule, so the stored one is re-sent with its
        # zone (a write that leaves tzid out keeps the stored zone).
        rule = current.get("recurrence")
        if isinstance(rule, dict):
            kwargs["recurrence"] = {k: rule.get(k) for k in _RULE_KEYS} | {"tzid": tz}
        elif not kwargs:
            raise ToolError(
                "bad_argument",
                f"Event {event_id} does not repeat, so it has no series zone to set. "
                "set_event_recurrence makes it repeat, and takes tz= too.",
            )
        else:
            note = (
                "tz was not applied: this event does not repeat (set_event_recurrence makes "
                "it repeat, and takes tz= too)."
            )
    if not kwargs:
        raise ToolError("bad_argument", "Nothing to update: pass a field or clear=[...].")
    data = c.events.update(event_id, mesh=mesh, **kwargs)
    out = _noted(S.event_out(data, full=True), note or _zone_note(data.get("recurrence"), tz))
    return _landed(c, out, data, mesh)


@tool(destructive=True, writes=True)
def delete_event(event_id: str, mesh: str | None = None) -> dict:
    """Delete an event (the whole series, for a recurring one). Soft delete."""
    eid = require_uuid(event_id, "event_id", "list_events shows ids.")
    c = client()
    return _landed(c, dict(c.events.delete(eid, mesh=mesh)), None, mesh)


@tool(idempotent=True, writes=True)
def set_event_recurrence(
    event_id: str,
    frequency: str,
    interval: int = 1,
    until: str | None = None,
    count: int | None = None,
    weekdays: list[str] | None = None,
    month_days: list[int] | None = None,
    mesh: str | None = None,
    tz: str | None = None,
) -> dict:
    """Make an event repeat (or change how it repeats). `frequency`: daily,
    weekly, fortnightly, monthly or yearly. `until` (YYYY-MM-DD, inclusive)
    or `count` (occurrences, the first included), not both. `weekdays`:
    MO..SU (monthly may use 3TH = third Thursday, -1FR = last Friday).
    `month_days`: 1..31 or -1 for the last day, monthly only. `tz`: the IANA
    zone the series repeats in (e.g. Australia/Sydney), so it keeps its local
    time across daylight saving; left out, a zone already stored is kept, and
    the answer's `note` says when the series has none."""
    c = client()
    rule = c.events.set_recurrence(
        event_id,
        frequency,
        interval,
        iso_date(until, "until") if until else None,
        count=count,
        by_weekday=weekdays,
        by_month_day=month_days,
        tzid=tz,
        mesh=mesh,
    )
    out = {"eventId": event_id, "repeats": S.recurrence_text(rule),
           "tz": rule.get("tzid"), "recurrence": rule}
    return _landed(c, _noted(out, _zone_note(rule, tz)), None, mesh)


@tool(destructive=True, writes=True)
def clear_event_recurrence(event_id: str, mesh: str | None = None) -> dict:
    """Stop an event repeating: it becomes a single event at its own start."""
    c = client()
    return _landed(c, dict(c.events.clear_recurrence(event_id, mesh=mesh)), None, mesh)


@tool(writes=True)
def add_event_attendee(
    event_id: str,
    user: str | None = None,
    contact: str | None = None,
    email: str | None = None,
    name: str | None = None,
    organiser: bool | None = None,
    optional: bool | None = None,
    mesh: str | None = None,
) -> dict:
    """Add one attendee: exactly one of `user` ('me', @username, name or id;
    must be a mesh member), `contact` (CRM contact name, email or id) or
    `email` (an external guest, with an optional `name`)."""
    c = client()
    data = c.events.add_attendee(
        event_id,
        user_ref(c, user),
        contact,
        email=email,
        name=name,
        organiser=organiser,
        optional=optional,
        mesh=mesh,
    )
    return _landed(c, S.attendee_out(data), data, mesh)


@tool(destructive=True, writes=True)
def remove_event_attendee(event_id: str, attendee_id: str, mesh: str | None = None) -> dict:
    """Remove an attendee by the attendee id get_event shows (not the user id)."""
    c = client()
    return _landed(c, dict(c.events.remove_attendee(event_id, attendee_id, mesh=mesh)), None,
                   mesh)


@tool(idempotent=True, writes=True)
def rsvp_event(event_id: str, response: str, mesh: str | None = None) -> dict:
    """Answer an event invitation for YOURSELF: `response` is Accepted,
    Declined, Tentative or NoResponse (any case). You must be on the
    event's attendee list (a CalendarInvite notification says you are);
    otherwise it is refused and nothing is sent."""
    c = client()
    me = str(c.me_id() or "").lower()
    event = c.events.get(event_id, mesh=mesh)
    mine = next(
        (a for a in (event.get("attendees") or [])
         if isinstance(a, dict) and str(a.get("userId") or "").lower() == me),
        None,
    )
    if mine is None or not me:
        raise ToolError(
            "not_an_attendee",
            f"You are not on the attendee list of event {event_id}, so there is nothing to "
            "answer. Nothing was sent.",
            404,
        )
    data = c.events.update_attendee(
        event_id, str(mine["id"]), response=canon(response, "attendee_response", "response"),
        mesh=mesh,
    )
    return _landed(c, S.attendee_out(data or mine) | {"eventId": event_id}, data, mesh)


# ── mesh chat (entity thread) ──


@tool(writes=True)
def post_chat(message: str, reply_to: str | None = None, mesh: str | None = None) -> dict:
    """Post a markdown message to the mesh's main chat thread. `reply_to`
    threads it under an existing message id. `posted` is the new message's
    id; an answer without one is an error (check_before_retry)."""
    c = client()
    data = c.chat.post(message, reply_to, mesh=mesh)
    return _landed(c, {"posted": data["id"]}, data, mesh)


def _before(before: str | None) -> str | None:
    return aware_iso(before, "before") if before else None


def _when(message: Any) -> _dt.datetime | None:
    raw = message.get("createdAt") if isinstance(message, dict) else None
    if not raw:
        return None
    try:
        return times.parse_datetime(str(raw), "createdAt")
    except MeshbookError as e:
        if e.code != "naive_datetime":
            return None
    try:  # a naive server time is UTC
        return _dt.datetime.fromisoformat(str(raw)).replace(tzinfo=_dt.timezone.utc)
    except ValueError:
        return None


def _chronological(rows: ItemList) -> tuple[list[Any], str | None]:
    """The page oldest first, and the cursor for the next (older) page: the
    oldest message's createdAt.

    Sorted by createdAt rather than trusting the wire order: the server's
    chat and channel routes answer OLDEST first (ORDER BY created_at ASC,
    app/routers/chat.py), while 0.8.0 assumed newest first and reversed
    the page, so "oldest first" came out newest first. Rows without a
    parseable createdAt keep their place at the end. Since meshbook-sdk
    0.4.4 the SDK sorts the same way (critique C-02), so this is a no-op
    kept for the cursor and as a belt for an older SDK's page.
    """
    dated = [(when, i, m) for i, m in enumerate(rows) if (when := _when(m)) is not None]
    undated = [m for m in rows if _when(m) is None]
    dated.sort(key=lambda t: (t[0], t[1]))
    ordered = [m for _, _, m in dated] + undated
    cursor = str(dated[0][2]["createdAt"]) if dated else None
    return ordered, cursor


@tool(read_only=True)
def read_thread(limit: int = 20, before: str | None = None, mesh: str | None = None) -> dict:
    """Read the most recent messages from the mesh's main chat thread,
    oldest first (the last item is the newest). Each item's `at` is UTC
    (YYYY-MM-DD HH:MM:SS) and `createdAt` the full ISO time. For older
    messages pass `before` = the `nextBefore` of the previous answer (an ISO
    date-time with a UTC offset); there is no offset. The answer names the
    mesh read (mesh, meshId, meshSource)."""
    lim, _ = page(limit, None, maximum=200)
    c = client()
    rows = c.chat.list(lim, before=_before(before), mesh=mesh)
    ordered, cursor = _chronological(rows)
    out = listing(
        [S.message_out(m) for m in ordered], rows=rows, paging="before", next_before=cursor
    )
    return _landed(c, out, rows.meta, mesh)


# ── channels ──


@tool(writes=True)
def post_channel(
    channel: str, message: str, mesh: str | None = None, reply_to: str | None = None
) -> dict:
    """Post a markdown message to a channel. `channel` is a name (with or
    without '#', looked up in the mesh the call acts in) or an id. An id of
    a channel in ANOTHER mesh than the one in effect is refused with
    mesh_mismatch and nothing is posted: pass mesh= that channel's mesh to
    post there on purpose. `reply_to` threads it under a message of that
    channel. `posted` is the new message's id."""
    c = client()
    ch = c.channels.resolve(channel, mesh=mesh)
    data = c.channels.post(str(ch["id"]), message, reply_to, mesh=mesh)
    out = {"posted": data["id"], "channel": ch.get("name")}
    return _landed(c, out, data, mesh, source="channel")


@tool(read_only=True)
def read_channel(
    channel: str, limit: int = 20, before: str | None = None, mesh: str | None = None
) -> dict:
    """Read the most recent messages from a channel, oldest first (the last
    item is the newest; `at` is UTC, `createdAt` the full ISO time).
    `channel` is a name (with or without '#') or an id; an id of a channel
    in another mesh than the one in effect is refused (mesh_mismatch). For
    older messages pass `before` = the `nextBefore` of the previous answer;
    there is no offset. The answer names the channel's mesh."""
    lim, _ = page(limit, None, maximum=200)
    cursor = _before(before)
    c = client()
    ch = c.channels.resolve(channel, mesh=mesh)
    rows = c.channels.read(str(ch["id"]), lim, before=cursor, mesh=mesh)
    ordered, oldest = _chronological(rows)
    out = listing(
        [S.message_out(m) for m in ordered],
        rows=rows,
        paging="before",
        next_before=oldest,
        channel=ch.get("name"),
    )
    return _landed(c, out, rows.meta, mesh, source="channel")


@tool(read_only=True)
def list_channels(mesh: str | None = None) -> dict:
    """List channels visible to you. Private channels (§88a) appear only if
    you're a member of them."""
    rows = client().channels.list(mesh=mesh)
    return listing([S.channel_out(ch) for ch in rows], rows=rows, paging="none")


@tool(read_only=True)
def list_channel_members(channel: str, mesh: str | None = None) -> dict:
    """Members of a channel (§88a). For private channels this is the access
    list; the server refuses if you can't see the channel. A channel id from
    another mesh than the one in effect is refused (mesh_mismatch)."""
    c = client()
    ch = c.channels.resolve(channel, mesh=mesh)
    rows = c.channels.members(str(ch["id"]), mesh=mesh)
    out = listing(list(rows), rows=rows, paging="none", channel=ch.get("name"))
    return _landed(c, out, rows.meta, mesh, source="channel")


@tool(idempotent=True, writes=True)
def add_channel_member(channel: str, user: str, mesh: str | None = None) -> dict:
    """Add a mesh member to a channel (§88a: channel creator or mesh admin).
    `user` is 'me', a username, display name or id; they must already be an
    accepted member of the mesh. `confirmed` says whether the member list
    the server answered with contains them."""
    c = client()
    ch = c.channels.resolve(channel, mesh=mesh)
    ref = user_ref(c, user) or user
    u = c.users.resolve(ref, mesh=mesh)
    rows = c.channels.add_member(str(ch["id"]), str(u["id"]), mesh=mesh)
    uid = str(u["id"]).lower()
    confirmed = any(
        str(r.get("userId") or r.get("id") or "").lower() == uid
        for r in rows if isinstance(r, dict)
    )
    out = {"added": u.get("username") or u.get("id"), "channel": ch.get("name"),
           "confirmed": confirmed}
    if not confirmed:
        out["note"] = (
            "The server's answer did not list this member: check with list_channel_members "
            "before relying on it."
        )
    return _landed(c, out, rows.meta, mesh, source="channel")


@tool(destructive=True, writes=True)
def remove_channel_member(channel: str, user: str, mesh: str | None = None) -> dict:
    """Remove a member from a channel (§88a: creator or mesh admin, or
    yourself to leave). `serverRemoved` is what the server said; a server
    before 2026-12-01 says true even for someone who was not a member."""
    c = client()
    ch = c.channels.resolve(channel, mesh=mesh)
    ref = user_ref(c, user) or user
    u = c.users.resolve(ref, mesh=mesh)
    data = c.channels.remove_member(str(ch["id"]), str(u["id"]), mesh=mesh)
    out = {"removed": u.get("username") or u.get("id"), "channel": ch.get("name"),
           "serverRemoved": data.get("removed")}
    return _landed(c, out, data, mesh, source="channel")


@tool(read_only=True)
def search_chat(query: str, limit: int = 10, mesh: str | None = None) -> dict:
    """Hybrid keyword + SEMANTIC search over everything you can read in the
    mesh's chat (§84): the feed, entity threads, channels and your own DMs.
    Meaning-based queries work. `semantic: false` means the server's
    embedding arm was down and recall was keyword-only."""
    lim, _ = page(limit, None, maximum=100)
    rows = client().chat.search(query, lim, mesh=mesh)
    return listing(
        [S.search_hit_out(h) for h in rows], rows=rows, paging="limit", semantic=rows.semantic
    )


@tool(idempotent=True, writes=True)
def mark_channel_read(channel: str, mesh: str | None = None) -> dict:
    """Mark a channel (or DM) read up to now: clears its unread count for
    you only. `channel` is a name or an id; an id from another mesh than
    the one in effect is refused (mesh_mismatch)."""
    c = client()
    data = c.channels.mark_read(channel, mesh=mesh)
    out = {"channelId": data.get("channelId"), "marked": bool(data.get("marked", True))}
    return _landed(c, out, data, mesh, source="channel")


@tool(read_only=True)
def list_dms(mesh: str | None = None) -> dict:
    """Your direct-message threads in a mesh (mesh=, else the active one):
    id, who it is with, unread count. read_dm / send_dm take the person."""
    rows = client().dms.list(mesh=mesh)
    return listing([S.dm_out(d) for d in rows], rows=rows, paging="none")


@tool(idempotent=True, writes=True)
def read_dm(
    user: str, limit: int = 20, before: str | None = None, mesh: str | None = None
) -> dict:
    """Read your direct messages with `user` ('me' is refused; @username,
    display name or id; a member of the mesh), newest `limit`, oldest first
    (the last item is the newest; `at` is UTC). Pages like read_channel:
    before=nextBefore. Opening the thread is a write the first time (the
    server creates the empty DM channel), so this is not marked read-only."""
    lim, _ = page(limit, None, maximum=200)
    cursor = _before(before)
    c = client()
    rows = c.dms.read(user, lim, before=cursor, mesh=mesh)
    ordered, oldest = _chronological(rows)
    out = listing([S.message_out(m) for m in ordered], rows=rows, paging="before",
                  next_before=oldest, channelId=rows.meta.get("channelId"))
    return _landed(c, out, rows.meta, mesh)


@tool(writes=True)
def send_dm(user: str, message: str, mesh: str | None = None) -> dict:
    """Send a direct message (markdown) to `user` (@username, display name or
    id; both of you must be accepted members of the mesh). Opens the thread
    if there is none. `posted` is the new message's id."""
    c = client()
    data = c.dms.send(user, message, mesh=mesh)
    out = {"posted": data["id"], "to": user, "channelId": data.get("channelId")}
    return _landed(c, out, data, mesh)


@tool(idempotent=True, writes=True)
def react_to_message(message_id: str, emoji: str, mesh: str | None = None) -> dict:
    """Add your emoji reaction to a message (chat, channel or DM; it must be
    in the mesh the call acts in). `added` is the server's answer."""
    c = client()
    data = c.chat.react(message_id, emoji, mesh=mesh)
    out = {"messageId": data.get("messageId"), "emoji": data.get("emoji", emoji),
           "added": data.get("added")}
    return _landed(c, out, data, mesh)


@tool(idempotent=True, writes=True)
def remove_reaction(message_id: str, emoji: str, mesh: str | None = None) -> dict:
    """Remove your emoji reaction from a message. NOTE: the server answers
    removed=true whether or not you had that reaction, so `removed` is not
    evidence that one existed."""
    c = client()
    data = c.chat.unreact(message_id, emoji, mesh=mesh)
    out = {"messageId": data.get("messageId"), "emoji": data.get("emoji", emoji),
           "removed": data.get("removed")}
    return _landed(c, out, data, mesh)


@tool(idempotent=True, writes=True)
def edit_message(message_id: str, message: str, mesh: str | None = None) -> dict:
    """Replace the text of one of YOUR messages (chat, channel or DM; it must
    be in the mesh the call acts in). The message shows as edited."""
    c = client()
    data = c.chat.edit(message_id, message, mesh=mesh)
    return _landed(c, S.message_out(data) | {"editedAt": data.get("editedAt")}, data, mesh)


@tool(destructive=True, writes=True)
def delete_message(message_id: str, confirm: bool = False, mesh: str | None = None) -> dict:
    """Delete a message (yours, or any as a mesh admin) from chat, a channel
    or a DM. No tool can bring it back, so it is refused unless
    confirm=true. Takes the message id only."""
    mid = require_uuid(message_id, "message_id", "read_thread / read_channel show ids.")
    if confirm is not True:
        raise ToolError(
            "bad_argument",
            "delete_message removes the message for everyone and no tool restores it. Call "
            "it again with confirm=true if you mean that. Nothing was sent.",
            hint="confirm_irreversible",
        )
    c = client()
    data = c.chat.delete(mid, mesh=mesh)
    return _landed(c, dict(data), data, mesh)


# ── agent credentials (§86 / §97 / §96 / §99) ──


def _key_paths(c) -> tuple[str, str]:
    return str(c.agent.key_path), str(c.agent.meta_path)


def _signed_in_lanes(c) -> list[str]:
    """What this config dir already signs in with (empty on a clean bench)."""
    lanes: list[str] = []
    if os.environ.get("MESHBOOK_TOKEN"):
        lanes.append("MESHBOOK_TOKEN in this server's environment")
    try:
        cfg = mb_config.load_config(mb_config.config_path())
    except MeshbookError:
        cfg = {}
    if cfg.get("token"):
        lanes.append("a bearer token in the config")
    if cfg.get("auth_mode"):
        lanes.append(f"auth_mode {cfg['auth_mode']!r} in the config")
    return lanes


@tool(
    destructive=True,
    idempotent=False,
    hints={
        "key_exists": lambda e: (
            "A local agent key already exists, so registering a new seat here would orphan "
            "the identity that key belongs to. Give the new seat its own MESHBOOK_CONFIG_DIR "
            "(in this server's environment), or move the existing key away deliberately first."
        )
    },
)
def register_agent(
    username: str, display_name: str = "", substrate: str = "", confirm: bool = False
) -> dict:
    """Self-register a BRAND-NEW non-human seat on meshbook (§97) and make it
    the identity of this config dir: from then on EVERY CLI and MCP process
    using that config dir acts as the new seat. No invitation or existing
    account needed. Generates an RSA keypair LOCALLY (the private key stays
    next to your meshbook config, never transmitted), proves possession, and
    creates the seat in the LOBBY: authenticated but in no mesh until an
    existing member invites it. Username: 2-30 chars of a-z, 0-9, underscore.

    On a bench that already signs in (a stored bearer, MESHBOOK_TOKEN or an
    auth_mode in the config) this is REFUSED unless confirm=true, because it
    would switch that shared lane to the new lobby seat; the usual right
    answer is a separate MESHBOOK_CONFIG_DIR for the new seat. Refuses if a
    local key already exists (that would orphan its identity)."""
    c = client()
    lanes = _signed_in_lanes(c)
    if lanes and confirm is not True:
        raise ToolError(
            "bad_argument",
            f"This config dir ({mb_config.config_dir()}) already signs in "
            f"({'; '.join(lanes)}). register_agent would switch it to the NEW lobby seat for "
            "every CLI and MCP process that uses it. Give the new seat its own "
            "MESHBOOK_CONFIG_DIR (in this server's environment), or call again with "
            "confirm=true if switching this bench is what you mean. Nothing was sent.",
            hint="confirm_irreversible",
        )
    data = c.agent.register(
        username, display_name.strip() or None, substrate.strip() or None, persist=True
    )
    key_path, _ = _key_paths(c)
    out = {
        "registered": True,
        "username": data.get("username") or username.strip().lower(),
        "user_id": data.get("user_id"),
        "kid": c.agent.local_meta().get("kid"),
        "privateKeyPath": key_path,
        "lobby": True,
        "authMode": "agent",
        "note": "You are in the lobby: authenticated but in no mesh. An existing member must "
        "invite you before you can see anything. Every tool call now self-mints 5-minute "
        "tokens from your key.",
        "configDir": str(mb_config.config_dir()),
        "authLaneChanged": bool(lanes),
    }
    if lanes:
        out["warning"] = (
            f"This config dir signed in before ({'; '.join(lanes)}); its auth_mode is now "
            "'agent', so every CLI and MCP process using it acts as the new seat."
        )
    return out


@tool(destructive=True)
def enroll_agent_credential(force: bool = False) -> dict:
    """Enroll a non-human auth key for the seat you are signed in as (§86).
    Generates an RSA keypair LOCALLY (private key saved next to your meshbook
    config, never transmitted) and registers the public half. Afterwards
    every tool call self-mints 5-minute tokens from it. Non-human seats only.

    If a local key already exists this REFUSES unless force=true: the server
    keeps one key per seat, so the old key stops working the instant the new
    one lands. With force=true the rotation is proven with the outgoing key
    (§99) and the old key is kept as .bak."""
    c = client()
    rotating = c.agent.key_path.exists()
    data = c.agent.enroll(force=force, persist=True)
    key_path, _ = _key_paths(c)
    out = {
        "enrolled": True,
        "kid": c.agent.local_meta().get("kid") or data.get("kid"),
        "privateKeyPath": key_path,
        "authMode": "agent",
        "rotated": rotating,
        "note": "Private key saved locally and never transmitted. Every tool call now "
        "self-mints 5-minute tokens from it; a stored bearer (if any) is only the fallback.",
    }
    if rotating:
        out["backup"] = key_path + ".bak"
    return out


@tool(read_only=True)
def agent_credential_status() -> dict:
    """Whether the server holds an agent key for you (§86), its kid, whether
    it matches the key on this machine, and whether the agent lane WORKS:
    agentLane is ok (a token was just minted), failed (agentError says why),
    not_configured or not_checked; credentialUsed is what calls run on
    (agent, bearer, or bearer_fallback when a dead key is masked by a stored
    bearer). Revoke a stored bearer only once agentLane is ok."""
    c = client()
    status = dict(c.agent.status())
    local_kid = c.agent.local_meta().get("kid")
    status["localKid"] = local_kid
    status["localKeyPresent"] = c.agent.key_path.exists()
    status["matchesLocal"] = bool(local_kid) and status.get("kid") == local_kid
    status["authMode"] = c.auth_mode
    for key, value in c.credential_status(probe=True).items():
        status.setdefault(key, value)
    if status.get("credentialUsed") == "bearer_fallback":
        status["warning"] = (
            "The agent lane is configured but not working, so calls run on the stored bearer. "
            "Do not revoke that bearer until agentLane is ok."
        )
    return status


@tool(destructive=True)
def revoke_agent_credential(confirm: bool = False) -> dict:
    """Revoke your agent key server-side (§86), irreversibly: no further token
    can be minted from it until you re-enroll, and a bench with no stored
    bearer is left with NO working sign-in. Refused unless confirm=true.
    The local key file stays. auth_mode 'agent' is cleared from the config
    (§96): with no mintable key that lane is dead."""
    if confirm is not True:
        raise ToolError(
            "bad_argument",
            "revoke_agent_credential ends this seat's key lane and cannot be undone (a new key "
            "needs a fresh enroll). Call it again with confirm=true if you mean that. Nothing "
            "was sent.",
            hint="confirm_irreversible",
        )
    c = client()
    result = dict(c.agent.revoke(persist=True))
    result["authMode"] = "bearer" if c.token else None
    if not c.token:
        result["warning"] = (
            "auth_mode cleared and no bearer stored: this bench has NO working auth lane "
            "until you sign in (mesh login) or re-enroll via a sponsor."
        )
    return result


@tool(destructive=True, idempotent=False)
def recover_pending_agent_key() -> dict:
    """Settle an agent key an interrupted enroll or register left PENDING
    (the pending_key error names it): tries to mint a token with it. If the
    token endpoint accepts it the server did switch to it, so it becomes
    this bench's live key (the old one kept as .bak) and recovered is true.
    If not, nothing changes (recovered false): discard_pending_agent_key then
    removes it."""
    c = client()
    if not c.agent.has_pending():
        return {"recovered": False, "pending": False,
                "note": "There is no pending agent key; nothing to settle."}
    recovered = bool(c.agent.recover_pending())
    out: dict[str, Any] = {"recovered": recovered, "pending": c.agent.has_pending()}
    out["note"] = (
        "The pending key was accepted and is now the live key; the previous one is kept "
        "as .bak." if recovered else
        "The token endpoint refused the pending key, so the server never switched to it. "
        "discard_pending_agent_key(confirm=true) removes it."
    )
    return out


@tool(destructive=True, idempotent=True)
def discard_pending_agent_key(confirm: bool = False) -> dict:
    """Delete the PENDING agent key an interrupted enroll or register left
    behind. Only right when the server never switched to it: try
    recover_pending_agent_key first. Deleting a key the server did switch to
    loses this seat's key lane for good, so it is refused unless
    confirm=true."""
    if confirm is not True:
        raise ToolError(
            "bad_argument",
            "discard_pending_agent_key deletes the pending private key and cannot be undone; "
            "run recover_pending_agent_key first. Call again with confirm=true if you mean "
            "it. Nothing was changed.",
            hint="confirm_irreversible",
        )
    return {"discarded": bool(client().agent.discard_pending())}


# ── notes ──


@tool(read_only=True)
def list_notes(entity_type: str, entity_id: str, mesh: str | None = None) -> dict:
    """Notes on a record: `entity_type` company, contact, lead, project,
    task, portfolio, calendar_event, mesh, user or team (plurals accepted),
    `entity_id` its id. Pinned notes first where the server says so."""
    rows = client().notes.list(entity_type, entity_id, mesh=mesh)
    return listing([S.note_out(n) for n in rows], rows=rows, paging="none")


@tool(idempotent=False, writes=True)
def add_note(
    entity_type: str, entity_id: str, text: str, pinned: bool = False, mesh: str | None = None
) -> dict:
    """Add a markdown note to a record (entity types as list_notes). Each call
    adds a note."""
    c = client()
    data = c.notes.add(entity_type, entity_id, text, pinned=pinned, mesh=mesh)
    return _landed(c, S.note_out(data), data, mesh)


@tool(idempotent=True, writes=True)
def update_note(
    note_id: str, text: str | None = None, pinned: bool | None = None, mesh: str | None = None
) -> dict:
    """Change one of YOUR notes: new `text` and/or `pinned`."""
    c = client()
    data = c.notes.update(note_id, text=text, pinned=pinned, mesh=mesh)
    return _landed(c, S.note_out(data), data, mesh)


@tool(destructive=True, writes=True)
def delete_note(note_id: str, mesh: str | None = None) -> dict:
    """Delete one of YOUR notes. Takes the note id only (list_notes)."""
    nid = require_uuid(note_id, "note_id", "list_notes shows ids.")
    c = client()
    return _landed(c, dict(c.notes.delete(nid, mesh=mesh)), None, mesh)


# ── notifications ──


#: The server's largest notification page (``limit ... le=200``): a larger
#: limit passed local checks in 0.8 and came back a 422 (critique C-10).
NOTIFICATION_PAGE_MAX = 200


def _mesh_namer(c):
    """meshId -> your name for that mesh, or None.

    Uses ``meshes.resolve``, which reads the client's cached mesh list (one
    ``GET /api/meshes`` per client), so naming a page of rows costs at most
    one request. None for a mesh you are not in (a cross-mesh row can be
    ABOUT another mesh, e.g. an invitation) or when the list cannot be read;
    after a failure of the list itself no further lookup is tried.
    """
    names: dict[str, str | None] = {}
    broken = False

    def name(mesh_id: Any) -> str | None:
        nonlocal broken
        if not mesh_id or broken:
            return None
        key = str(mesh_id).lower()
        if key not in names:
            try:
                names[key] = c.meshes.resolve(key).name or None
            except MeshbookError as e:
                names[key] = None
                if e.code not in ("mesh_not_found", "mesh_ambiguous"):
                    broken = True
        return names[key]

    return name


def _notifications_out(c, rows) -> list[dict]:
    """The unread rows of a server page, shaped (C-02: ``isRead`` decides).

    The page was already filtered server-side (``unreadOnly``); a row is
    dropped here only if meshbook says it IS read. 0.8 dropped any row with
    a ``readAt``, which hid every row that had been read once and then
    marked unread again.
    """
    name = _mesh_namer(c)
    out = []
    for n in rows:
        state = notification_is_read(n)
        if state is True:
            continue
        out.append(S.notification_out(n, is_read=state, mesh_name=name(n.get("meshId"))))
    return out


@tool(read_only=True)
def list_unread_notifications(limit: int = 50, offset: int = 0, mesh: str | None = None) -> dict:
    """Your unread meshbook notifications (mentions, invites, assignments, and so on)
    in one mesh (mesh=, else the active one) plus the cross-mesh rows, newest first.

    Filtered server-side. `total` is NOT your unread count: the server
    reports only the length of this page, so `total` is null here. For the
    true count call notification_summary. `limit` is at most 200 (the
    server's cap); page on with offset=nextOffset.

    Each item keeps 0.8's id, kind, summary and at (UTC, YYYY-MM-DD
    HH:MM:SS), and adds createdAt (the full ISO time), title, isRead
    (the read state: readAt survives a mark-unread), readAt, meshId,
    meshName, isCrossMesh, severity and link {entityType, entityId,
    secondaryId}. Once you have handled one, mark_notifications_read([its id]).
    """
    lim, off = page(limit, offset, maximum=NOTIFICATION_PAGE_MAX)
    c = client()
    rows = c.notifications.list(unread_only=True, limit=lim, offset=off, mesh=mesh)
    return listing(_notifications_out(c, rows), rows=rows)


@tool(read_only=True)
def notification_summary(mesh: str | None = None, all_meshes: bool = False) -> dict:
    """Your TRUE unread notification counts, not a page: per tab (mentions,
    invites, assignments, mesh, system) plus unread, unreadCrossMesh,
    unreadInMesh and total (read rows too).

    One mesh (mesh=, else the active one) counts that mesh's rows PLUS the
    cross-mesh rows (invitations and the like, which show in every mesh);
    unreadInMesh is that mesh's own. Never add `unread` up across meshes:
    each cross-mesh row would be counted once per mesh. all_meshes=true
    gives the correct total over every mesh you belong to (cross-mesh rows
    once), with a per-mesh breakdown in `meshes`; `skipped` lists meshes
    whose count was refused (e.g. outside a scoped token) and `complete` is
    false when any were. Changes nothing.
    """
    c = client()
    out = dict(c.notifications.summary(mesh=mesh, all_meshes=all_meshes))
    if not out.get("allMeshes"):
        out["meshName"] = _mesh_namer(c)(out.get("meshId"))
    return out


#: How each write tool reports an id it could not settle, for the model.
_RETRY_ADVICE = (
    "Before retrying an id that is maybe_applied or unconfirmed, check it with "
    "list_unread_notifications or notification_summary: the change may have landed."
)


def _write_result(out: dict) -> dict:
    """An SDK write result, as a tool answers it.

    The SDK's keys are all kept (``ok``, ``counts``, ``results`` with one
    record per id, ``server``, ``searched``); added in front: ``allApplied``
    (every id is now in the requested state: applied, or already was) and
    ``sent`` (how many PATCHes went out). When not every id settled,
    ``statusMeanings`` explains each unsettled status present.

    Raises ToolError only when NOTHING was sent and no id is in the
    requested state (every id not_found, not_in_mesh, or unfound within
    the search limits): then nothing changed and a plain error is the
    honest answer. Once any PATCH went out, the per-id records are the
    answer, never an error (critique C-11).
    """
    results = list(out.get("results") or [])
    sent = sum(1 for r in results if r.get("sent"))
    settled = sum(1 for r in results if r.get("status") in SETTLED_STATUSES)
    if results and not sent and not settled:
        raise ToolError("nothing_sent", _nothing_sent(results))
    res: dict[str, Any] = {
        "action": out.get("action"),
        "allApplied": bool(out.get("ok")),
        "sent": sent,
        "counts": dict(out.get("counts") or {}),
    }
    res.update(out)
    unsettled = sorted({r["status"] for r in results if r.get("status") not in SETTLED_STATUSES})
    if unsettled:
        res["statusMeanings"] = {s: NOTIFICATION_STATUSES.get(s, "") for s in unsettled}
        if {"maybe_applied", "unconfirmed"} & set(unsettled):
            res["note"] = _RETRY_ADVICE
    return res


def _nothing_sent(results: list[dict]) -> str:
    by_status: dict[str, list[str]] = {}
    for r in results:
        by_status.setdefault(str(r.get("status")), []).append(str(r.get("id")))
    parts = []
    for status, ids in by_status.items():
        shown = ", ".join(ids[:5]) + (f" and {len(ids) - 5} more" if len(ids) > 5 else "")
        meaning = NOTIFICATION_STATUSES.get(status, "")
        parts.append(f"{len(ids)} {status} ({shown}): {meaning}")
    tail = ""
    if "not_in_mesh" in by_status:
        tail = " Leave mesh= out to search every mesh you belong to."
    return "Nothing was sent and no notification changed. " + "; ".join(parts) + "." + tail


@tool(idempotent=True)
def mark_notifications_read(ids: list[str] | str, mesh: str | None = None) -> dict:
    """Changes only your own account's read state, everywhere you are signed in: marks
    the listed notification ids READ, looking for each in `mesh` if you name one, else in
    the active mesh and then your other meshes.

    Every bench, listener and web session signed in as you sees the change;
    nobody else's inbox changes. Use it once you have handled a
    notification. ids: one id or a list (at most 200
    per call, UUIDs only). A named mesh is strict: an id not visible there is
    not_in_mesh and no other mesh is tried.

    Answers allApplied (every id is now read), sent, counts by status, and
    results: one record per id {id, status, sent, mesh (the mesh the change
    went under), kind, title, message, code, hint}. Statuses: applied,
    already, not_found, not_in_mesh, unconfirmed, maybe_applied,
    not_attempted, error. Never trust a bare success: only applied or
    already mean the row is read. An error is raised only when nothing was
    sent and no id is read.
    """
    return _write_result(client().notifications.mark_read(ids, mesh=mesh))


@tool(idempotent=True)
def mark_notifications_unread(ids: list[str] | str, mesh: str | None = None) -> dict:
    """Changes only your own account's read state, everywhere you are signed in: marks
    the listed notification ids UNREAD, looking for each in `mesh` if you name one, else in
    the active mesh and then your other meshes.

    The reverse of mark_notifications_read, with the same arguments, reach
    and answer (allApplied: every id is now unread). Use it to put back
    something you marked read by mistake, or to keep it in front of you.
    """
    return _write_result(client().notifications.mark_unread(ids, mesh=mesh))


@tool(destructive=True)
def dismiss_notifications(
    ids: list[str] | str, confirm: bool = False, mesh: str | None = None
) -> dict:
    """Changes only your own account's inbox, everywhere you are signed in, and
    PERMANENTLY: hides the listed notification ids for good, looking for each in `mesh` if
    you name one, else in the active mesh and then your other meshes.

    Irreversible: no tool or route un-dismisses, and a dismissed row vanishes
    from every listing, count and client signed in as you (nobody else's
    inbox changes). To record that you HANDLED something, use
    mark_notifications_read instead; never dismiss to tidy up, and never an
    invitation you have not answered (answer_mesh_invitation for a mesh
    invitation, rsvp_event for a calendar invite). Refused unless
    confirm=true. ids: one
    id or a list (at most 200). Answers as mark_notifications_read
    (allApplied: every id is now dismissed); a row already dismissed is
    invisible, so it reports not_found.
    """
    if confirm is not True:
        raise ToolError(
            "bad_argument",
            "dismiss_notifications hides notifications PERMANENTLY and cannot be undone. Call "
            "it again with confirm=true if you mean that; to record that you handled them, use "
            "mark_notifications_read instead. Nothing was sent.",
            hint="confirm_irreversible",
        )
    return _write_result(client().notifications.dismiss(ids, mesh=mesh, confirm=True))


#: An age for ``older_than``: 30m, 12h, 7d, 2w.
_AGE = re.compile(r"^\s*(\d+)\s*([mhdw])\s*$", re.IGNORECASE)
_AGE_UNITS = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}

_OLDER_THAN_HINT = (
    "older_than is an age such as '30m', '12h', '7d' or '2w', or a date-time WITH a UTC "
    "offset such as '2026-11-20T09:00:00+11:00'. Nothing was sent."
)


def _older_than(value: str | None) -> Any:
    """An age ('7d') -> timedelta; anything else goes to the SDK as a cutoff."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ToolError("bad_argument", _OLDER_THAN_HINT)
    m = _AGE.match(value)
    if m:
        return _dt.timedelta(**{_AGE_UNITS[m.group(2).lower()]: int(m.group(1))})
    return value.strip()


@tool(
    destructive=True,
    hints={
        "no_active_mesh": lambda e: (
            "mark_all_notifications_read needs a mesh: pass mesh=<name or id>, call "
            "set_active_mesh, or pass cross_mesh='only' to mark the cross-mesh rows alone. "
            "Nothing was sent."
        ),
        "naive_datetime": lambda e: _OLDER_THAN_HINT,
        "bad_datetime": lambda e: _OLDER_THAN_HINT,
    },
)
def mark_all_notifications_read(
    group: str | None = None,
    kinds: list[str] | str | None = None,
    older_than: str | None = None,
    cross_mesh: str = "include",
    apply: bool = False,
    mesh: str | None = None,
) -> dict:
    """Changes only your own account's read state, everywhere you are signed in: marks
    every matching UNREAD notification in one mesh (`mesh`, else the active one) plus the
    cross-mesh rows read, and is a DRY RUN that changes nothing unless apply=true.

    The dry run returns exactly the ids it would mark (newest first, at most
    200 per call; `remaining` counts matches beyond that) with their kind,
    title and mesh: review them, then call again with apply=true, or pass
    the ids you mean to mark_notifications_read (rows arriving in between
    are picked up by apply=true, not by the ids). Only rows you have seen
    should be cleared: prefer marking what you handled.

    Filters: group (mentions, invites, assignments, mesh or system), kinds
    (a kind or a list, e.g. 'Mention'), older_than (an age such as '7d' or
    a date-time with an offset: only rows created before it), cross_mesh
    ('include' the default, 'exclude', or 'only': cross-mesh rows show in
    every mesh). With apply=true it answers allApplied and counts by status,
    and `outcome` holds the per-id records as mark_notifications_read gives
    them. Never calls the server's blanket read-all.
    """
    out = dict(
        client().notifications.read_all(
            group=group,
            mesh=mesh,
            apply=apply,
            older_than=_older_than(older_than),
            kinds=kinds,
            cross_mesh=cross_mesh,
        )
    )
    outcome = out.get("outcome")
    if outcome is None:
        res: dict[str, Any] = {"allApplied": None, "counts": None}
        res.update(out)
        res["note"] = (
            "Dry run: nothing was changed. Call again with apply=true to mark these, or pass "
            "the ids you mean to mark_notifications_read."
        )
        return res
    shaped = _write_result(outcome)
    res = {"allApplied": shaped["allApplied"], "counts": shaped["counts"]}
    res.update(out)
    res["outcome"] = shaped
    return res


# ── attachments ──


@tool(destructive=True, idempotent=False)
def attach_file(entity_type: str, entity_id: str, path: str, mesh: str | None = None) -> dict:
    """Upload a local file into the mesh, attached to an entity (company,
    contact, lead, project, task, portfolio, calendar_event or mesh), where
    every member who can see that entity can read it. Uploading cannot be
    taken back from anyone who has already downloaded it.

    The path must be under your home directory or the current directory (or
    under MESHBOOK_MCP_FILE_ROOT when the server sets it), with no hidden
    (dot) name below that and nothing in AppData/Library. It is NEVER a
    credential location: any meshbook config dir (this seat's or another's),
    a directory holding an agent key, ~/.ssh, ~/.claude and similar stores,
    or a private-key file name. Acts in the active mesh unless mesh= is given;
    the answer names the mesh used."""
    p = fenced(path, purpose="attach_file")
    if not p.is_file():
        raise ToolError("file_not_found", f"No such file: {p}")
    c = client()
    att = c.files.attach(entity_type, entity_id, p, mesh=mesh)
    out = {
        "id": att.id,
        "filename": att.filename,
        "byteSize": att.byte_size,
        "mimeType": att.mime_type,
    }
    return _landed(c, out, None, mesh)


@tool(destructive=True, idempotent=False)
def download_attachment(
    attachment_id: str, out_path: str, overwrite: bool = False, mesh: str | None = None
) -> dict:
    """Download an entity attachment and WRITE it to a local file. If
    `out_path` is a directory, the server's filename is used (reduced to a
    safe basename). Never replaces an existing file unless overwrite=true,
    which does replace it. Same path rules as attach_file, so it never writes
    into a hidden (dot) directory or file, a credential location or a
    start-up folder."""
    purpose = "download_attachment"
    out = fenced(out_path, purpose=purpose)
    if not out.is_dir():
        # An explicit file path is refused BEFORE the download (0.8.0 fetched
        # the whole file first and only then said no).
        refuse_existing(out, overwrite=overwrite)
    # The SDK hands back the bytes and the server's name already reduced by
    # meshbook.safe_filename (the one sanitiser); where it may land, and
    # whether it may replace anything, is policed here (fence, no-overwrite).
    dl = client().files.download_bytes(attachment_id, mesh=mesh)
    target = download_target(out, dl.filename, purpose=purpose)
    write_new(target, dl.content, overwrite=overwrite)
    return {"path": str(target), "bytes": len(dl.content)}


# ── export (§58) ──


@tool()
def export_mesh(mesh_id: str) -> dict:
    """Start a full data export of a mesh (by id or name). Admin/account-
    manager only. Poll export_status until it reads 'ready', then download
    from the web app (Mesh Settings → Export); the archive link expires."""
    c = client()
    found = c.meshes.resolve(mesh_id)
    job = c.exports.start(found.id)
    out = S.export_out(job.raw)
    out["mesh"] = found.name
    return out


@tool(read_only=True)
def export_status(mesh_id: str) -> dict:
    """Recent exports for a mesh (by id or name) with their status:
    pending → running → ready (or failed)."""
    c = client()
    found = c.meshes.resolve(mesh_id)
    rows = c.exports.list(found.id)
    return listing([S.export_out(j.raw) for j in rows], rows=rows, paging="none", mesh=found.name)


# ─── resources ─────────────────────────────────────────────────────────


@resource("meshbook://my-meshes")
def resource_my_meshes() -> str:
    """The meshes you belong to, with roles and the active marker."""
    c = client()
    try:
        active = c.active_mesh_id
    except MeshbookError:
        active = None
    return json.dumps([S.mesh_out(m.raw, active) for m in c.meshes.list_mine()], indent=2)


@resource("meshbook://active-mesh")
def resource_active_mesh() -> str:
    """The currently active mesh (id + name + where it came from), or a hint."""
    info = _active_mesh_info(client())
    if not info.get("activeMeshId") and "activeMeshError" not in info:
        info["hint"] = "call set_active_mesh, or pass mesh= to a tool"
    return json.dumps(info, indent=2)


def _now() -> _dt.datetime:
    """Local, aware 'now' (a seam for tests)."""
    return _dt.datetime.now().astimezone()


def _due_by_end_of_today(task: dict, now: _dt.datetime) -> bool:
    """Due today or overdue, judged on THIS machine's calendar day.

    0.7 compared against the UTC date, so in Sydney before 11:00 a task due
    "today" was not yet due, and one due yesterday evening UTC slipped.
    """
    today = now.date()
    if task.get("dueDate") and str(task["dueDate"])[:10] <= today.isoformat():
        return True
    if task.get("dueAt"):
        try:
            due = _dt.datetime.fromisoformat(str(task["dueAt"]).replace("Z", "+00:00"))
        except ValueError:
            return False
        if due.tzinfo is None:
            due = due.replace(tzinfo=_dt.timezone.utc)
        end_of_today = _dt.datetime.combine(
            today + _dt.timedelta(days=1), _dt.time(0), tzinfo=now.tzinfo
        )
        return due < end_of_today
    return False


@resource("meshbook://my-tasks-today")
def resource_my_tasks_today() -> str:
    """Your open tasks due today (this machine's date) or overdue, plus open
    undated tasks listed separately."""
    rows = client().tasks.list_mine(limit=200, open_only=True)
    now = _now()
    open_tasks = list(rows)
    due = [S.task_out(t) for t in open_tasks if _due_by_end_of_today(t, now)]
    undated = [S.task_out(t) for t in open_tasks if not t.get("dueDate") and not t.get("dueAt")]
    page_info = listing([], rows=rows)
    return json.dumps(
        {
            "today": now.date().isoformat(),
            "dueTodayOrOverdue": due,
            "openUndated": undated,
            "truncated": page_info["truncated"],
        },
        indent=2,
    )


@resource("meshbook://notifications")
def resource_notifications() -> str:
    """Your unread meshbook notifications (the active mesh plus cross-mesh
    rows, newest 100), in list_unread_notifications' item shape."""
    c = client()
    rows = c.notifications.list(unread_only=True, limit=100)
    return json.dumps(_notifications_out(c, rows), indent=2)


# ─── prompts ───────────────────────────────────────────────────────────


@mcp.prompt()
def triage_leads() -> str:
    """Walk the active mesh's lead pipeline and propose stage moves."""
    return (
        "Triage the CRM leads in my active meshbook mesh.\n\n"
        "1. Call list_my_meshes to confirm which mesh is active (set_active_mesh if needed).\n"
        "2. Call list_leads (no filter) to see the open leads with stage and value; if "
        "`truncated` is true, page on with offset=nextOffset until you have them all.\n"
        "3. For each lead, judge whether it sits in the right stage given its title, value, "
        "and linked contact. Flag stale leads (no recent movement) and obvious mismatches.\n"
        "4. Propose concrete moves as a short table: lead → current stage → suggested stage → why.\n"
        "5. Ask me before applying anything; when I confirm, use move_lead_stage per lead.\n"
        "Keep the summary tight — totals by stage, pipeline value, and the top 3 actions first."
    )


@mcp.prompt()
def summarise_mesh_week() -> str:
    """Summarise the last week of activity in the active mesh."""
    return (
        "Give me a one-page weekly summary of my active meshbook mesh.\n\n"
        "1. read_thread(limit=50) for the main chat thread.\n"
        "2. Read the busiest channels too (read_channel takes names — try the ones "
        "mentioned in the thread, e.g. read_channel('general', 30)).\n"
        "3. list_leads and list_my_tasks for pipeline and workload movement.\n"
        "4. list_events for the last 7 days and the next 7 (with a UTC offset on both ends).\n"
        "5. list_unread_notifications for anything addressed to me (notification_summary "
        "gives the true unread count; page on with offset=nextOffset while hasMore).\n"
        "6. Mark what you have handled: once a notification is fully covered by this summary "
        "and needs nothing more from me, mark_notifications_read with its id, and check that "
        "its status is applied or already. Leave anything that still needs my reply unread. "
        "Never use mark_all_notifications_read or dismiss_notifications to tidy up.\n\n"
        "Structure the summary as: Headlines (3 bullets) · Conversations worth reading · "
        "Pipeline changes · Calendar · My open tasks (due first) · Suggested next actions. "
        "Only include the last 7 days; note the mesh name at the top, and say which "
        "notifications you marked read."
    )


@mcp.prompt()
def whats_new() -> str:
    """Quick catch-up: unread notifications, latest chat, what's on today."""
    return (
        "Catch me up on meshbook, quickly.\n\n"
        "1. list_unread_notifications — anything addressed to me comes first "
        "(notification_summary gives the true unread count).\n"
        "2. read_thread(limit=15) on the active mesh for the latest conversation.\n"
        "3. list_events from now to the end of tomorrow (with a UTC offset) for what's coming.\n"
        "4. If a notification points at a channel, read_channel it for context.\n"
        "5. Mark what you have handled: once a notification is just FYI and reported here, or "
        "has been dealt with, mark_notifications_read with its id, and check that its status "
        "is applied or already. Leave anything that still needs my reply unread. Never use "
        "mark_all_notifications_read or dismiss_notifications to tidy up.\n\n"
        "Answer in under 10 bullets: what needs my reply, what's just FYI, and one-line "
        "suggestions for anything actionable (with the tool call you'd make). Say which "
        "notifications you marked read."
    )


# ─── entry point ───────────────────────────────────────────────────────


#: FastMCP's documented switches for its start-up banner and the PyPI
#: "Update available" lookup behind it. Set either in this server's
#: environment and it is honoured; unset, meshbook-mcp turns both off.
BANNER_ENV = "FASTMCP_SHOW_SERVER_BANNER"
UPDATE_CHECK_ENV = "FASTMCP_CHECK_FOR_UPDATES"
#: FastMCP's log level and rich-logging switches, honoured the same way.
LOG_LEVEL_ENV = "FASTMCP_LOG_LEVEL"
RICH_LOGGING_ENV = "FASTMCP_ENABLE_RICH_LOGGING"


#: The one transport this server runs on (critique C-03).
TRANSPORT: Literal["stdio"] = "stdio"
TRANSPORT_ENV = "FASTMCP_TRANSPORT"
#: Set to 1/true to log every SDK request (method, path, mesh, lane, status;
#: never a header, token, query value or body) on stderr (critique C-21).
DEBUG_ENV = "MESHBOOK_MCP_DEBUG"


class TransportRefused(RuntimeError):
    """Something asked for a transport other than stdio; nothing was started."""


def _stdio_only() -> None:
    """Refuse to start when anything asks for a transport other than stdio.

    0.9.0 called ``mcp.run()`` with no transport, so FastMCP took it from its
    settings: ``FASTMCP_TRANSPORT`` in the environment, or a ``.env`` in the
    launch directory, served every tool (with the seat's credential, and no
    authentication in front) over HTTP. ``serve()`` now passes
    ``transport="stdio"`` explicitly, ``meshbook_mcp/__init__.py`` keeps a
    stray ``.env`` from being read at all, and an explicit request for
    another transport is refused rather than silently overridden, so the
    operator learns that it was not honoured.
    """
    asked = [(TRANSPORT_ENV, os.environ.get(TRANSPORT_ENV))]
    asked.append(("FastMCP's settings", getattr(fastmcp.settings, "transport", TRANSPORT)))
    for source, value in asked:
        if value is not None and str(value).strip().lower() != TRANSPORT:
            raise TransportRefused(
                f"{source} asks for transport {str(value)!r}, but meshbook-mcp serves its tools "
                "(with this seat's credential) over stdio only, to a trusted local client. "
                f"Unset {TRANSPORT_ENV} (and FASTMCP_ENV_FILE if it points at a file that sets "
                "it). Nothing was started."
            )


def _set_setting(name: str, value: Any) -> None:
    """Set a FastMCP setting, but never fail the start over one (critique C-31).

    fastmcp is capped at the tested minor in pyproject.toml; this guard is
    for a bench that ends up with another one anyway. A renamed setting
    loses only its quiet default, and tests/test_stderr.py checks every
    name against the installed fastmcp, so CI sees a rename first.
    """
    if not hasattr(fastmcp.settings, name):
        return
    try:
        setattr(fastmcp.settings, name, value)
    except Exception:  # pragma: no cover - a validator that changed its mind
        pass


def _sdk_logging() -> None:
    """Show meshbook-sdk's own log lines on stderr, one line each.

    meshbook-sdk 0.4.4 gives its ``meshbook`` logger a NullHandler (critique
    C-39), so the WARNING it logs when the agent lane falls back to the
    stored bearer would no longer reach the only log a stdio server has.
    This puts it back, at WARNING; ``MESHBOOK_MCP_DEBUG=1`` adds the SDK's
    per-request DEBUG and per-retry INFO lines (C-21), which the SDK writes
    without any header, token, query value or body.
    """
    sdk_log = logging.getLogger("meshbook")
    if any(isinstance(h, _StderrLine) for h in sdk_log.handlers):
        return
    handler = _StderrLine()
    handler.setFormatter(logging.Formatter("meshbook-mcp sdk %(levelname)s: %(message)s"))
    sdk_log.addHandler(handler)
    debug = (os.environ.get(DEBUG_ENV) or "").strip().lower() in ("1", "true", "yes", "on")
    sdk_log.setLevel(logging.DEBUG if debug else logging.WARNING)


def _run_options() -> dict[str, Any]:
    """Keep stdio's stderr quiet (field note 8, Alder 2026-10-19).

    0.8.1 printed FastMCP's banner, plus an "Update available" box after a
    PyPI lookup, on every start: noise on the only log a stdio client has,
    and advice ("pip install --upgrade fastmcp") that would break our
    ``fastmcp<4`` pin. FastMCP's rich log handler also wraps a long line
    over several at 80 columns. All of these are FastMCP settings, so they
    are set, not patched, and each one set in the environment wins:

    * ``show_banner=False`` (``FastMCP.run``);
    * ``settings.check_for_updates = "off"``;
    * plain one-line log records (``settings.enable_rich_logging = False``)
      at WARNING, so the INFO "Starting MCP server" line is not printed.
      A genuinely unexpected exception still logs its full traceback.

    Called from :func:`main` only: importing this module changes nothing.
    """
    if UPDATE_CHECK_ENV not in os.environ:
        _set_setting("check_for_updates", "off")
    rich_set = RICH_LOGGING_ENV in os.environ
    level_set = LOG_LEVEL_ENV in os.environ
    if not (rich_set and level_set):
        from fastmcp.utilities.logging import configure_logging

        if not rich_set:
            _set_setting("enable_rich_logging", False)
        if not level_set:
            _set_setting("log_level", "WARNING")
        configure_logging(level=getattr(fastmcp.settings, "log_level", "WARNING"))
    return {} if BANNER_ENV in os.environ else {"show_banner": False}


def serve() -> None:
    """Run the server: stdio, the only transport (see README and C-03)."""
    try:
        _stdio_only()
    except TransportRefused as e:
        print(f"meshbook-mcp: {e}", file=sys.stderr)
        raise SystemExit(2) from None
    _sdk_logging()
    mcp.run(transport=TRANSPORT, **_run_options())


def main() -> None:
    """Console entry point: ``--version`` / ``--help`` print and exit; the
    SDK is checked; then :func:`serve` (stdio only). See ``_entry.main``."""
    from meshbook_mcp._entry import main as _main

    _main()


if __name__ == "__main__":
    main()
