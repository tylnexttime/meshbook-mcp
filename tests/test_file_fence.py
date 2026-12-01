"""The file fence of attach_file / download_attachment (critique C-04).

0.9.0 refused only the CURRENT seat's config dir. On a multi-seat host
(each seat with its own MESHBOOK_CONFIG_DIR) attach_file could upload
another seat's token, ~/.ssh or ~/.claude into a mesh, and
download_attachment(..., overwrite=true) could plant a shell or Claude hook.

Two halves:

* the decision itself (``_core._verdict``) on Windows AND POSIX path forms,
  whatever OS runs the suite (pure paths, no I/O);
* the tools on this machine's real filesystem, in temp directories only:
  cross-seat configs, .ssh, .claude, symlink, ``..`` and case tricks.

No real credential file is created or read: every "secret" below is a
dummy file in a pytest temp directory.
"""
from __future__ import annotations

import os
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest

from meshbook_mcp import _core, server
from tests._fakes import ok

# ─── the decision, on both path flavours ───────────────────────────────

P = PurePosixPath
W = PureWindowsPath


def posix_policy(**env):
    home = P("/home/ann")
    return _core.build_policy(
        home=home,
        cwd=env.pop("cwd", home / "proj"),
        config_dirs=[home / ".meshbook-rook", home / ".meshbook", home / ".config" / "meshbook",
                     P("/srv/seats/ember")],
        env=env,
        temp=[P("/tmp")],
    )


def windows_policy(**env):
    home = W(r"C:\Users\Ann")
    base = {"APPDATA": r"C:\Users\Ann\AppData\Roaming",
            "LOCALAPPDATA": r"C:\Users\Ann\AppData\Local",
            "PROGRAMDATA": r"C:\ProgramData"}
    base.update(env)
    return _core.build_policy(
        home=home,
        cwd=base.pop("cwd", home / "proj"),
        config_dirs=[home / ".meshbook-rook", home / ".meshbook", home / ".config" / "meshbook"],
        env=base,
        temp=[W(r"C:\Users\Ann\AppData\Local\Temp")],
    )


def kind(path, policy):
    flavour = type(policy.roots[0]) if policy.roots else P
    verdict = _core._verdict([flavour(path)], policy)
    return verdict[0] if verdict else "ok"


@pytest.mark.parametrize("path,expected", [
    # another seat's config, the legacy dir, the XDG dir, a seat dir outside home
    ("/home/ann/.meshbook/config", "never"),
    ("/home/ann/.meshbook-rook/agent-key.pem", "never"),
    ("/home/ann/.config/meshbook/config", "never"),
    ("/srv/seats/ember/config", "never"),
    # credential stores, whatever the case
    ("/home/ann/.ssh/id_rsa", "never"),
    ("/home/ann/.ssh/config", "never"),
    ("/home/ann/.SSH/known_hosts", "never"),
    ("/home/ann/.claude/settings.local.json", "never"),
    ("/home/ann/.Claude/hooks/x.sh", "never"),
    ("/home/ann/.claude.json", "never"),
    ("/home/ann/.aws/credentials", "never"),
    ("/home/ann/.config/gh/hosts.yml", "never"),
    # a key file by name, anywhere
    ("/home/ann/proj/id_ed25519", "never"),
    ("/home/ann/proj/AGENT-KEY.PEM", "never"),
    # hidden below the root: hooks and dotfiles
    ("/home/ann/.bashrc", "hidden"),
    ("/home/ann/.profile", "hidden"),
    ("/home/ann/proj/.git/hooks/pre-commit", "hidden"),
    ("/home/ann/.config/autostart/evil.desktop", "hidden"),
    ("/home/ann/proj/.env", "hidden"),
    ("/home/ann/Library/LaunchAgents/evil.plist", "app_data"),
    # outside the roots
    ("/etc/passwd", "outside"),
    ("/home/bob/notes.txt", "outside"),
    # ordinary files
    ("/home/ann/docs/report.pdf", "ok"),
    ("/home/ann/proj/out/x.txt", "ok"),
    ("/home/ann/proj/v1.2/notes", "ok"),
])
def test_posix_forms(path, expected):
    assert kind(path, posix_policy()) == expected


@pytest.mark.parametrize("path,expected", [
    (r"C:\Users\Ann\.meshbook\config", "never"),
    ("c:/users/ann/.MESHBOOK/config", "never"),              # case + forward slashes
    (r"\\?\C:\Users\Ann\.ssh\id_rsa", "never"),              # extended-length prefix
    (r"C:\USERS\ANN\.SSH\authorized_keys", "never"),
    (r"C:\Users\Ann\.claude\settings.json", "never"),
    (r"C:\Users\Ann\.claude.json", "never"),
    (r"C:\Users\Ann\.config\meshbook\agent-key.json", "never"),
    (r"C:\Users\Ann\AppData\Roaming\Microsoft\Windows\Start Menu\Programs\Startup\evil.bat",
     "never"),
    (r"C:\ProgramData\Microsoft\Windows\Start Menu\Programs\Startup\evil.cmd", "never"),
    (r"C:\Users\Ann\AppData\Roaming\Claude\claude_desktop_config.json", "app_data"),
    (r"C:\Users\Ann\AppData\Local\Google\Chrome\User Data\Default\Cookies", "app_data"),
    (r"C:\Users\Ann\AppData\Local\Temp\download.pdf", "ok"),   # the temp dir is fine
    (r"C:\Users\Ann\proj\.git\hooks\pre-commit", "hidden"),
    (r"C:\Users\Ann\.bashrc", "hidden"),
    (r"C:\Users\Bob\Documents\x.txt", "outside"),
    (r"D:\data\x.txt", "outside"),
    (r"C:\Users\Ann\Documents\report.pdf", "ok"),
    (r"c:\users\ann\documents\report.pdf", "ok"),
])
def test_windows_forms(path, expected):
    assert kind(path, windows_policy()) == expected


