"""Check that the configured entry point can actually start inside a rootfs.

The check runs *after* all layers have been applied, against the final
filesystem only, and never replays a layer.  Layer attribution for a missing
interpreter / ELF loader comes from deletion records that were captured while
the layers were being applied (see :func:`app.unpacker.apply_layer`).

Rules implemented here (in the order the service applies them):

* the entry command is ``Entrypoint[0]`` or, when that is empty,
  ``Cmd[0]``;
* a relative command is resolved against ``WorkingDir`` (default ``/``);
* a command without a slash is searched in the image's ``PATH`` (default
  ``/usr/bin:/bin``), taking the first regular file with an execute bit;
* symlinks are resolved inside the final rootfs and the execute bit is
  checked on the resolved file;
* an ``amd64`` ELF is accepted; a script is accepted when its shebang names
  an absolute interpreter, which must itself be an executable ELF;
* when an ELF has ``PT_INTERP``, the loader is checked as well;
* a selected command is never re-selected: a broken interpreter/loader is a
  failure even if a later ``PATH`` candidate would work;
* if an interpreter/loader is gone because a whiteout or opaque marker
  actually deleted it, the layer number (1-based) and the marker path are
  reported; markers that deleted nothing, or whose target was re-created
  later, never attribute.

Every failure carries exactly the entry point (``entry``), the offending
container path (``path``) and the reason, plus ``layer``/``marker`` only when
the deletion records explain the missing file.
"""

from __future__ import annotations

import os
import posixpath
import stat
import struct

MAX_SYMLINK_DEPTH = 255
MAX_SHEBANG_DEPTH = 4
DEFAULT_PATH = "/usr/bin:/bin"
ELF_MAGIC = b"\x7fELF"
EM_X86_64 = 62


class StartupError(Exception):
    """The unpacked image cannot start its configured entry point."""

    def __init__(self, entry, path, reason, layer=None, marker=None):
        super().__init__(reason)
        self.entry = entry
        self.path = path
        self.reason = reason
        self.layer = layer
        self.marker = marker

    def as_detail(self):
        detail = {"entry": self.entry, "path": self.path, "reason": self.reason}
        if self.layer is not None:
            detail["layer"] = self.layer
        if self.marker is not None:
            detail["marker"] = self.marker
        return detail


class _ResolveError(Exception):
    def __init__(self, path, reason):
        super().__init__(reason)
        self.path = path
        self.reason = reason


# ---------------------------------------------------------------------------
# path handling (all paths below are "container" paths, i.e. /usr/bin/foo)
# ---------------------------------------------------------------------------


def _norm_container_path(path):
    """Normalize an absolute container path."""
    if not path.startswith("/"):
        path = "/" + path
    # posixpath.normpath keeps a leading '//', which has no meaning here.
    path = posixpath.normpath(path)
    while path.startswith("//"):
        path = "/" + path.lstrip("/")
    return path


def _join_container(base, rel):
    if rel.startswith("/"):
        return _norm_container_path(rel)
    return _norm_container_path(posixpath.join(base, rel))


def _lexical_parts(parts):
    out = []
    for p in parts:
        if p in ("", "."):
            continue
        if p == "..":
            if out:
                out.pop()
            continue
        out.append(p)
    return out


