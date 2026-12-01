"""Where a call acted, and only what the server showed (meshbook-mcp 0.10.0).

* C-01: a channel id from another mesh than the one in effect is refused,
  nothing sent, with a model-facing way out; channel answers name the
  channel's mesh.
* C-07: every mesh-scoped write answers mesh/meshId/meshSource, so a write
  that landed in a mesh another session made active is visible.
* C-12: no answer is built from nothing (move_lead_stage's receipt,
  add_channel_member's member list, empty bodies).
* C-13: chat and notification `at` is UTC; createdAt is added.
* C-05, C-06, C-14, C-15, C-16, C-18/C-21: vocabulary, the before= hint,
  event arithmetic, partial tag writes, contacts by company, versions.
"""
from __future__ import annotations

import asyncio

import pytest

from meshbook_mcp import server
from tests._fakes import CH1, CO1, MESH, MESH2, P1, T1, U2, Err, ok, ok_list, unpaged_list
from tests.conftest import write_config

CH2 = "77777777-0000-0000-0000-000000000002"
CAL = "/api/calendar-events"
SYD = "Australia/Sydney"
TASK = {"id": T1, "title": "Draft", "status": "NotStarted", "priority": "High",
        "projectId": P1, "projectName": "Books"}
PROJECTS = ok_list([{"id": P1, "name": "Books", "code": "BK", "status": "Active"}])


def _foreign_channel(api):
    api.add("GET", f"/api/channels/{CH2}",
            ok({"id": CH2, "name": "ops", "channelType": "group", "meshId": MESH2}))


# ─── C-01: a channel of another mesh ───────────────────────────────────


def test_a_channel_id_from_another_mesh_is_refused_with_a_way_out(api):
    _foreign_channel(api)
    with pytest.raises(server.MeshbookError) as exc:
        server.post_channel(CH2, "deploy done")
    e = exc.value
    assert e.code == "mesh_mismatch" and e.hint == "match_mesh"
    assert "Nothing was sent" in e.message and "pass mesh=<that mesh> explicitly" in e.message
    assert api.calls("POST", f"/api/channels/{CH2}/messages") == []


@pytest.mark.parametrize("call", [
    lambda: server.read_channel(CH2),
    lambda: server.list_channel_members(CH2),
    lambda: server.add_channel_member(CH2, U2),
    lambda: server.remove_channel_member(CH2, U2),
])
def test_every_channel_tool_refuses_a_foreign_channel_id(api, call):
    _foreign_channel(api)
    with pytest.raises(server.MeshbookError) as exc:
        call()
    assert exc.value.code == "mesh_mismatch"
    assert not [r for r in api.requests if r.get_method() != "GET"]
    assert api.calls("GET", f"/api/channels/{CH2}/messages") == []


def test_posting_in_the_channels_mesh_on_purpose_names_that_mesh(api):
    _foreign_channel(api)
    api.add("POST", f"/api/channels/{CH2}/messages", ok({"id": "m-9", "channelId": CH2}))
    out = server.post_channel(CH2, "deploy done", mesh=MESH2)
    assert out["posted"] == "m-9" and out["channel"] == "ops"
    assert (out["mesh"], out["meshId"], out["meshSource"]) == ("Second Mesh", MESH2, "call")
    assert api.last.get_header("X-active-mesh-id") == MESH2


def test_with_no_mesh_in_effect_a_channel_acts_in_its_own_mesh_and_says_so(router):
    write_config(token="mb_token_test")                        # no active mesh at all
    router.add("GET", "/api/meshes", unpaged_list([
        {"id": MESH2, "name": "Second Mesh", "meshType": "family", "memberRole": "member"}]))
    router.add("GET", f"/api/channels/{CH2}",
               ok({"id": CH2, "name": "ops", "channelType": "group", "meshId": MESH2}))
    router.add("GET", f"/api/channels/{CH2}/messages", ok({"items": [
        {"id": "m1", "bodyMd": "x", "createdAt": "2026-12-01T00:00:00Z"}], "hasMore": False}))
    out = server.read_channel(CH2)
    assert (out["mesh"], out["meshId"], out["meshSource"]) == ("Second Mesh", MESH2, "channel")


# ─── C-07: every write says where it landed ────────────────────────────


def test_a_write_names_the_mesh_the_call_picked(api):
    api.add("GET", "/api/projects", PROJECTS)
    api.add("POST", "/api/tasks", ok(TASK))
    out = server.create_task("Draft", "Books", mesh="Second Mesh")
    assert (out["mesh"], out["meshId"], out["meshSource"]) == ("Second Mesh", MESH2, "call")
    assert api.last.get_header("X-active-mesh-id") == MESH2


