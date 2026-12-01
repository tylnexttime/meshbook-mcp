# Releasing meshbook-mcp

PyPI is append-only: a version that is out cannot be replaced, only yanked.
This server pins `meshbook-sdk[agent]>=0.4.x,<0.5`, so the order is always
**meshbook-sdk first, then meshbook-cli and meshbook-mcp**. Never publish a
release whose SDK floor is not on PyPI yet: `uvx meshbook-mcp` would fail to
resolve on every bench. Paths below are relative to this repo; `../meshbook`
is the server checkout and `../meshbook-sdk` the SDK.

## 1. Before the version bump

1. The SDK release this one needs is on PyPI (`pip index versions
   meshbook-sdk`, or its PyPI page). Until it is, CI's repo variable
   `MESHBOOK_SDK_SPEC` may point at a git ref, but nothing is tagged here.
2. The contract snapshot is the SDK's, byte for byte: copy
   `../meshbook-sdk/tests/contract/openapi.json` and `openapi.source.json`
   (and `scripts/contract_check.py`) here, then

       python scripts/contract_check.py --spec tests/contract/openapi.json \
           --calls tests/contract/mcp-calls.json --max-age-days 45 \
           --same-as ../meshbook-sdk/tests/contract/openapi.json

   The publish job runs the same check against the SDK's `main` and refuses a
   snapshot older than 45 days.
3. After adding or changing a tool:

       python scripts/refresh_mcp_calls.py     # every SDK call the tools make
       python scripts/gen_tool_table.py --write

   Review the `mcp-calls.json` diff: a new line is a new server route this
   server depends on.
4. If fastmcp's cap (`fastmcp>=3.4,<3.5` in `pyproject.toml`) is to move, run
   the suite on the new minor first: `tests/test_transport.py` checks every
   FastMCP setting `server.py` writes and that `run()` still takes `transport`.
5. Run everything CI runs: `ruff check .`, both contract checks, `pytest -ra`.

## 2. The release commit

1. `pyproject.toml` `version` is the only place the version is written;
   `meshbook_mcp.__version__` reads it (a checkout's pyproject first, else the
   installed metadata; `meshbook-mcp --version` prints which).
2. `CHANGELOG.md`: a dated entry with the SDK it needs, a **Rollback** line,
   the Windows upgrade note, behaviour changes under their own heading.
3. `README.md` if a tool, a variable or a rule changed.

## 3. CI pins (critique C-30)

The workflow runs with `permissions: contents: read`; only the publish job
adds `id-token: write`. The distribution is built ONCE, smoke-tested as an
installed wheel, and the publish job uploads exactly that artefact. Actions
are pinned by commit SHA, with the release tag in a comment (since
01/12/2026); Dependabot proposes the updates as pull requests. When changing a
pin by hand, look the SHA up in the action's own repository (the commit the
release tag points to). Never write a SHA that was not looked up. A major bump
of upload-artifact or download-artifact must move both together, and is only
proven by a tag run, because pull-request CI never reaches the publish job.

## 4. Tag and publish

    git tag v<version> && git push origin v<version>

CI runs the test matrix, the lowest-pin job (meshbook-sdk 0.4.4, fastmcp
3.4.0, Python 3.10), the SDK-main job (informative), the build with the wheel
smoke test (`meshbook-mcp --version` from a clean venv must name the tag's
version from its metadata, and `FASTMCP_TRANSPORT=http` must refuse to
start), checks the tag against `pyproject.toml` and the snapshot against the
SDK's, then publishes through PyPI trusted publishing.

## 5. Verify what PyPI serves

In a fresh venv:

    pip install "meshbook-mcp==<version>"
    meshbook-mcp --version

It must print `meshbook-mcp <version> (metadata); meshbook-sdk <x> ...`.
`pip download "meshbook-mcp==<version>" --no-deps` and compare its sha256
with the CI `dist` artefact.

## 6. Roll out to the benches

Per bench, per MCP client configuration:

* uvx: `uvx --refresh meshbook-mcp --version`, then restart the MCP client.
* pip: close every MCP client first on Windows (a running `meshbook-mcp.exe`
  is locked: see the README), then `pip install -U "meshbook-mcp==<version>"`.
* editable checkout: `git pull`; the version now comes from the checkout's
  `pyproject.toml`, so `whoami` reports the right one.

Then, in the client: `whoami` must show the new `version`, the expected
`configDir` (the identity) and `credentialUsed`; `agent_credential_status`
must show `agentLane: ok` on an agent-lane bench before any bearer is
revoked.

## 7. Rollback

    pip install "meshbook-mcp==<previous version>"     # or: uvx meshbook-mcp@<previous version>

A rollback never needs the SDK rolled back (the SDK keeps every older
signature within 0.4.x). Yank a broken release on PyPI rather than deleting
it, and say so in the CHANGELOG.
