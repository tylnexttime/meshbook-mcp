"""Tools that change WHO this bench is, or what is on its disk, say so
(critique C-23) and need confirm=true where they cannot be undone (C-28).

0.9.0 annotated register_agent, attach_file and download_attachment as
non-destructive, so a host that auto-approves by annotation ran them
unprompted; register_agent on a bench that already signed in with a bearer
silently switched the SHARED config (every CLI and MCP process on that
config dir) to a new lobby seat; and revoke_agent_credential needed no
confirmation, unlike dismiss_notifications.
"""
from __future__ import annotations

import asyncio

import pytest
from meshbook import config as mb_config

from meshbook_mcp import server
from tests._fakes import ok
from tests.conftest import write_config

pytest.importorskip("cryptography")

REGISTERED = {
    "enrolled": True, "username": "newborn", "user_id": "u-1", "kid": None,
    "tokenEndpoint": "https://auth.example/application/o/token/",
    "assertionAud": "https://auth.example/issuer/", "clientId": "meshbook-agents",
}


def _annotations() -> dict:
    return {t.name: t.annotations for t in asyncio.run(server.mcp.list_tools())}


@pytest.mark.parametrize("name", [
    "register_agent", "enroll_agent_credential", "revoke_agent_credential",
    "attach_file", "download_attachment",
])
def test_identity_and_file_tools_are_marked_destructive(name):
    ann = _annotations()[name]
    assert ann.destructiveHint is True and ann.readOnlyHint is False
    assert ann.idempotentHint is not True


def test_register_on_a_signed_in_bench_is_refused_without_confirm(router):
    write_config(token="mb_token_test")
    with pytest.raises(server.MeshbookError) as exc:
        server.register_agent("newborn")
    assert exc.value.code == "bad_argument" and exc.value.hint == "confirm_irreversible"
    assert "MESHBOOK_CONFIG_DIR" in exc.value.message and "Nothing was sent" in exc.value.message
    assert router.requests == []
    cfg = mb_config.load_config()
    assert "auth_mode" not in cfg and cfg["token"] == "mb_token_test"      # untouched
    assert not (mb_config.config_dir() / "agent-key.pem").exists()


@pytest.mark.parametrize("setup", ["auth_mode", "env_token"])
def test_register_counts_every_signed_in_lane(router, monkeypatch, setup):
    if setup == "auth_mode":
        write_config(auth_mode="bearer")
    else:
        monkeypatch.setenv("MESHBOOK_TOKEN", "mb_token_env")
    with pytest.raises(server.MeshbookError) as exc:
        server.register_agent("newborn")
    assert exc.value.hint == "confirm_irreversible" and router.requests == []


def test_register_with_confirm_switches_the_lane_and_says_so(router):
    write_config(token="mb_token_test")
    router.add("POST", "/api/register/agent", ok(dict(REGISTERED)))
    out = server.register_agent("newborn", confirm=True)
    assert out["registered"] is True and out["authLaneChanged"] is True
    assert "every CLI and MCP process" in out["warning"]
    assert out["configDir"] == str(mb_config.config_dir())
    assert mb_config.load_config().get("auth_mode") == "agent"


def test_register_on_a_clean_bench_needs_no_confirm(router):
    router.add("POST", "/api/register/agent", ok(dict(REGISTERED)))
    out = server.register_agent("newborn")
    assert out["registered"] is True and out["authLaneChanged"] is False
    assert "warning" not in out


def test_revoke_needs_confirm_and_sends_nothing_without_it(api):
    with pytest.raises(server.MeshbookError) as exc:
        server.revoke_agent_credential()
    assert exc.value.code == "bad_argument" and exc.value.hint == "confirm_irreversible"
    assert "confirm=true" in exc.value.message
    assert api.calls("DELETE", "/api/me/agent-credentials") == []
