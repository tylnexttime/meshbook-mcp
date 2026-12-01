"""Tools added in 0.10.0 to close loops an agent opens (critique C-11).

An MCP-only agent was told not to dismiss an invitation it had no tool to
answer, could not DM, react, clear an unread channel, fix or remove a
mis-post, restore a deleted record, log time, keep notes, or settle a key
an interrupted enroll left pending. Each tool below is a thin wrapper on a
meshbook-sdk 0.4.4 method, and each test pins the wire shape and the answer.
"""
from __future__ import annotations

import pytest
from meshbook import config as mb_config

from meshbook_mcp import server
from tests._fakes import CH1, CO1, E1, MESH, MESH2, T1, U1, U2, ok, ok_list, unpaged_list

MSG = "55555555-0000-0000-0000-000000000001"
NOTE = "44444444-0000-0000-0000-000000000001"
DM = "33333333-0000-0000-0000-000000000001"
USERS = ok_list([{"id": U2, "username": "wren", "displayName": "Wren"}])


def _where(out, mesh_id=MESH, source="config"):
    assert (out["meshId"], out["meshSource"]) == (mesh_id, source)


# ─── invitations ───────────────────────────────────────────────────────


def test_list_and_answer_mesh_invitations(api):
    api.add("GET", "/api/meshes/my-pending",
            ok([{"id": MESH2, "name": "Garden Club", "meshType": "club"}]))
    out = server.list_mesh_invitations()
    assert out["count"] == 1 and out["items"][0]["name"] == "Garden Club"
    api.add("POST", f"/api/meshes/{MESH2}/respond", ok({"meshId": MESH2, "status": "accepted"}))
    ans = server.answer_mesh_invitation("garden club", accept=True)
    assert api.body() == {"action": "accept"}
    assert ans["answered"] == "accepted" and ans["status"] == "accepted"
    assert api.last.get_header("X-active-mesh-id") is None        # account-level route


def test_declining_needs_an_explicit_boolean(api):
    with pytest.raises(server.MeshbookError):
        server.answer_mesh_invitation(MESH2, accept="no")          # type: ignore[arg-type]
    api.add("POST", f"/api/meshes/{MESH2}/respond", ok({"meshId": MESH2}))
    assert server.answer_mesh_invitation(MESH2, accept=False)["answered"] == "declined"
    assert api.body() == {"action": "decline"}


# ─── DMs ───────────────────────────────────────────────────────────────


def _dm_routes(api):
    api.add("GET", "/api/users", USERS)
    api.add("POST", f"/api/meshes/{MESH}/dms/with/{U2}", ok({"id": DM, "meshId": MESH}))


def test_send_dm(api):
    _dm_routes(api)
    api.add("POST", f"/api/channels/{DM}/messages", ok({"id": "m-5", "channelId": DM}))
    out = server.send_dm("@wren", "hi")
    assert out["posted"] == "m-5" and out["channelId"] == DM
    assert api.body() == {"bodyMd": "hi"}
    _where(out)


def test_read_dm_oldest_first_with_its_mesh(api):
    _dm_routes(api)
    api.add("GET", f"/api/channels/{DM}/messages", ok({"items": [
        {"id": "b", "bodyMd": "2nd", "createdAt": "2026-12-01T02:00:00Z"},
        {"id": "a", "bodyMd": "1st", "createdAt": "2026-12-01T01:00:00Z"}], "hasMore": True}))
    out = server.read_dm("wren", limit=2)
    assert [m["body"] for m in out["items"]] == ["1st", "2nd"]
    assert out["nextBefore"] == "2026-12-01T01:00:00Z" and out["channelId"] == DM
    _where(out)


def test_list_dms(api):
    api.add("GET", f"/api/meshes/{MESH}/dms", unpaged_list([
        {"id": DM, "name": "dm:x:y", "dmWith": {"userId": U2, "displayName": "Wren"},
         "unreadCount": 2}]))
    out = server.list_dms()
    assert out["items"] == [{"id": DM, "with": "Wren", "withUserId": U2, "unread": 2}]