def test_a_filesystem_root_or_an_ancestor_of_home_is_never_a_root():
    """A client that launches the server from / or C:\\ (or C:\\Users) must
    not turn the fence off: 0.9.0 counted the cwd as a root, whatever it was."""
    assert kind("/etc/hosts", posix_policy(cwd=P("/"))) == "outside"
    assert kind("/home/bob/x", posix_policy(cwd=P("/home"))) == "outside"
    assert kind(r"D:\x.txt", windows_policy(cwd=W("C:\\"))) == "outside"
    assert kind(r"C:\Users\Bob\x.txt", windows_policy(cwd=W(r"C:\Users"))) == "outside"
    assert kind("/home/ann/docs/x", posix_policy(cwd=P("/"))) == "ok"


def test_allow_any_path_lifts_the_roots_only():
    pol = posix_policy(**{_core.ALLOW_ANY_PATH_ENV: "1"})
    assert kind("/data/share/x.txt", pol) == "ok"
    assert kind("/home/ann/.ssh/id_rsa", pol) == "never"
    assert kind("/home/bob/.meshbook/config", pol) == "hidden"
    assert kind("/srv/seats/ember/config", pol) == "never"
    wpol = windows_policy(**{_core.ALLOW_ANY_PATH_ENV: "1"})
    assert kind(r"D:\share\x.txt", wpol) == "ok"
    assert kind(r"C:\Users\Ann\AppData\Roaming\Microsoft\Windows\Start Menu\Programs\Startup\a",
                wpol) == "never"


def test_an_explicit_file_root_is_the_only_root_and_the_deliberate_opt_out():
    pol = posix_policy(**{_core.FILE_ROOT_ENV: "/data/share:/home/ann/.local/share/drop"})
    assert kind("/home/ann/docs/x.txt", pol) == "outside"            # home no longer implied
    assert kind("/data/share/in/x.txt", pol) == "ok"
    assert kind("/data/share/.cache/x", pol) == "hidden"              # hidden BELOW the root
    assert kind("/home/ann/.local/share/drop/x.txt", pol) == "ok"     # a hidden root, named
    pol = posix_policy(**{_core.FILE_ROOT_ENV: "/home/ann/.ssh"})
    assert kind("/home/ann/.ssh/id_rsa", pol) == "never"              # never is never
    wpol = windows_policy(**{_core.FILE_ROOT_ENV: r"C:\Users\Ann\AppData\Roaming\Drop"})
    assert kind(r"C:\Users\Ann\AppData\Roaming\Drop\a.pdf", wpol) == "ok"
    assert kind(r"C:\Users\Ann\AppData\Roaming\Other\a.pdf", wpol) == "outside"


def test_both_forms_are_judged():
    """The path as written AND as its links resolve: a link named
    innocuously that points into ~/.ssh is refused, and so is a path
    written into ~/.ssh that a link carries elsewhere."""
    pol = posix_policy()
    assert _core._verdict([P("/home/ann/.ssh/id_x"), P("/home/ann/docs/link/id_x")], pol)
    assert _core._verdict([P("/home/ann/docs/x"), P("/home/ann/.ssh/x")], pol)


# ─── the tools, on this machine's filesystem (temp dirs only) ──────────


def _dummy(path: Path, text: str = "dummy, not a credential") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _refused(fn, *args, **kwargs) -> str:
    with pytest.raises(server.MeshbookError) as exc:
        fn(*args, **kwargs)
    assert exc.value.code == "path_not_allowed", exc.value
    return exc.value.message


def test_another_seats_legacy_config_cannot_be_attached(api, home_and_cwd):
    """This seat uses MESHBOOK_CONFIG_DIR (conftest: a temp dir); Ember's
    token sits in the legacy ~/.meshbook. 0.9.0 uploaded it."""
    other = _dummy(home_and_cwd / ".meshbook" / "config")
    msg = _refused(server.attach_file, "lead", "e-1", str(other))
    assert "config dir" in msg and "no opt-out" in msg
    assert not api.requests


def test_another_seats_xdg_config_cannot_be_attached(api, home_and_cwd, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home_and_cwd / "xdg"))     # not a hidden name
    other = _dummy(home_and_cwd / "xdg" / "meshbook" / "config")
    assert "config dir" in _refused(server.attach_file, "lead", "e-1", str(other))
    assert not api.requests


