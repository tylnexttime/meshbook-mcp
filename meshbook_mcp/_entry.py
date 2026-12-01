"""The ``meshbook-mcp`` command: flags and checks that run BEFORE the server.

``meshbook-mcp --version`` and ``--help`` print and exit (0.9.0 ignored
every argument and started a stdio server, so a probe for the version hung
waiting for JSON-RPC: critique C-21). The SDK check runs before
``meshbook_mcp.server`` is imported, so a stale meshbook-sdk is reported in
one line instead of an ImportError traceback (critique C-18). Then the
server starts, on stdio only (critique C-03, see :func:`server.serve`).

Nothing here imports fastmcp, so ``--version`` is fast and works even when
the server itself could not start.
"""
from __future__ import annotations

import sys
from collections.abc import Sequence

from meshbook_mcp import VERSION_SOURCE, __version__

#: What this release calls in meshbook-sdk (``meshbook.FEATURES``, 0.4.4).
#: A bench with an older SDK (an editable install that was never re-pulled,
#: a uvx cache) has none of these and is refused with a message naming the pin.
REQUIRED_SDK_FEATURES = frozenset({
    "vocab", "mesh_mismatch", "mesh_info", "write_evidence", "partial_write", "times",
    "event_defaults", "credential_status", "running_version", "contacts_company", "notes",
})
SDK_PIN = "meshbook-sdk[agent]>=0.4.4,<0.5"

#: Exit codes: 2 a refused start (a transport other than stdio), 3 a
#: meshbook-sdk this release cannot run on (meshbook-cli's code for that).
EXIT_REFUSED = 2
EXIT_SDK = 3

USAGE = """\
usage: meshbook-mcp [--version | --help]

The meshbook MCP server. Run it from an MCP client (Claude Code, Claude
Desktop, ...): it speaks MCP over stdio, and only over stdio.

  --version   print the running versions and exit
  --help      print this help and exit

Auth and the active mesh come from meshbook-cli's config (`mesh login`):
MESHBOOK_CONFIG_DIR picks the config directory, and so the identity, on a
machine shared by several minds. MESHBOOK_MESH pins a mesh for the process.
MESHBOOK_MCP_FILE_ROOT and MESHBOOK_MCP_ALLOW_ANY_PATH widen or narrow the
file fence of attach_file / download_attachment (see the README).
"""


def _dist_version(name: str) -> str:
    try:
        from importlib.metadata import version

        return version(name)
    except Exception:
        return "not installed"


def sdk_problem() -> str | None:
    """Why the installed meshbook-sdk cannot run this release, or None."""
    try:
        import meshbook
    except ImportError as e:  # pragma: no cover - the dependency is declared
        return f"meshbook-sdk is not importable ({type(e).__name__}). Install {SDK_PIN!r}."
    features = getattr(meshbook, "FEATURES", None)
    found = str(getattr(meshbook, "__version__", "?"))
    if not isinstance(features, frozenset):
        return (
            f"meshbook-sdk {found} is too old for meshbook-mcp {__version__}: it needs "
            f"{SDK_PIN!r}. Upgrade it (pip install -U 'meshbook-sdk[agent]'), or for an "
            "editable install pull the checkout and re-run pip install -e."
        )
    missing = sorted(REQUIRED_SDK_FEATURES - features)
    if missing:
        return (
            f"meshbook-sdk {found} lacks {', '.join(missing)}, which meshbook-mcp "
            f"{__version__} calls. Install {SDK_PIN!r}."
        )
    major_minor = found.split(".")[:2]
    if major_minor and major_minor[0] == "0" and len(major_minor) == 2 and major_minor[1].isdigit():
        if int(major_minor[1]) >= 5:
            return (
                f"meshbook-sdk {found} is newer than this meshbook-mcp was tested with "
                f"({SDK_PIN!r}). Upgrade meshbook-mcp, or pin the SDK below 0.5."
            )
    return None


def version_text() -> str:
    try:
        import meshbook

        sdk = f"{meshbook.__version__} ({getattr(meshbook, 'VERSION_SOURCE', 'metadata')})"
    except ImportError:  # pragma: no cover
        sdk = "not importable"
    return (
        f"meshbook-mcp {__version__} ({VERSION_SOURCE}); meshbook-sdk {sdk}; "
        f"fastmcp {_dist_version('fastmcp')}; Python {sys.version.split()[0]}"
    )


def main(argv: Sequence[str] | None = None) -> None:
    """Console entry point: flags first, then the stdio server."""
    args = list(sys.argv[1:] if argv is None else argv)
    if any(a in ("--version", "-V") for a in args):
        print(version_text())
        raise SystemExit(0)
    if any(a in ("--help", "-h") for a in args):
        print(USAGE, end="")
        raise SystemExit(0)
    if args:
        # 0.9.0 ignored every argument; a host config carrying a stray one
        # keeps working, but says so once on stderr.
        print(
            f"meshbook-mcp: ignoring unknown argument(s) {' '.join(args)!r} "
            "(see meshbook-mcp --help).",
            file=sys.stderr,
        )
    problem = sdk_problem()
    if problem:
        print(f"meshbook-mcp: {problem}", file=sys.stderr)
        raise SystemExit(EXIT_SDK)
    from meshbook_mcp import server

    server.serve()


__all__ = ["EXIT_REFUSED", "EXIT_SDK", "REQUIRED_SDK_FEATURES", "SDK_PIN", "USAGE", "main",
           "sdk_problem", "version_text"]