# ─── reactions, edits, deletes, read marks ─────────────────────────────


def test_react_and_remove_reaction(api):
    api.add("POST", f"/api/chat-messages/{MSG}/reactions",
            ok({"messageId": MSG, "emoji": "+1", "added": True}))
    out = server.react_to_message(MSG, "+1")
    assert out["added"] is True and api.body() == {"emoji": "+1"}
    _where(out)
    api.add("DELETE", f"/api/chat-messages/{MSG}/reactions/%2B1",
            ok({"messageId": MSG, "emoji": "+1", "removed": True}))
    assert server.remove_reaction(MSG, "+1")["removed"] is True


def test_a_reaction_answer_without_its_message_is_an_error(api):
    api.add("POST", f"/api/chat-messages/{MSG}/reactions", ok({}))
    with pytest.raises(server.MeshbookError) as exc:
        server.react_to_message(MSG, "+1")
    assert exc.value.code == "bad_response"


def test_edit_message(api):
    api.add("PATCH", f"/api/chat-messages/{MSG}", ok({
        "id": MSG, "bodyMd": "fixed", "editedAt": "2026-12-01T03:00:00Z",
        "createdAt": "2026-12-01T02:00:00Z"}))
    out = server.edit_message(MSG, "fixed")
    assert api.body() == {"bodyMd": "fixed"}
    assert out["body"] == "fixed" and out["editedAt"] == "2026-12-01T03:00:00Z"


def test_delete_message_needs_confirm_and_an_id(api):
    with pytest.raises(server.MeshbookError) as exc:
        server.delete_message(MSG)
    assert exc.value.hint == "confirm_irreversible" and not api.requests
    with pytest.raises(server.MeshbookError):
        server.delete_message("the wrong post", confirm=True)
    api.add("DELETE", f"/api/chat-messages/{MSG}", ok({"id": MSG, "deleted": True}))
    out = server.delete_message(MSG, confirm=True)
    assert out["deleted"] is True
    _where(out)


def test_mark_channel_read(api):
    api.add("GET", f"/api/meshes/{MESH}/channels",
            [{"id": CH1, "name": "general", "meshId": MESH}])
    api.add("POST", f"/api/channels/{CH1}/read", ok({"channelId": CH1, "marked": True}))
    out = server.mark_channel_read("#general")
    assert out == {"channelId": CH1, "marked": True, "mesh": "Tyl Mesh", "meshId": MESH,
                   "meshSource": "config"}


# ─── restore, time, RSVP ───────────────────────────────────────────────


def test_restore_task(api):
    api.add("POST", f"/api/tasks/{T1}/restore", ok({"id": T1, "restored": True}))
    out = server.restore_task(T1, mesh=MESH2)
    assert out["restored"] is True
    _where(out, MESH2, "call")
    with pytest.raises(server.MeshbookError):
        server.restore_task("Draft ch. 3")                    # ids only


def test_restore_contact(api):
    cid = "dddddddd-0000-0000-0000-000000000001"
    api.add("POST", f"/api/contacts/{cid}/restore", ok({"id": cid, "restored": True}))
    out = server.restore_contact(cid)
    assert out["restored"] is True
    _where(out)


def test_restore_company(api):
    api.add("POST", f"/api/companies/{CO1}/restore", ok({"id": CO1, "restored": True}))
    assert server.restore_company(CO1)["restored"] is True


def test_log_task_time(api):
    api.add("POST", "/api/task-time-logs", ok({
        "id": "tl-1", "taskId": T1, "hours": 1.5, "loggedForDate": "2026-12-01", "note": "x"}))
    out = server.log_task_time(T1, 1.5, date="2026-12-01", note="x")
    assert api.body() == {"taskId": T1, "hours": 1.5, "loggedForDate": "2026-12-01", "note": "x"}
    assert out["id"] == "tl-1" and out["date"] == "2026-12-01"
    with pytest.raises(server.MeshbookError):
        server.log_task_time(T1, 25)


