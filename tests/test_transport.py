"""stdio is the only transport (critique C-03), and the command answers
``--version`` / ``--help`` without starting a server (critique C-21).

0.9.0's ``main()`` called ``mcp.run()`` with no transport, so FastMCP took
it from its settings: ``FASTMCP_TRANSPORT`` in the environment, or a
``.env`` in the directory the client launched the server from, served every
tool over HTTP with the seat's credential and nothing in front of it. These
tests set exactly those and assert stdio. The subprocess tests start the
real command; none of them talks to meshbook (no request is ever made).
"""
from __future__ import annotations

import inspect
import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path

import fastmcp
import pytest

from meshbook_mcp import server

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def no_serve(monkeypatch):
    """Capture what main() hands to FastMCP's run() instead of serving."""
    seen: list[dict] = []
    monkeypatch.setattr(server.mcp, "run", lambda **kw: seen.append(kw))
    monkeypatch.setattr(server, "_run_options", lambda: {"show_banner": False})
    monkeypatch.setattr(server, "_sdk_logging", lambda: None, raising=False)  # absent in 0.9.0
    monkeypatch.setattr(sys, "argv", ["meshbook-mcp"])
    monkeypatch.delenv("FASTMCP_TRANSPORT", raising=False)
    monkeypatch.setattr(fastmcp.settings, "transport", "stdio")
    return seen


def test_main_passes_stdio_explicitly(no_serve):
    server.main()
    assert no_serve == [{"transport": "stdio", "show_banner": False}]


@pytest.mark.parametrize("value", ["http", "sse", "streamable-http", "HTTP"])
def test_fastmcp_transport_in_the_environment_refuses_to_start(no_serve, monkeypatch, capsys,
                                                               value):
    monkeypatch.setenv("FASTMCP_TRANSPORT", value)
    with pytest.raises(SystemExit) as exc:
        server.main()
    assert exc.value.code == 2
    assert no_serve == []                       # nothing was started
    err = capsys.readouterr().err
    assert "stdio only" in err and "FASTMCP_TRANSPORT" in err


def test_fastmcp_transport_stdio_in_any_case_is_fine(no_serve, monkeypatch):
    monkeypatch.setenv("FASTMCP_TRANSPORT", " STDIO ")
    server.main()
    assert no_serve and no_serve[0]["transport"] == "stdio"


def test_a_settings_transport_from_an_env_file_refuses_to_start(no_serve, monkeypatch):
    """FASTMCP_ENV_FILE set on purpose by the host is still read; a
    transport it names is refused, not silently overridden."""
    monkeypatch.setattr(fastmcp.settings, "transport", "http")
    with pytest.raises(SystemExit) as exc:
        server.main()
    assert exc.value.code == 2 and no_serve == []


def test_importing_the_package_switches_off_a_stray_dotenv():
    import meshbook_mcp

    assert os.environ.get("FASTMCP_ENV_FILE")
    assert not Path(meshbook_mcp.NO_DOTENV).exists()


def test_fastmcp_still_has_every_setting_we_touch():
    """The fastmcp cap (pyproject) is the tested minor; this goes red first
    if a fastmcp release renames what _run_options and _stdio_only use."""
    for name in ("transport", "check_for_updates", "enable_rich_logging", "log_level",
                 "show_server_banner"):
        assert hasattr(fastmcp.settings, name), name
    params = inspect.signature(server.mcp.run).parameters
    assert "transport" in params and "show_banner" in params


# ─── the real command, as a client launches it ─────────────────────────


def _clean_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MESHBOOK_", "FASTMCP_"))}
    env.update(MESHBOOK_CONFIG_DIR=str(tmp_path / "cfg"), PYTHONIOENCODING="utf-8")
    env.update(extra)
    return env


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _start(tmp_path: Path, env: dict[str, str], *args: str) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "meshbook_mcp.server", *args],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=env, cwd=str(tmp_path),
    )


def _readline(proc: subprocess.Popen, timeout: float) -> bytes:
    """One stdout line, or b"" after *timeout* seconds (a server that went
    HTTP never answers on stdout)."""
    out: list[bytes] = []
    t = threading.Thread(target=lambda: out.append(proc.stdout.readline()), daemon=True)
    t.start()
    t.join(timeout)
    return out[0] if out else b""


