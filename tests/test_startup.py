"""Tests for the release-mode startup-chain check."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app

from image_builder import (
    make_elf,
    make_image,
    make_layer,
    script,
)


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def unpack(client, image, release=False):
    url = "/unpack"
    if release:
        url += "?release=true"
    return client.post(
        url, files={"file": ("image.tar", image, "application/x-tar")}
    )


def config_with(entrypoint=None, cmd=None, env=None, workdir=None):
    inner = {}
    if entrypoint is not None:
        inner["Entrypoint"] = entrypoint
    if cmd is not None:
        inner["Cmd"] = cmd
    if env is not None:
        inner["Env"] = env
    if workdir is not None:
        inner["WorkingDir"] = workdir
    return {"config": inner}


def detail(resp):
    assert resp.status_code == 400, resp.text
    body = resp.json()["detail"]
    assert isinstance(body, dict)
    return body


BASE = [
    ("usr", "dir", None),
    ("usr/bin", "dir", None),
]

ELF = make_elf()
ELF_WITH_LOADER = make_elf("/lib64/ld-linux-x86-64.so.2")


# ---------------------------------------------------------------------------
# ordinary unpack mode is unchanged
# ---------------------------------------------------------------------------


def test_plain_mode_does_not_check(client):
    image = make_image(
        [make_layer([
            ("bin/app", "file", script("/usr/bin/python3"), 0o755),
        ])],
        config=config_with(entrypoint=["/bin/app"]),
    )
    r = unpack(client, image, release=False)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/x-tar"


# ---------------------------------------------------------------------------
# selection rules
# ---------------------------------------------------------------------------


def test_absolute_entrypoint_elf(client):
    image = make_image(
        [make_layer([
            ("app", "dir", None),
            ("app/start", "file", ELF, 0o755),
        ])],
        config=config_with(entrypoint=["/app/start", "--serve"]),
    )
    r = unpack(client, image, release=True)
    assert r.status_code == 200, r.text


def test_cmd_used_when_entrypoint_empty(client):
    image = make_image(
        [make_layer([("app/start", "file", ELF, 0o755)])],
        config=config_with(entrypoint=[], cmd=["/app/start"]),
    )
    r = unpack(client, image, release=True)
    assert r.status_code == 200, r.text


def test_cmd_used_when_entrypoint_missing_entirely(client):
    image = make_image(
        [make_layer([("app/start", "file", ELF, 0o755)])],
        config=config_with(cmd=["/app/start"]),
    )
    assert unpack(client, image, release=True).status_code == 200


def test_no_entry_fails(client):
    image = make_image([make_layer([("app", "dir", None)])], config=config_with())
    d = detail(unpack(client, image, release=True))
    assert d["entry"] is None
    assert "Entrypoint" in d["reason"]


def test_relative_entrypoint_uses_workingdir(client):
    image = make_image(
        [make_layer([("opt", "dir", None), ("opt/bin", "dir", None),
                     ("opt/bin/app", "file", ELF, 0o755)])],
        config=config_with(entrypoint=["bin/app"], workdir="/opt"),
    )
    assert unpack(client, image, release=True).status_code == 200


def test_relative_entrypoint_uses_root_workingdir_by_default(client):
    image = make_image(
        [make_layer([("bin/app", "file", ELF, 0o755)])],
        config=config_with(entrypoint=["bin/app"]),
    )
    assert unpack(client, image, release=True).status_code == 200


def test_path_lookup_uses_config_env(client):
    image = make_image(
        [make_layer([("srv/bin/app", "file", ELF, 0o755)])],
        config=config_with(entrypoint=["app"], env=["PATH=/srv/bin:/bin"]),
    )
    assert unpack(client, image, release=True).status_code == 200


def test_path_lookup_defaults_to_usr_bin_bin(client):
    image = make_image(
        [make_layer([("usr/bin/app", "file", ELF, 0o755)])],
        config=config_with(entrypoint=["app"]),
    )
    assert unpack(client, image, release=True).status_code == 200


def test_path_lookup_skips_non_executable(client):
    image = make_image(
        [make_layer([
            ("opt/first/app", "file", ELF, 0o644),
            ("opt/second/app", "file", ELF, 0o755),
        ])],
        config=config_with(
            entrypoint=["app"], env=["PATH=/opt/first:/opt/second"]
        ),
    )
    assert unpack(client, image, release=True).status_code == 200


def test_path_lookup_ignores_directories_and_symlinks_to_nowhere(client):
    image = make_image(
        [make_layer([
            ("opt/a/app", "dir", None),
            ("opt/b/app", "symlink", "/missing"),
            ("opt/c/app", "file", ELF, 0o755),
        ])],
        config=config_with(
            entrypoint=["app"], env=["PATH=/opt/a:/opt/b:/opt/c"]
        ),
    )
    assert unpack(client, image, release=True).status_code == 200


def test_command_not_found(client):
    image = make_image(
        [make_layer([("usr/bin", "dir", None)])],
        config=config_with(entrypoint=["nope"], env=["PATH=/usr/bin"]),
    )
    d = detail(unpack(client, image, release=True))
    assert d["entry"] == "nope"
    assert "not found" in d["reason"]


# ---------------------------------------------------------------------------
# executable checks
# ---------------------------------------------------------------------------


def test_non_executable_entry_fails(client):
    image = make_image(
        [make_layer([("app/start", "file", ELF, 0o644)])],
        config=config_with(entrypoint=["/app/start"]),
    )
    d = detail(unpack(client, image, release=True))
    assert d["path"] == "/app/start"
    assert "not executable" in d["reason"]


def test_directory_entry_fails(client):
    image = make_image(
        [make_layer([("app/start", "dir", None)])],
        config=config_with(entrypoint=["/app/start"]),
    )
    d = detail(unpack(client, image, release=True))
    assert "not a regular file" in d["reason"]


def test_symlinked_entry_checks_target(client):
    image = make_image(
        [make_layer([
            ("bin/app", "symlink", "/opt/app/real"),
            ("opt/app", "dir", None),
            ("opt/app/real", "file", ELF, 0o755),
        ])],
        config=config_with(entrypoint=["/bin/app"]),
    )
    assert unpack(client, image, release=True).status_code == 200


def test_symlink_to_missing_entry_fails(client):
    image = make_image(
        [make_layer([("bin/app", "symlink", "/opt/app/missing")])],
        config=config_with(entrypoint=["/bin/app"]),
    )
    d = detail(unpack(client, image, release=True))
    assert d["path"] == "/bin/app"
    assert "not found" in d["reason"]


def test_non_elf_non_script_fails(client):
    image = make_image(
        [make_layer([("app/start", "file", b"just text\n", 0o755)])],
        config=config_with(entrypoint=["/app/start"]),
    )
    d = detail(unpack(client, image, release=True))
    assert "not an amd64 ELF" in d["reason"]


def test_wrong_architecture_elf_fails(client):
    image = make_image(
        [make_layer([("app/start", "file", make_elf(machine=183), 0o755)])],
        config=config_with(entrypoint=["/app/start"]),
    )
    d = detail(unpack(client, image, release=True))
    assert "not an amd64 ELF" in d["reason"]


# ---------------------------------------------------------------------------
# shebang interpreters
# ---------------------------------------------------------------------------


def test_absolute_shebang_interpreter_is_checked(client):
    image = make_image(
        [make_layer([
            ("app/start", "file", script("/usr/bin/python3"), 0o755),
            ("usr/bin/python3", "file", ELF, 0o755),
        ])],
        config=config_with(entrypoint=["/app/start"]),
    )
    assert unpack(client, image, release=True).status_code == 200


def test_missing_interpreter_is_reported(client):
    image = make_image(
        [make_layer([("app/start", "file", script("/usr/bin/python3"), 0o755)])],
        config=config_with(entrypoint=["/app/start"]),
    )
    d = detail(unpack(client, image, release=True))
    assert d["path"] == "/usr/bin/python3"
    assert "interpreter not found" in d["reason"]
    # a plain absence is not attributed to any layer
    assert "layer" not in d


def test_relative_shebang_interpreter_fails(client):
    image = make_image(
        [make_layer([("app/start", "file", script("python3"), 0o755)])],
        config=config_with(entrypoint=["/app/start"]),
    )
    d = detail(unpack(client, image, release=True))
    assert d["path"] == "/app/start"
    assert "absolute" in d["reason"]


def test_non_executable_interpreter_fails(client):
    image = make_image(
        [make_layer([
            ("app/start", "file", script("/usr/bin/python3"), 0o755),
            ("usr/bin/python3", "file", ELF, 0o644),
        ])],
        config=config_with(entrypoint=["/app/start"]),
    )
    d = detail(unpack(client, image, release=True))
    assert d["path"] == "/usr/bin/python3"
    assert "not executable" in d["reason"]


def test_interpreter_must_be_elf_or_script(client):
    image = make_image(
        [make_layer([
            ("app/start", "file", script("/usr/bin/python3"), 0o755),
            ("usr/bin/python3", "file", b"plain\n", 0o755),
        ])],
        config=config_with(entrypoint=["/app/start"]),
    )
    d = detail(unpack(client, image, release=True))
    assert d["path"] == "/usr/bin/python3"
    assert "not an amd64 ELF" in d["reason"]


def test_shebang_interpreter_through_symlink(client):
    image = make_image(
        [make_layer([
            ("app/start", "file", script("/usr/bin/python3"), 0o755),
            ("usr/bin/python3", "symlink", "/usr/local/bin/python3.12"),
            ("usr/local/bin", "dir", None),
            ("usr/local/bin/python3.12", "file", ELF, 0o755),
        ])],
        config=config_with(entrypoint=["/app/start"]),
    )
    assert unpack(client, image, release=True).status_code == 200


def test_missing_interpreter_does_not_fall_back_to_later_path_entry(client):
    # PATH candidate /a/bin/app is selected first; its interpreter is gone.
    # A later candidate that would work must NOT be used instead.
    image = make_image(
        [make_layer([
            ("a/bin/app", "file", script("/usr/bin/python3"), 0o755),
            ("b/bin/app", "file", ELF, 0o755),
        ])],
        config=config_with(
            entrypoint=["app"], env=["PATH=/a/bin:/b/bin"]
        ),
    )
    d = detail(unpack(client, image, release=True))
    assert d["path"] == "/usr/bin/python3"
    assert "interpreter not found" in d["reason"]


# ---------------------------------------------------------------------------
# ELF PT_INTERP loader
# ---------------------------------------------------------------------------


def test_elf_loader_present(client):
    image = make_image(
        [make_layer([
            ("app/start", "file", ELF_WITH_LOADER, 0o755),
            ("lib64", "dir", None),
            ("lib64/ld-linux-x86-64.so.2", "file", ELF, 0o755),
        ])],
        config=config_with(entrypoint=["/app/start"]),
    )
    assert unpack(client, image, release=True).status_code == 200


def test_relative_elf_loader_resolved_against_working_dir(client):
    image = make_image(
        [make_layer([
            ("srv/app/start", "file", make_elf("ld.so"), 0o755),
            ("srv/ld.so", "file", ELF, 0o755),
        ])],
        config=config_with(entrypoint=["app/start"], workdir="/srv"),
    )
    assert unpack(client, image, release=True).status_code == 200


def test_elf_loader_missing_fails(client):
    image = make_image(
        [make_layer([("app/start", "file", ELF_WITH_LOADER, 0o755)])],
        config=config_with(entrypoint=["/app/start"]),
    )
    d = detail(unpack(client, image, release=True))
    assert d["path"] == "/lib64/ld-linux-x86-64.so.2"
    assert "loader" in d["reason"]


def test_elf_loader_not_executable_fails(client):
    image = make_image(
        [make_layer([
            ("app/start", "file", ELF_WITH_LOADER, 0o755),
            ("lib64", "dir", None),
            ("lib64/ld-linux-x86-64.so.2", "file", ELF, 0o644),
        ])],
        config=config_with(entrypoint=["/app/start"]),
    )
    d = detail(unpack(client, image, release=True))
    assert d["path"] == "/lib64/ld-linux-x86-64.so.2"
    assert "not executable" in d["reason"]


# ---------------------------------------------------------------------------
# layer attribution via actual whiteout / opaque deletions
# ---------------------------------------------------------------------------


def test_interpreter_deleted_by_whiteout_reports_layer(client):
    image = make_image(
        [
            make_layer([
                ("app/start", "file", script("/usr/bin/python3"), 0o755),
                ("usr/bin/python3", "file", ELF, 0o755),
            ]),
            make_layer([("usr/bin/.wh.python3", "whiteout", None)]),
        ],
        config=config_with(entrypoint=["/app/start"]),
    )
    d = detail(unpack(client, image, release=True))
    assert d["entry"] == "/app/start"
    assert d["path"] == "/usr/bin/python3"
    assert d["layer"] == 2
    assert d["marker"] == "usr/bin/.wh.python3"
    assert "interpreter not found" in d["reason"]


def test_loader_deleted_by_whiteout_reports_layer(client):
    image = make_image(
        [
            make_layer([
                ("app/start", "file", ELF_WITH_LOADER, 0o755),
                ("lib64", "dir", None),
                ("lib64/ld-linux-x86-64.so.2", "file", ELF, 0o755),
            ]),
            make_layer([("lib64/.wh.ld-linux-x86-64.so.2", "whiteout", None)]),
        ],
        config=config_with(entrypoint=["/app/start"]),
    )
    d = detail(unpack(client, image, release=True))
    assert d["path"] == "/lib64/ld-linux-x86-64.so.2"
    assert d["layer"] == 2
    assert d["marker"] == "lib64/.wh.ld-linux-x86-64.so.2"
    assert "loader" in d["reason"]


def test_opaque_dir_deletion_reports_layer_and_marker(client):
    image = make_image(
        [
            make_layer([
                ("app/start", "file", script("/usr/bin/python3"), 0o755),
                ("usr/bin/python3", "file", ELF, 0o755),
            ]),
            make_layer([("usr/bin/.wh..wh..opq", "opaque", None)]),
        ],
        config=config_with(entrypoint=["/app/start"]),
    )
    d = detail(unpack(client, image, release=True))
    assert d["path"] == "/usr/bin/python3"
    assert d["layer"] == 2
    assert d["marker"] == "usr/bin/.wh..wh..opq"


def test_whiteout_of_parent_dir_reports_layer(client):
    image = make_image(
        [
            make_layer([
                ("app/start", "file", script("/usr/bin/python3"), 0o755),
                ("usr/bin/python3", "file", ELF, 0o755),
            ]),
            make_layer([("usr/.wh.bin", "whiteout", None)]),
        ],
        config=config_with(entrypoint=["/app/start"]),
    )
    d = detail(unpack(client, image, release=True))
    assert d["path"] == "/usr/bin/python3"
    assert d["layer"] == 2
    assert d["marker"] == "usr/.wh.bin"


def test_marker_that_deletes_nothing_does_not_attribution(client):
    # The interpreter never existed, so the whiteout in layer 2 deleted
    # nothing and must not be blamed.
    image = make_image(
        [
            make_layer([("app/start", "file", script("/usr/bin/python3"), 0o755)]),
            make_layer([("usr/bin/.wh.python3", "whiteout", None)]),
        ],
        config=config_with(entrypoint=["/app/start"]),
    )
    d = detail(unpack(client, image, release=True))
    assert d["path"] == "/usr/bin/python3"
    assert "layer" not in d
    assert "marker" not in d


def test_marker_does_not_blame_when_path_was_already_gone(client):
    # layer 2 deletes the interpreter; layer 3 repeats the whiteout.  The
    # actual deletion happened in layer 2 and must stay attributed there.
    image = make_image(
        [
            make_layer([
                ("app", "dir", None),
                ("app/start", "file", script("/usr/bin/python3"), 0o755),
                ("usr", "dir", None),
                ("usr/bin", "dir", None),
                ("usr/bin/python3", "file", ELF, 0o755),
            ]),
            make_layer([("usr/bin/.wh.python3", "whiteout", None)]),
            make_layer([("usr/bin/.wh.python3", "whiteout", None)]),
        ],
        config=config_with(entrypoint=["/app/start"]),
    )
    d = detail(unpack(client, image, release=True))
    # The last record for this path is still layer 2 because layer 3's
    # marker deleted nothing (the entry was already absent).
    assert d["layer"] == 2
    assert d["marker"] == "usr/bin/.wh.python3"


def test_same_layer_restore_keeps_image_working(client):
    image = make_image(
        [
            make_layer([
                ("app/start", "file", script("/usr/bin/python3"), 0o755),
                ("usr/bin/python3", "file", ELF, 0o755),
            ]),
            make_layer([
                ("usr/bin/.wh.python3", "whiteout", None),
                ("usr/bin/python3", "file", ELF, 0o755),
            ]),
        ],
        config=config_with(entrypoint=["/app/start"]),
    )
    assert unpack(client, image, release=True).status_code == 200


def test_later_layer_restoring_missing_interpreter_fixes_it(client):
    image = make_image(
        [
            make_layer([
                ("app/start", "file", script("/usr/bin/python3"), 0o755),
                ("usr/bin/python3", "file", ELF, 0o755),
            ]),
            make_layer([("usr/bin/.wh.python3", "whiteout", None)]),
            make_layer([("usr/bin/python3", "file", ELF, 0o755)]),
        ],
        config=config_with(entrypoint=["/app/start"]),
    )
    assert unpack(client, image, release=True).status_code == 200


def test_restored_entry_drops_stale_attribution(client):
    # layer 2 deletes the interpreter; layer 3 restores it but makes it
    # non-executable -- the failure must not mention the stale whiteout.
    image = make_image(
        [
            make_layer([
                ("app/start", "file", script("/usr/bin/python3"), 0o755),
                ("usr/bin/python3", "file", ELF, 0o755),
            ]),
            make_layer([("usr/bin/.wh.python3", "whiteout", None)]),
            make_layer([("usr/bin/python3", "file", ELF, 0o644)]),
        ],
        config=config_with(entrypoint=["/app/start"]),
    )
    d = detail(unpack(client, image, release=True))
    assert "not executable" in d["reason"]
    assert "layer" not in d


def test_restored_directory_drops_stale_attribution(client):
    # layer 2 deletes usr/bin; layer 3 brings the directory back but never
    # restores python3.  The stale record for the directory no longer
    # explains the missing interpreter.
    image = make_image(
        [
            make_layer([
                ("app/start", "file", script("/usr/bin/python3"), 0o755),
                ("usr/bin/python3", "file", ELF, 0o755),
            ]),
            make_layer([("usr/.wh.bin", "whiteout", None)]),
            make_layer([("usr/bin/other", "file", b"x\n")]),
        ],
        config=config_with(entrypoint=["/app/start"]),
    )
    d = detail(unpack(client, image, release=True))
    assert d["path"] == "/usr/bin/python3"
    assert "layer" not in d
    assert "marker" not in d


def test_elf_loader_replaced_by_dangling_symlink(client):
    # The loader is whiteout-deleted and re-created as a dangling symlink;
    # the failure is still attributed to the layer that deleted the loader.
    image = make_image(
        [
            make_layer([
                ("app/start", "file", ELF_WITH_LOADER, 0o755),
                ("lib64", "dir", None),
                ("lib64/ld-linux-x86-64.so.2", "file", ELF, 0o755),
            ]),
            make_layer([
                ("lib64/.wh.ld-linux-x86-64.so.2", "whiteout", None),
                ("lib64/ld-linux-x86-64.so.2", "symlink", "/missing"),
            ]),
        ],
        config=config_with(entrypoint=["/app/start"]),
    )
    d = detail(unpack(client, image, release=True))
    assert d["layer"] == 2
    assert d["marker"] == "lib64/.wh.ld-linux-x86-64.so.2"


def test_opaque_marker_does_not_hide_directory_restore(client):
    # opaque deletion of python3 in layer 2; layer 3 adds a sibling.  The
    # sibling does not restore python3, so attribution must still point at
    # the layer-2 opaque marker.
    image = make_image(
        [
            make_layer([
                ("app/start", "file", script("/usr/bin/python3"), 0o755),
                ("usr/bin/python3", "file", ELF, 0o755),
            ]),
            make_layer([("usr/bin/.wh..wh..opq", "opaque", None)]),
            make_layer([("usr/bin/other", "file", b"x\n")]),
        ],
        config=config_with(entrypoint=["/app/start"]),
    )
    d = detail(unpack(client, image, release=True))
    assert d["layer"] == 2
    assert d["marker"] == "usr/bin/.wh..wh..opq"



# ---------------------------------------------------------------------------
# no rootfs.tar on failure
# ---------------------------------------------------------------------------


def test_failed_release_does_not_return_rootfs(client):
    image = make_image(
        [make_layer([("app/start", "file", script("/usr/bin/python3"), 0o755)])],
        config=config_with(entrypoint=["/app/start"]),
    )
    r = unpack(client, image, release=True)
    assert r.status_code == 400
    assert r.headers["content-type"].startswith("application/json")
    assert b"rootfs" not in r.content


# ---------------------------------------------------------------------------
# release mode plumbing
# ---------------------------------------------------------------------------


def failing_image():
    return make_image(
        [make_layer([("app/start", "file", script("/usr/bin/python3"), 0o755)])],
        config=config_with(entrypoint=["/app/start"]),
    )


def test_release_mode_as_multipart_field(client):
    r = client.post(
        "/unpack",
        files={"file": ("image.tar", failing_image(), "application/x-tar")},
        data={"release": "true"},
    )
    assert r.status_code == 400
    assert isinstance(r.json()["detail"], dict)


def test_release_mode_does_not_affect_plain_unpack(client):
    r = client.post(
        "/unpack",
        files={"file": ("image.tar", failing_image(), "application/x-tar")},
        data={"release": "false"},
    )
    assert r.status_code == 200


def test_marker_paths_are_normalized(client):
    image = make_image(
        [
            make_layer([
                ("app/start", "file", script("/usr/bin/python3"), 0o755),
                ("usr/bin/python3", "file", ELF, 0o755),
            ]),
            make_layer([("./usr//bin/.wh.python3", "whiteout", None)]),
        ],
        config=config_with(entrypoint=["/app/start"]),
    )
    d = detail(unpack(client, image, release=True))
    assert d["marker"] == "usr/bin/.wh.python3"


def test_working_dir_makes_relative_entry_not_found(client):
    image = make_image(
        [make_layer([("bin/app", "file", ELF, 0o755)])],
        config=config_with(entrypoint=["bin/app"], workdir="/opt"),
    )
    d = detail(unpack(client, image, release=True))
    assert "/opt/bin/app" in (d.get("path") or "")


def test_empty_path_entry_means_working_dir(client):
    image = make_image(
        [make_layer([("srv/app", "file", ELF, 0o755)])],
        config=config_with(entrypoint=["app"], env=["PATH="], workdir="/srv"),
    )
    assert unpack(client, image, release=True).status_code == 200


def test_interpreter_symlink_deleted_by_whiteout(client):
    image = make_image(
        [
            make_layer([
                ("app/start", "file", script("/usr/bin/python3"), 0o755),
                ("usr/bin/python3", "symlink", "/usr/local/bin/python3.12"),
                ("usr/local/bin", "dir", None),
                ("usr/local/bin/python3.12", "file", ELF, 0o755),
            ]),
            make_layer([("usr/bin/.wh.python3", "whiteout", None)]),
        ],
        config=config_with(entrypoint=["/app/start"]),
    )
    d = detail(unpack(client, image, release=True))
    assert d["path"] == "/usr/bin/python3"
    assert d["layer"] == 2
    assert d["marker"] == "usr/bin/.wh.python3"


def test_interpreter_target_deleted_by_whiteout(client):
    image = make_image(
        [
            make_layer([
                ("app/start", "file", script("/usr/bin/python3"), 0o755),
                ("usr/bin/python3", "symlink", "/usr/local/bin/python3.12"),
                ("usr/local/bin", "dir", None),
                ("usr/local/bin/python3.12", "file", ELF, 0o755),
            ]),
            make_layer([("usr/local/bin/.wh.python3.12", "whiteout", None)]),
        ],
        config=config_with(entrypoint=["/app/start"]),
    )
    d = detail(unpack(client, image, release=True))
    # the resolved target is missing and attributed to the layer
    assert d["path"] == "/usr/bin/python3"
    assert d["layer"] == 2
    assert d["marker"] == "usr/local/bin/.wh.python3.12"


def test_interpreter_whiteout_with_parent_opaque(client):
    image = make_image(
        [
            make_layer([
                ("app/start", "file", script("/opt/py/bin/python3"), 0o755),
                ("opt/py/bin", "dir", None),
                ("opt/py/bin/python3", "file", ELF, 0o755),
            ]),
            make_layer([("opt/py/.wh..wh..opq", "opaque", None)]),
        ],
        config=config_with(entrypoint=["/app/start"]),
    )
    d = detail(unpack(client, image, release=True))
    assert d["path"] == "/opt/py/bin/python3"
    assert d["layer"] == 2
    assert d["marker"] == "opt/py/.wh..wh..opq"


def test_elf_loader_restored_by_later_layer(client):
    image = make_image(
        [
            make_layer([
                ("app/start", "file", ELF_WITH_LOADER, 0o755),
                ("lib64", "dir", None),
                ("lib64/ld-linux-x86-64.so.2", "file", ELF, 0o755),
            ]),
            make_layer([("lib64/.wh.ld-linux-x86-64.so.2", "whiteout", None)]),
            make_layer([
                ("lib64", "dir", None),
                ("lib64/ld-linux-x86-64.so.2", "file", ELF, 0o755),
            ]),
        ],
        config=config_with(entrypoint=["/app/start"]),
    )
    assert unpack(client, image, release=True).status_code == 200


def test_script_interpreter_that_is_a_script_rejected(client):
    image = make_image(
        [make_layer([
            ("app/start", "file", script("/usr/bin/wrapper"), 0o755),
            ("usr/bin/wrapper", "file", script("/usr/bin/python3"), 0o755),
            ("usr/bin/python3", "file", ELF, 0o755),
        ])],
        config=config_with(entrypoint=["/app/start"]),
    )
    d = detail(unpack(client, image, release=True))
    assert d["path"] == "/usr/bin/wrapper"
    assert "not an amd64 ELF" in d["reason"]


def test_shebang_with_arguments_accepted(client):
    image = make_image(
        [make_layer([
            ("app/start", "file", script("/usr/bin/python3", "-B -u"), 0o755),
            ("usr/bin/python3", "file", ELF, 0o755),
        ])],
        config=config_with(entrypoint=["/app/start"]),
    )
    assert unpack(client, image, release=True).status_code == 200


def test_entry_that_is_hardlink_to_elf(client):
    image = make_image(
        [make_layer([
            ("bin/real", "file", ELF, 0o755),
            ("bin/app", "hardlink", "bin/real", 0o755),
        ])],
        config=config_with(entrypoint=["/bin/app"]),
    )
    assert unpack(client, image, release=True).status_code == 200


def test_truncated_elf_rejected(client):
    image = make_image(
        [make_layer([("app/start", "file", b"\x7fELF\x02\x01" + b"\0" * 10, 0o755)])],
        config=config_with(entrypoint=["/app/start"]),
    )
    d = detail(unpack(client, image, release=True))
    assert "ELF" in d["reason"]

