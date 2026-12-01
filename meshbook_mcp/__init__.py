"""meshbook-mcp — MCP server giving Claude (and any MCP client) native meshbook.org access."""

import os as _os

# ─── stdio only: no .env may reconfigure FastMCP (critique C-03) ────────
#
# FastMCP reads its settings (transport, host, port, ...) from FASTMCP_*
# environment variables AND from a ``.env`` file in the CURRENT directory,
# when its module is first imported. A project's ``.env`` with
# ``FASTMCP_TRANSPORT=http`` in the directory a client launched this server
# from would otherwise decide the transport: every tool, with this seat's
# credential, served over HTTP. ``main()`` pins ``transport="stdio"`` and
# refuses to start when anything asks for another one; this line makes sure
# a stray ``.env`` is not even read. It runs before ``meshbook_mcp.server``
# imports fastmcp (every entry point imports this package first). An
# ``FASTMCP_ENV_FILE`` the host set on purpose is left alone: the transport
# pin in ``main()`` still applies to whatever it contains.
NO_DOTENV = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "no-dotenv", ".env")
if "FASTMCP_ENV_FILE" not in _os.environ:
    _os.environ["FASTMCP_ENV_FILE"] = NO_DOTENV

# ─── the version that is RUNNING (critique C-18) ────────────────────────
#
# Never a literal (0.5.0 once told every client it was 0.4.0) and, since
# 0.10.0, not the installed metadata either: an editable install keeps the
# version it was installed at, so a bench that pulled a new checkout ran new
# code that called itself old. meshbook-sdk's ``running_version`` reads the
# checkout's pyproject.toml first and falls back to the metadata;
# ``VERSION_SOURCE`` says which answered (``checkout``, ``metadata``,
# ``unknown``). tests/test_smoke.py::test_version_matches_pyproject crosses
# to pyproject.toml, the only place the shipped truth lives.
try:
    from meshbook import running_version as _running_version

    __version__, VERSION_SOURCE = _running_version("meshbook-mcp", __file__)
except ImportError:  # a meshbook-sdk older than 0.4.4: main() refuses to start on it
    try:
        from importlib.metadata import version as _pkg_version

        __version__, VERSION_SOURCE = _pkg_version("meshbook-mcp"), "metadata"
    except Exception:  # an uninstalled source checkout only
        __version__, VERSION_SOURCE = "0.0.0+uninstalled", "unknown"