def _resolve(rootfs, path):
    """Resolve *path* inside *rootfs*, following every symlink.

    Returns ``(container_path, stat_or_None)``.  ``container_path`` is the
    best-effort fully resolved path even when the target does not exist (the
    remaining components are normalized lexically), which lets the caller
    match it against deletion records.  Absolute symlink targets are
    interpreted relative to the rootfs, as in a container.
    """
    path = _norm_container_path(path)
    parts = [p for p in path.split("/") if p not in ("", ".")]
    resolved = []
    todo = list(parts)
    depth = 0
    while todo:
        comp = todo.pop(0)
        if comp == "..":
            if resolved:
                resolved.pop()
            else:
                raise _ResolveError(path, f"path escapes rootfs: {path!r}")
            continue
        candidate = os.path.join(rootfs, *(resolved + [comp]))
        try:
            st = os.lstat(candidate)
        except (FileNotFoundError, NotADirectoryError):
            # The rest cannot be resolved.  Keep it lexically so a deletion
            # of an ancestor directory can still be attributed.
            rest = _lexical_parts(resolved + [comp] + todo)
            return "/" + "/".join(rest), None
        except OSError as exc:
            raise _ResolveError(path, f"cannot inspect {path!r}: {exc}")
        if stat.S_ISLNK(st.st_mode):
            depth += 1
            if depth > MAX_SYMLINK_DEPTH:
                raise _ResolveError(path, f"too many symlinks resolving {path!r}")
            try:
                target = os.readlink(candidate)
            except OSError as exc:
                raise _ResolveError(path, f"cannot read link {path!r}: {exc}")
            tparts = [p for p in target.split("/") if p not in ("", ".")]
            if target.startswith("/"):
                resolved = []
            todo = tparts + todo
        else:
            resolved.append(comp)

    resolved = _lexical_parts(resolved)
    container = "/" + "/".join(resolved)
    if not resolved:
        container = "/"
    try:
        st = os.lstat(os.path.join(rootfs, *resolved))
    except (FileNotFoundError, NotADirectoryError):
        return container, None
    except OSError as exc:
        raise _ResolveError(container, f"cannot inspect {container!r}: {exc}")
    return container, st


def _find_deletion(rootfs, deletions, candidates):
    """Return the last deletion record that explains a missing path.

    *candidates* are container paths that could name the missing file: the
    path as written in the config and the fully resolved path.  A record
    only counts when the marked path is still absent from the final
    filesystem; a marker whose target (or ancestor) was re-created by a
    later write no longer accounts for what is missing below it.
    """
    found = None
    for layer, marker, deleted in deletions or ():
        base = deleted.rstrip("/") or "/"
        if not any(
            base == "/"
            or candidate == base
            or candidate.startswith(base + "/")
            for candidate in candidates
        ):
            continue
        if base == "/" or not _restored(rootfs, base):
            found = (layer, marker)
    return found


def _restored(rootfs, container_path):
    """True when *container_path* still resolves to something in the final
    rootfs.  A dangling symlink counts as missing: the whiteout that removed
    the real file still explains why it is gone."""
    try:
        _, st = _resolve(rootfs, container_path)
    except _ResolveError:
        return False
    return st is not None


# ---------------------------------------------------------------------------
# config helpers
# ---------------------------------------------------------------------------


def _first_item(value):
    if isinstance(value, str):
        tokens = value.split()
        return tokens[0] if tokens else ""
    if isinstance(value, (list, tuple)) and value:
        first = value[0]
        return first if isinstance(first, str) else ""
    return ""


def _select_entry(inner):
    """First item of Entrypoint; when that is empty, first item of Cmd."""
    entry = _first_item(inner.get("Entrypoint"))
    if entry:
        return entry
    entry = _first_item(inner.get("Cmd"))
    return entry or None


def _working_dir(inner):
    value = inner.get("WorkingDir")
    if not isinstance(value, str) or not value:
        value = "/"
    return _norm_container_path(value)


def _path_dirs(inner, working_dir):
    value = None
    env = inner.get("Env")
    if isinstance(env, list):
        for item in env:
            if isinstance(item, str) and item.startswith("PATH="):
                value = item[len("PATH="):]
    if value is None:
        value = DEFAULT_PATH
    dirs = []
    for item in value.split(":"):
        if item == "":
            item = working_dir  # POSIX: empty PATH entry means the cwd
        dirs.append(_join_container(working_dir, item))
    return dirs


# ---------------------------------------------------------------------------
# executable checks
# ---------------------------------------------------------------------------


def _read_first_bytes(path, size):
    with open(path, "rb") as f:
        return f.read(size)


def _read_first_line(path, limit=4096):
    """Return the bytes before the first LF, or None when the line is longer
    than *limit* (the kernel rejects over-long shebang lines)."""
    with open(path, "rb") as f:
        data = f.read(limit + 1)
    head, sep, _ = data.partition(b"\n")
    if not sep and len(data) > limit:
        return None
    return head