def test_another_session_switching_the_active_mesh_is_visible_in_the_answer(api):
    """Session A posts; session B (or `mesh meshes use`) switches the SHARED
    config's mesh; A's next write without mesh= lands there. 0.9.0 answered
    {posted} and A could not tell."""
    api.add("POST", f"/api/entities/mesh/{MESH}/chat", ok({"id": "m-1"}))
    api.add("POST", f"/api/entities/mesh/{MESH2}/chat", ok({"id": "m-2"}))
    first = server.post_chat("one")
    write_config(token="mb_token_test", active_mesh_id=MESH2)  # the other session
    second = server.post_chat("two")
    assert (first["meshId"], first["meshSource"]) == (MESH, "config")
    assert (second["mesh"], second["meshId"], second["meshSource"]) == (
        "Second Mesh", MESH2, "config")


def test_meshbook_mesh_in_the_environment_is_named_as_the_source(api, monkeypatch):
    monkeypatch.setenv("MESHBOOK_MESH", "Second Mesh")
    api.add("PATCH", f"/api/tasks/{T1}", ok(dict(TASK, status="Done")))
    out = server.mark_task_done(T1)
    assert (out["meshId"], out["meshSource"]) == (MESH2, "env")


def test_reads_of_chat_name_their_mesh(api):
    api.add("GET", f"/api/entities/mesh/{MESH}/chat", ok({"items": [], "hasMore": False}))
    out = server.read_thread()
    assert (out["mesh"], out["meshId"]) == ("Tyl Mesh", MESH)


def test_every_mesh_scoped_write_tool_says_it_acts_in_the_active_mesh():
    tools = asyncio.run(server.mcp.list_tools())
    own_wording = {"attach_file", "mark_notifications_read", "mark_notifications_unread",
                   "dismiss_notifications", "mark_all_notifications_read",
                   "download_attachment", "answer_mesh_invitation"}  # mesh= is the invited mesh
    missing = [
        t.name for t in tools
        if "mesh" in (t.parameters or {}).get("properties", {})
        and not (t.annotations and t.annotations.readOnlyHint)
        and t.name not in own_wording
        and server.WRITES_IN_MESH not in (t.description or "")
    ]
    assert missing == []


def test_a_delete_names_its_mesh(api):
    api.add("DELETE", f"/api/tasks/{T1}", ok({"id": T1, "deleted": True}))
    out = server.delete_task(T1, mesh=MESH2)
    assert out["deleted"] is True and out["meshId"] == MESH2 and out["meshSource"] == "call"


# ─── C-12: nothing built from nothing ──────────────────────────────────


def test_mark_task_done_on_an_empty_answer_is_an_error_not_done(api):
    api.add("PATCH", f"/api/tasks/{T1}", ok({}))
    with pytest.raises(server.MeshbookError) as exc:
        server.mark_task_done(T1)
    assert exc.value.code == "bad_response" and exc.value.hint == "check_before_retry"
    assert "check with a list or get tool" in exc.value.message


def test_post_chat_on_an_empty_answer_is_an_error_not_posted_null(api):
    api.add("POST", f"/api/entities/mesh/{MESH}/chat", ok({}))
    with pytest.raises(server.MeshbookError) as exc:
        server.post_chat("hello")
    assert exc.value.code == "bad_response"


def test_add_channel_member_believes_the_member_list_only(api):
    api.add("GET", f"/api/meshes/{MESH}/channels",
            [{"id": CH1, "name": "general", "meshId": MESH}])
    api.add("GET", "/api/users", ok_list([{"id": U2, "username": "wren", "displayName": "Wren"}]))
    api.add("POST", f"/api/channels/{CH1}/members", ok_list([{"userId": "someone-else"}]))
    out = server.add_channel_member("general", "@wren")
    assert out["added"] == "wren" and out["confirmed"] is False
    assert "list_channel_members" in out["note"]


def test_remove_channel_member_reports_what_the_server_said(api):
    api.add("GET", f"/api/meshes/{MESH}/channels",
            [{"id": CH1, "name": "general", "meshId": MESH}])
    api.add("GET", "/api/users", ok_list([{"id": U2, "username": "wren", "displayName": "Wren"}]))
    api.add("DELETE", f"/api/channels/{CH1}/members/{U2}", ok({"removed": False}))
    out = server.remove_channel_member("general", "@wren")
    assert out["removed"] == "wren" and out["serverRemoved"] is False


# ─── C-13: times are UTC, and say so ───────────────────────────────────


def test_chat_at_is_utc_and_created_at_is_added(api):
    api.add("GET", f"/api/entities/mesh/{MESH}/chat", ok({"items": [
        {"id": "m1", "bodyMd": "x", "createdAt": "2026-12-02T10:04:11+11:00"}],
        "hasMore": False}))
    item = server.read_thread()["items"][0]
    assert item["at"] == "2026-12-01 23:04:11"
    assert item["createdAt"] == "2026-12-02T10:04:11+11:00"
    desc = {t.name: t.description for t in asyncio.run(server.mcp.list_tools())}
    assert "UTC" in desc["read_thread"] and "UTC" in desc["read_channel"]


def test_notification_at_is_utc_and_created_at_is_added(api):
    api.add("GET", "/api/notifications", unpaged_list([
        {"id": "n-1", "kind": "mention", "isRead": False,
         "createdAt": "2026-12-02T10:04:11+11:00"}]))
    item = server.list_unread_notifications()["items"][0]
    assert item["at"] == "2026-12-01 23:04:11"
    assert item["createdAt"] == "2026-12-02T10:04:11+11:00"


