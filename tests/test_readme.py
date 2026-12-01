"""The README's tool table must match FastMCP's live tool listing.

0.7's README listed about 18 of its 29 tools and still called the
dependency "the official mcp SDK". The table is generated now
(scripts/gen_tool_table.py --write); this fails when it goes stale.
"""
from __future__ import annotations

import asyncio
import importlib.util
import pathlib

from meshbook_mcp import server

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _gen():
    spec = importlib.util.spec_from_file_location("gen_tool_table", ROOT / "scripts" /
                                                  "gen_tool_table.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader
    spec.loader.exec_module(mod)
    return mod


def test_readme_tool_table_matches_the_live_listing():
    gen = _gen()
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert gen.splice(readme, gen.render()) == readme, (
        "README tool table is stale: run python scripts/gen_tool_table.py --write"
    )


def test_readme_names_every_tool():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    names = [t.name for t in asyncio.run(server.mcp.list_tools())]
    missing = [n for n in names if f"| `{n}` |" not in readme]
    assert missing == []


def test_readme_is_honest_about_dependencies_and_transport():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "official [`mcp`]" not in readme and "official `mcp`" not in readme
    assert "fastmcp" in readme and "meshbook-sdk" in readme
    assert "stdio only" in readme


# ─── docs that cannot go stale (critique C-19, C-37) ───────────────────

import re  # noqa: E402

STALE = [
    r"until\b.{0,60}\bdeployed",
    r"not (yet )?on prod",
    r"until meshbook-sdk [\d.]+ is on PyPI",
    r"no tool for that yet",
]


def _sources() -> dict[str, str]:
    out = {"README.md": (ROOT / "README.md").read_text(encoding="utf-8")}
    for py in (ROOT / "meshbook_mcp").glob("*.py"):
        out[py.name] = py.read_text(encoding="utf-8")
    return out


def test_no_line_promises_a_deploy_or_a_release_that_may_have_happened():
    hits = [f"{name}: {m.group(0)!r}" for name, text in _sources().items()
            for rx in STALE for m in re.finditer(rx, text, re.I)]
    assert hits == []


def test_the_readme_sdk_range_is_the_pyproject_one():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    pin = re.search(r'"(meshbook-sdk\[agent\][^"]+)"', pyproject).group(1)
    assert pin in (ROOT / "README.md").read_text(encoding="utf-8")


def test_the_identity_warning_comes_before_the_client_configuration():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    warning = readme.index("one config directory is one identity")
    assert warning < readme.index("## Client configuration")
    assert "MESHBOOK_CONFIG_DIR" in readme[warning:readme.index("## Client configuration")]


def test_the_readme_documents_every_switch_the_server_reads():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    code = "\n".join(text for name, text in _sources().items() if name != "README.md")
    env = set(re.findall(r'"((?:MESHBOOK|FASTMCP)_[A-Z_]+)"', code))
    env -= {"FASTMCP_ENV_FILE"}       # set by the package itself, see __init__.py
    missing = sorted(v for v in env if f"`{v}`" not in readme)
    assert missing == []