def _stop(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=20)
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream:
            stream.close()


def test_a_dotenv_in_the_launch_directory_cannot_switch_to_http(tmp_path):
    port = _free_port()
    (tmp_path / ".env").write_text(
        f"FASTMCP_TRANSPORT=http\nFASTMCP_HOST=127.0.0.1\nFASTMCP_PORT={port}\n",
        encoding="utf-8",
    )
    proc = _start(tmp_path, _clean_env(tmp_path))
    try:
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                           "clientInfo": {"name": "transport-test", "version": "0"}}}
        proc.stdin.write((json.dumps(init) + "\n").encode("utf-8"))
        proc.stdin.flush()
        line = _readline(proc, timeout=30)
        assert line, "no stdio answer: the server did not speak MCP on stdio"
        assert json.loads(line)["result"]["serverInfo"]["name"] == "meshbook"
        with socket.socket() as s:                       # and nothing listens on HTTP
            s.settimeout(1)
            assert s.connect_ex(("127.0.0.1", port)) != 0
    finally:
        _stop(proc)


def test_fastmcp_transport_in_the_environment_never_listens(tmp_path):
    port = _free_port()
    env = _clean_env(tmp_path, FASTMCP_TRANSPORT="http", FASTMCP_HOST="127.0.0.1",
                     FASTMCP_PORT=str(port))
    proc = _start(tmp_path, env)
    try:
        try:
            code = proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            code = None
        assert code == 2, "the server kept running instead of refusing a non-stdio transport"
        err = proc.stderr.read().decode("utf-8", "replace")
        assert "stdio only" in err and "Nothing was started" in err
    finally:
        _stop(proc)


@pytest.mark.parametrize("flag", ["--version", "-V"])
def test_version_flag_prints_and_exits(tmp_path, flag):
    proc = _start(tmp_path, _clean_env(tmp_path), flag)
    try:
        out, err = proc.communicate(b"", timeout=30)
    finally:
        _stop(proc)
    text = out.decode("utf-8", "replace")
    assert proc.returncode == 0, err
    assert text.startswith(f"meshbook-mcp {server.VERSION} ")
    assert "meshbook-sdk 0.4." in text and "fastmcp " in text


def test_help_flag_prints_and_exits(tmp_path):
    proc = _start(tmp_path, _clean_env(tmp_path), "--help")
    try:
        out, _ = proc.communicate(b"", timeout=30)
    finally:
        _stop(proc)
    assert proc.returncode == 0 and "usage: meshbook-mcp" in out.decode("utf-8", "replace")


def test_an_old_sdk_is_refused_in_one_line(monkeypatch, capsys):
    """C-18: a bench whose meshbook-sdk predates 0.4.4 gets a message
    naming the pin (exit 3), not an ImportError traceback."""
    import meshbook

    from meshbook_mcp import _entry

    served: list[bool] = []
    monkeypatch.setattr(server, "serve", lambda: served.append(True))
    monkeypatch.delattr(meshbook, "FEATURES")
    with pytest.raises(SystemExit) as exc:
        _entry.main([])
    assert exc.value.code == 3 and served == []
    assert "meshbook-sdk[agent]>=0.4.4,<0.5" in capsys.readouterr().err


def test_sdk_check_names_missing_features_and_the_upper_bound(monkeypatch):
    import meshbook

    from meshbook_mcp import _entry

    monkeypatch.setattr(meshbook, "FEATURES", frozenset({"vocab"}))
    assert "lacks" in (_entry.sdk_problem() or "")
    monkeypatch.setattr(meshbook, "FEATURES", frozenset(_entry.REQUIRED_SDK_FEATURES))
    monkeypatch.setattr(meshbook, "__version__", "0.5.0")
    assert "newer" in (_entry.sdk_problem() or "")
    monkeypatch.setattr(meshbook, "__version__", "0.4.9")
    assert _entry.sdk_problem() is None


def test_an_unknown_argument_is_reported_and_ignored(monkeypatch, capsys):
    from meshbook_mcp import _entry

    served: list[bool] = []
    monkeypatch.setattr(server, "serve", lambda: served.append(True))
    _entry.main(["--port", "8000"])
    assert served == [True]
    assert "ignoring unknown argument" in capsys.readouterr().err