# ─── C-05: one vocabulary ──────────────────────────────────────────────


def test_project_status_filter_uses_the_sdk_vocabulary(api):
    api.add("GET", "/api/projects", ok_list([]))
    server.list_projects(status=" Completed ")
    assert api.query()["statusFilter"] == "completed"
    with pytest.raises(server.MeshbookError) as exc:
        server.list_projects(status="done")
    assert exc.value.hint == "fix_argument" and exc.value.details["allowed"] == [
        "active", "completed"]


def test_the_mcp_canon_is_the_sdks():
    from meshbook import vocab

    from meshbook_mcp import _core

    assert _core.canon("in-progress", "task_status", "status") == "InProgress"
    assert _core.canon("events", "entity_type", "entity_type") == vocab.canon(
        "events", "entity_type", "entity_type") == "calendar_event"
    assert server.STATUSES == vocab.TASK_STATUSES and server.PRIORITIES == vocab.TASK_PRIORITIES


# ─── C-06: the before= cursor on today's server ────────────────────────


def test_a_failed_before_cursor_is_explained_for_the_model(api):
    api.add("GET", f"/api/entities/mesh/{MESH}/chat",
            Err(500, {"error": {"code": "internal_error", "message": "Internal error"}}))
    with pytest.raises(server.MeshbookError) as exc:
        server.read_thread(before="2026-11-01T00:00:00Z")
    assert exc.value.hint == "before_cursor_failed"
    assert "Older pages cannot be read until the server is fixed" in exc.value.message


# ─── C-14: the SDK's calendar arithmetic ───────────────────────────────


def test_an_all_day_event_on_a_dst_day_ends_at_the_next_local_midnight(api):
    """Sydney's clocks go forward on 2026-10-04: that day has 23 hours.
    0.9.0 added 24 absolute hours and stored an end of 01:00 on the 5th."""
    api.add("GET", CAL, ok_list([]))
    api.add("POST", CAL, ok({"id": "ev-1", "title": "Away", "isAllDay": True}))
    server.create_event("Away", "2026-10-04T00:00:00+10:00", all_day=True, tz=SYD)
    assert api.body()["endAt"] == "2026-10-05T00:00:00+11:00"


def test_moving_an_all_day_event_keeps_its_days_across_dst(api):
    stored = {"id": "ev-1", "title": "Away", "isAllDay": True, "eventType": "Internal",
              "startAt": "2026-09-27T00:00:00+10:00", "endAt": "2026-09-29T00:00:00+10:00"}
    api.add("GET", f"{CAL}/ev-1", ok(stored))
    api.add("PATCH", f"{CAL}/ev-1", ok(stored))
    server.update_event("ev-1", start="2026-10-03T00:00:00+10:00", tz=SYD)
    assert api.body()["endAt"] == "2026-10-05T00:00:00+11:00"      # 2 calendar days


# ─── C-15: a partial tag write keeps the id ────────────────────────────


def test_create_task_with_a_failing_tag_answers_the_created_task(api):
    api.add("GET", "/api/projects", PROJECTS)
    api.add("POST", "/api/tasks", ok(TASK))
    api.add("POST", f"/api/entities/task/{T1}/tags",
            Err(422, {"error": {"code": "invalid_tag", "message": "bad tag"}}))
    api.add("GET", f"/api/entities/task/{T1}/tags", ok_list([]))
    out = server.create_task("Draft", "Books", tags=["bad/tag"])
    assert out["id"] == T1 and out["meshId"] == MESH
    assert out["tagErrors"][0]["tag"] == "bad/tag"
    assert "tags not all attached" in out["note"] and "Do not create it again" in out["note"]
    assert len(api.calls("POST", "/api/tasks")) == 1


# ─── C-16: contacts by company ─────────────────────────────────────────


def test_list_contacts_by_company_uses_the_servers_company_filter(api):
    api.add("GET", "/api/companies", ok_list([{"id": CO1, "name": "Acme"}]))
    api.add("GET", "/api/contacts", ok_list([{"id": "c-1", "displayName": "Jane"}]))
    out = server.list_contacts(company="Acme")
    assert api.query(api.calls("GET", "/api/contacts")[0])["companyId"] == CO1
    assert out["count"] == 1
    desc = {t.name: t.description for t in asyncio.run(server.mcp.list_tools())}
    assert "NOT the company" in desc["list_contacts"]


# ─── C-18 / C-21: which version is running ─────────────────────────────


def test_whoami_reports_versions_config_dir_and_the_lane_used(api):
    import meshbook
    from meshbook import config as mb_config

    api.add("GET", "/api/me", ok({"user": {"id": "u-1", "username": "w"}}))
    out = server.whoami()
    assert out["version"] == server.VERSION and out["versionSource"] in ("checkout", "metadata")
    assert out["sdkVersion"] == meshbook.__version__
    assert out["configDir"] == str(mb_config.config_dir())
    assert out["credentialUsed"] == "bearer"