def _parse_shebang(entry, line, display_path):
    body = line[2:].lstrip(b" \t")
    parts = body.split()
    if not parts:
        raise StartupError(entry, display_path, "shebang has no interpreter")
    return parts[0].decode("utf-8", "surrogateescape")


def _elf_interpreter(entry, path, display_path):
    """Return PT_INTERP (str) for an amd64 ELF, or None when there is none.

    Raises StartupError when the file claims to be ELF but is not a valid
    amd64 ELF.
    """
    try:
        with open(path, "rb") as f:
            header = f.read(64)
            if len(header) < 64:
                raise StartupError(
                    entry, display_path, "invalid amd64 ELF: truncated header"
                )
            if header[4] != 2 or header[5] != 1:
                raise StartupError(
                    entry,
                    display_path,
                    "not an amd64 ELF: unsupported ELF class or byte order",
                )
            machine = struct.unpack_from("<H", header, 18)[0]
            if machine != EM_X86_64:
                raise StartupError(
                    entry,
                    display_path,
                    f"not an amd64 ELF: e_machine={machine}",
                )
            phoff = struct.unpack_from("<Q", header, 32)[0]
            phentsize = struct.unpack_from("<H", header, 54)[0]
            phnum = struct.unpack_from("<H", header, 56)[0]
            if phnum == 0:
                return None
            if phentsize < 56:
                raise StartupError(
                    entry,
                    display_path,
                    "invalid amd64 ELF: bad program header size",
                )
            for index in range(phnum):
                offset = phoff + index * phentsize
                if offset < 0:
                    raise StartupError(
                        entry,
                        display_path,
                        "invalid amd64 ELF: bad program header",
                    )
                f.seek(offset)
                ph = f.read(56)
                if len(ph) < 56:
                    raise StartupError(
                        entry,
                        display_path,
                        "invalid amd64 ELF: truncated program header",
                    )
                if struct.unpack_from("<I", ph, 0)[0] != 3:  # PT_INTERP
                    continue
                p_offset = struct.unpack_from("<Q", ph, 8)[0]
                p_filesz = struct.unpack_from("<Q", ph, 32)[0]
                if p_filesz == 0 or p_filesz > 65536:
                    raise StartupError(
                        entry, display_path, "invalid amd64 ELF: bad PT_INTERP"
                    )
                f.seek(p_offset)
                raw = f.read(p_filesz)
                if len(raw) < p_filesz:
                    raise StartupError(
                        entry,
                        display_path,
                        "invalid amd64 ELF: truncated PT_INTERP",
                    )
                raw = raw.split(b"\x00", 1)[0]
                if not raw:
                    raise StartupError(
                        entry, display_path, "invalid amd64 ELF: empty PT_INTERP"
                    )
                return raw.decode("utf-8", "surrogateescape")
            return None
    except StartupError:
        raise
    except OSError as exc:
        raise StartupError(
            entry, display_path, f"cannot read executable: {exc}"
        )


def _missing(rootfs, entry, display_path, reason, role, resolved, deletions):
    layer = marker = None
    if role in ("interpreter", "loader"):
        # Deletion records hold the path of the entry that existed.  Match
        # both the requested container path and the fully resolved target,
        # so deleting a symlink and deleting its target are both attributed.
        found = _find_deletion(
            rootfs, deletions, {display_path, resolved}
        )
        if found is not None:
            layer, marker = found
    return StartupError(entry, display_path, reason, layer=layer, marker=marker)