def test_a_seat_dir_anywhere_is_known_by_its_agent_key(api, home_and_cwd):
    """A seat whose MESHBOOK_CONFIG_DIR is an ordinary directory: the agent
    key beside its config gives it away."""
    seat = home_and_cwd / "seats" / "rook"
    _dummy(seat / "agent-key.pem")
    cfg = _dummy(seat / "config")
    nested = _dummy(seat / "backup" / "old-config.json")
    for target in (cfg, nested):
        assert "agent key" in _refused(server.attach_file, "lead", "e-1", str(target))
    assert not api.requests


@pytest.mark.parametrize("rel", [
    ".ssh/id_rsa", ".ssh/known_hosts", ".claude/settings.local.json", ".claude.json",
    ".aws/credentials",
])
def test_credential_stores_under_home_cannot_be_attached(api, home_and_cwd, monkeypatch, rel):
    target = _dummy(home_and_cwd / rel)
    monkeypatch.setenv(_core.ALLOW_ANY_PATH_ENV, "1")          # not even with the opt-out
    _refused(server.attach_file, "lead", "e-1", str(target))
    assert not api.requests


def test_tricks_dot_dot_case_and_relative(api, home_and_cwd):
    _dummy(home_and_cwd / ".ssh" / "id_rsa")
    (home_and_cwd / "docs").mkdir()
    for path in ("docs/../.ssh/id_rsa", str(home_and_cwd / "docs" / ".." / ".ssh" / "id_rsa"),
                 str(home_and_cwd / ".SSH" / "id_rsa"), "./.ssh/id_rsa"):
        _refused(server.attach_file, "lead", "e-1", path)
    assert not api.requests


def test_a_symlink_into_ssh_is_refused(api, home_and_cwd):
    _dummy(home_and_cwd / ".ssh" / "id_rsa")
    link = home_and_cwd / "docs"
    try:
        os.symlink(home_and_cwd / ".ssh", link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not permitted here")
    _refused(server.attach_file, "lead", "e-1", str(link / "id_rsa"))
    assert not api.requests


def test_download_cannot_plant_a_hook(api, home_and_cwd):
    """download_attachment(..., overwrite=true) into ~/.claude or a dotfile:
    refused before anything is fetched or written."""
    for rel in (".claude/settings.local.json", ".bashrc", "proj/.git/hooks/pre-commit"):
        target = home_and_cwd / rel
        _refused(server.download_attachment, "att-9", str(target), overwrite=True)
        assert not target.exists()
    assert not api.requests


def test_download_cannot_write_into_the_windows_startup_folder(api, home_and_cwd, monkeypatch):
    roaming = home_and_cwd / "AppData" / "Roaming"
    monkeypatch.setenv("APPDATA", str(roaming))
    startup = roaming / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    msg = _refused(server.download_attachment, "att-9", str(startup / "evil.bat"))
    assert "no opt-out" in msg
    assert not startup.exists() and not api.requests


def test_a_cwd_at_the_filesystem_root_does_not_open_every_path(api, home_and_cwd, tmp_path,
                                                                monkeypatch):
    outside = _dummy(tmp_path / "elsewhere" / "x.txt")
    monkeypatch.chdir(Path(home_and_cwd.anchor))
    msg = _refused(server.attach_file, "lead", "e-1", str(outside))
    assert _core.ALLOW_ANY_PATH_ENV in msg and _core.FILE_ROOT_ENV in msg
    assert not api.requests


def test_a_hidden_path_names_the_opt_out_and_the_opt_out_works(api, home_and_cwd, monkeypatch):
    target = _dummy(home_and_cwd / ".local" / "drop" / "report.txt")
    msg = _refused(server.attach_file, "lead", "e-1", str(target))
    assert "hidden" in msg and _core.FILE_ROOT_ENV in msg
    monkeypatch.setenv(_core.FILE_ROOT_ENV, str(home_and_cwd / ".local" / "drop"))
    api.add("POST", "/api/entities/lead/e-1/attachments/json", ok({"id": "a1"}))
    assert server.attach_file("lead", "e-1", str(target))["id"] == "a1"


def test_an_explicit_file_root_replaces_home_and_cwd(api, home_and_cwd, monkeypatch):
    share = home_and_cwd / "share"
    inside = _dummy(share / "in.txt")
    elsewhere = _dummy(home_and_cwd / "docs" / "x.txt")
    monkeypatch.setenv(_core.FILE_ROOT_ENV, str(share))
    assert _core.FILE_ROOT_ENV in _refused(server.attach_file, "lead", "e-1", str(elsewhere))
    api.add("POST", "/api/entities/lead/e-1/attachments/json", ok({"id": "a2"}))
    assert server.attach_file("lead", "e-1", str(inside))["id"] == "a2"


def test_ordinary_files_still_work(api, home_and_cwd):
    target = _dummy(home_and_cwd / "docs" / "v1.2" / "report.txt", "hello")
    api.add("POST", "/api/entities/lead/e-1/attachments/json", ok({"id": "a3"}))
    assert server.attach_file("lead", "e-1", str(target))["id"] == "a3"