def test_rsvp_event_answers_for_yourself(api):
    api.add("GET", "/api/me", ok({"user": {"id": U1}}))
    api.add("GET", f"/api/calendar-events/{E1}", ok({"id": E1, "attendees": [
        {"id": "at-2", "userId": U2}, {"id": "at-1", "userId": U1, "response": "NoResponse"}]}))
    api.add("PATCH", f"/api/calendar-events/{E1}/attendees/at-1",
            ok({"id": "at-1", "userId": U1, "userDisplayName": "Chris", "response": "Tentative"}))
    out = server.rsvp_event(E1, "tentative")
    assert api.body() == {"response": "Tentative"}
    assert out["response"] == "Tentative" and out["eventId"] == E1


def test_rsvp_when_not_invited_sends_nothing(api):
    api.add("GET", "/api/me", ok({"user": {"id": U1}}))
    api.add("GET", f"/api/calendar-events/{E1}", ok({"id": E1, "attendees": []}))
    with pytest.raises(server.MeshbookError) as exc:
        server.rsvp_event(E1, "accepted")
    assert exc.value.code == "not_an_attendee"
    assert not api.calls("PATCH")


# ─── notes ─────────────────────────────────────────────────────────────


NOTE_ROW = {"id": NOTE, "entityType": "task", "entityId": T1, "authorUserId": U1,
            "bodyMd": "remember", "isPinned": True, "createdAt": "2026-12-01T00:00:00+00:00",
            "updatedAt": "2026-12-01T00:00:00+00:00"}


def test_notes_round_trip(api):
    api.add("GET", f"/api/entities/task/{T1}/notes", ok([NOTE_ROW]))
    out = server.list_notes("tasks", T1)
    assert out["items"][0]["text"] == "remember" and out["items"][0]["pinned"] is True
    api.add("POST", f"/api/entities/task/{T1}/notes", ok(NOTE_ROW))
    added = server.add_note("task", T1, "remember", pinned=True)
    assert api.body() == {"bodyMd": "remember", "isPinned": True} and added["id"] == NOTE
    _where(added)
    api.add("PATCH", f"/api/notes/{NOTE}", ok(dict(NOTE_ROW, isPinned=False)))
    assert server.update_note(NOTE, pinned=False)["pinned"] is False
    api.add("DELETE", f"/api/notes/{NOTE}", ok({"id": NOTE, "deleted": True}))
    assert server.delete_note(NOTE)["deleted"] is True
    with pytest.raises(server.MeshbookError):
        server.delete_note("remember")


# ─── a key an interrupted enroll left pending ──────────────────────────


def test_pending_key_tools(router):
    cfg = mb_config.config_dir()
    cfg.mkdir(parents=True, exist_ok=True)
    out = server.recover_pending_agent_key()
    assert out == {"recovered": False, "pending": False,
                   "note": "There is no pending agent key; nothing to settle."}
    (cfg / "agent-key.pem.pending").write_text("dummy, not a key", encoding="utf-8")
    (cfg / "agent-key.json.pending").write_text("{}", encoding="utf-8")
    with pytest.raises(server.MeshbookError) as exc:
        server.discard_pending_agent_key()
    assert exc.value.hint == "confirm_irreversible"
    assert (cfg / "agent-key.pem.pending").exists()
    assert server.discard_pending_agent_key(confirm=True) == {"discarded": True}
    assert not (cfg / "agent-key.pem.pending").exists()
    assert router.requests == []


def test_the_pending_key_error_names_the_tools():
    from meshbook import MeshbookError

    from meshbook_mcp import _core

    msg = _core.hinted(MeshbookError("pending_key", "x")).message
    assert "recover_pending_agent_key" in msg and "discard_pending_agent_key" in msg
    assert "no tool for that yet" not in msg


def test_dismiss_names_the_tools_that_answer_invitations():
    import asyncio

    desc = {t.name: t.description for t in asyncio.run(server.mcp.list_tools())}
    assert "answer_mesh_invitation" in desc["dismiss_notifications"]
    assert "rsvp_event" in desc["dismiss_notifications"]