def _check_executable(
    rootfs,
    entry,
    display_path,
    role,
    deletions,
    working_dir="/",
    depth=0,
    validate_format=True,
    must_be_elf=False,
):
    """Resolve one executable and (optionally) inspect what it needs.

    ``must_be_elf`` is used for shebang interpreters: they have to be an
    amd64 ELF themselves (a script interpreter that is another script is not
    supported).
    """
    try:
        resolved, st = _resolve(rootfs, display_path)
    except _ResolveError as exc:
        raise StartupError(entry, exc.path, exc.reason)

    if st is None:
        if role == "loader":
            reason = "ELF loader (PT_INTERP) not found"
        else:
            reason = f"{role} not found"
        raise _missing(
            rootfs, entry, display_path, reason, role, resolved, deletions
        )
    if not stat.S_ISREG(st.st_mode):
        raise StartupError(
            entry, display_path, f"{role} is not a regular file"
        )
    if not (st.st_mode & 0o111):
        raise StartupError(entry, display_path, f"{role} is not executable")

    if not validate_format:
        return

    full = os.path.join(rootfs, *[p for p in resolved.split("/") if p])
    try:
        head = _read_first_bytes(full, 4)
    except OSError as exc:
        raise StartupError(entry, display_path, f"cannot read {role}: {exc}")

    if head == ELF_MAGIC:
        interpreter = _elf_interpreter(entry, full, display_path)
        if interpreter is None:
            return
        # Relative PT_INTERP is resolved against the working directory, as
        # the kernel does when it execs the program.
        loader = _join_container(working_dir, interpreter)
        _check_executable(
            rootfs,
            entry,
            loader,
            "loader",
            deletions,
            working_dir=working_dir,
            depth=depth + 1,
            validate_format=False,
        )
        return

    if head.startswith(b"#!"):
        if must_be_elf:
            raise StartupError(
                entry, display_path, f"{role} is not an amd64 ELF"
            )
        if depth >= MAX_SHEBANG_DEPTH:
            raise StartupError(
                entry, display_path, "too many nested shebang interpreters"
            )
        try:
            line = _read_first_line(full)
        except OSError as exc:
            raise StartupError(entry, display_path, f"cannot read {role}: {exc}")
        if line is None:
            raise StartupError(
                entry, display_path, "shebang line is too long"
            )
        interpreter = _parse_shebang(entry, line, display_path)
        # Only an absolute interpreter path is supported; it is resolved
        # inside the final rootfs just like the entry point.
        if not interpreter.startswith("/"):
            raise StartupError(
                entry,
                display_path,
                "shebang interpreter must be an absolute path",
            )
        _check_executable(
            rootfs,
            entry,
            interpreter,
            "interpreter",
            deletions,
            working_dir=working_dir,
            depth=depth + 1,
            must_be_elf=True,
        )
        return

    raise StartupError(
        entry,
        display_path,
        f"{role} is not an amd64 ELF or a shebang script",
    )


# ---------------------------------------------------------------------------
# public entry
# ---------------------------------------------------------------------------


def check_startup(rootfs, config, deletions):
    """Raise StartupError when the image's configured entry cannot start."""
    inner = config.get("config") if isinstance(config, dict) else None
    if not isinstance(inner, dict):
        inner = {}

    working_dir = _working_dir(inner)
    entry = _select_entry(inner)
    if entry is None:
        raise StartupError(
            None, None, "no Entrypoint or Cmd in image config"
        )

    if "/" in entry:
        candidate = _join_container(working_dir, entry)
        _check_executable(
            rootfs,
            entry,
            candidate,
            "entrypoint",
            deletions,
            working_dir=working_dir,
            depth=1,
        )
        return

    # No slash: search PATH.  The first candidate that resolves to a regular
    # executable file is selected; inspection failures never fall through to
    # a later candidate.
    selected = None
    for directory in _path_dirs(inner, working_dir):
        candidate = _join_container(directory, entry)
        try:
            _, st = _resolve(rootfs, candidate)
        except _ResolveError:
            continue
        if st is None or not stat.S_ISREG(st.st_mode):
            continue
        if not (st.st_mode & 0o111):
            continue
        selected = candidate
        break

    if selected is None:
        raise StartupError(
            entry,
            entry,
            "command not found in PATH",
        )
    _check_executable(
        rootfs,
        entry,
        selected,
        "entrypoint",
        deletions,
        working_dir=working_dir,
        depth=1,
    )
