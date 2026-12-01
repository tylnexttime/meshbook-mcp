"""The contract check (PLAN 2026-10-19, F3), MCP half.

* No direct HTTP outside the SDK: nothing under meshbook_mcp/ imports an
  HTTP or socket library, opens a URL, or calls the SDK's raw escape hatch.
* The SDK calls this server makes (tests/contract/mcp-calls.json, kept
  honest by the conftest guard) all exist in the pinned OpenAPI snapshot,
  checked with the SDK's own checker (vendored as scripts/contract_check.py).
"""
from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
PKG = ROOT / "meshbook_mcp"
SPEC = ROOT / "tests" / "contract" / "openapi.json"
CALLS = ROOT / "tests" / "contract" / "mcp-calls.json"

FORBIDDEN_MODULES = {"urllib", "http", "requests", "httpx", "aiohttp", "socket", "ssl",
                     "urllib3", "pycurl"}
# download_raw joined the list in 0.8.1: downloads go through files.download_bytes(),
# which sanitises the server filename (one sanitiser, the SDK's).
FORBIDDEN_CALLS = {"urlopen", "request", "_send", "_call", "_list", "_download",
                   "_download_bytes", "download_raw"}


def _checker():
    spec = importlib.util.spec_from_file_location("contract_check", ROOT / "scripts" /
                                                  "contract_check.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader
    spec.loader.exec_module(mod)
    return mod


def test_no_http_library_is_imported_by_the_package():
    offenders = []
    for py in PKG.rglob("*.py"):
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for n in names:
                if n.split(".")[0] in FORBIDDEN_MODULES:
                    offenders.append(f"{py.name}:{node.lineno} imports {n}")
    assert offenders == []


def test_no_raw_or_private_transport_call():
    """Every request goes through a public SDK namespace method, downloads
    included (0.8.0 used download_raw on a path rendered from the private
    registry)."""
    offenders = []
    for py in PKG.rglob("*.py"):
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in FORBIDDEN_CALLS:
                    offenders.append(f"{py.name}:{node.lineno} .{node.func.attr}(")
    assert offenders == []


def test_no_private_sdk_module_is_imported():
    """0.8.0 imported meshbook._endpoints; 0.8.1 uses only the SDK's public
    surface (meshbook, meshbook.config, meshbook.endpoints, meshbook.resources)."""
    offenders = []
    for py in PKG.rglob("*.py"):
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            mods = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods = [node.module] + [f"{node.module}.{a.name}" for a in node.names]
            for m in mods:
                parts = m.split(".")
                if parts[0] == "meshbook" and any(x.startswith("_") for x in parts[1:]):
                    offenders.append(f"{py.name}:{node.lineno} imports {m}")
    assert offenders == []


def test_scan_finds_no_hand_built_api_call():
    mod = _checker()
    assert mod.from_scan(str(PKG), "/api") == []


def test_every_mcp_call_exists_in_the_pinned_spec(capsys):
    mod = _checker()
    rc = mod.main(["--spec", str(SPEC), "--calls", str(CALLS)])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "missing: 0" in out


def test_mcp_calls_are_sdk_registry_entries():
    from meshbook.endpoints import ENDPOINTS

    registry = {(e.method, e.path) for e in ENDPOINTS.values()}
    listed = {(e["method"], e["path"]) for e in json.loads(CALLS.read_text(encoding="utf-8"))}
    assert listed and listed <= registry, listed - registry


def test_pinned_spec_is_byte_exact():
    source = json.loads((SPEC.parent / "openapi.source.json").read_text(encoding="utf-8"))
    assert hashlib.sha256(SPEC.read_bytes()).hexdigest() == source["sha256"]


def test_checker_fails_on_a_missing_route(tmp_path, capsys):
    """The check can fail (a contract check that cannot go red proves nothing)."""
    bogus = tmp_path / "calls.json"
    bogus.write_text(json.dumps([{"method": "GET", "path": "/api/no-such-route"}]),
                     encoding="utf-8")
    assert _checker().main(["--spec", str(SPEC), "--calls", str(bogus)]) == 1
    capsys.readouterr()


def test_ci_runs_the_contract_check_and_guards_the_tag():
    import pytest

    workflow = ROOT / ".github" / "workflows" / "ci.yml"
    if not workflow.exists():
        pytest.skip("no .github/ in an sdist")
    ci = workflow.read_text(encoding="utf-8")
    assert "--calls tests/contract/mcp-calls.json" in ci
    assert "--scan meshbook_mcp" in ci
    assert 'test "$TAG" = "$VER"' in ci
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert '"ruff>=0.17,<0.18"' in pyproject
    floor = '"meshbook-sdk[agent]>=0.4.4,<0.5"'
    # fastmcp capped at the tested minor (critique C-31), not the whole major.
    assert floor in pyproject and '"fastmcp>=3.4,<3.5"' in pyproject
    # 0.4.4: mesh_info, mesh_mismatch, vocab, times, partial_write,
    # credential_status, running_version, notes (the 0.10.0 tools' surface).
    # CI's default spec, its lowest-pin job and the README say the same floor.
    assert "'meshbook-sdk[agent]>=0.4.4,<0.5'" in ci
    assert '"meshbook-sdk[agent]==0.4.4"' in ci and '"fastmcp==3.4.0"' in ci
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "meshbook-sdk[agent]>=0.4.4,<0.5" in readme


def test_ci_is_least_privilege_and_ships_what_it_tested():
    """Critique C-30/C-31: workflow-level read-only permissions, one build
    whose artefact is published, a wheel smoke test, a lowest-pin job, a job
    against the SDK's main, and a snapshot gate that is the SDK's own."""
    import pytest

    workflow = ROOT / ".github" / "workflows" / "ci.yml"
    if not workflow.exists():
        pytest.skip("no .github/ in an sdist")
    ci = workflow.read_text(encoding="utf-8")
    head = ci.split("jobs:", 1)[0]
    assert "permissions:\n  contents: read" in head
    assert "lowest:" in ci and "sdk-main:" in ci and "build:" in ci
    assert "upload-artifact" in ci and "download-artifact" in ci
    publish = ci.split("  publish:", 1)[1]
    assert "python -m build" not in publish          # publishes the tested bytes
    assert "--same-as sdk-checkout/tests/contract/openapi.json" in publish
    assert "--max-age-days 45" in publish
    assert "meshbook-mcp --version" in ci and "FASTMCP_TRANSPORT=http" in ci


def test_the_snapshot_source_is_repo_relative():
    """The provenance file ships in the sdist: no developer path (C-31)."""
    import re

    source = json.loads((SPEC.parent / "openapi.source.json").read_text(encoding="utf-8"))
    assert not re.search(r"[A-Za-z]:[\\/]|/home/|/Users/", json.dumps(source)), source["source"]
