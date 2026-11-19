"""Build small OCI Image Layout tars for startup-chain tests."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import struct
import tarfile

MT_INDEX = "application/vnd.oci.image.index.v1+json"
MT_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
MT_CONFIG = "application/vnd.oci.image.config.v1+json"
MT_LAYER = "application/vnd.oci.image.layer.v1.tar"
MT_LAYER_GZ = "application/vnd.oci.image.layer.v1.tar+gzip"

FIXED_MTIME = 1_700_000_000


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_elf(interp: str | None = None, machine: int = 62) -> bytes:
    """Minimal 64-bit little-endian ELF with an optional PT_INTERP."""
    ehsize = 64
    phentsize = 56
    phnum = 1 if interp else 0
    body_offset = ehsize + phentsize * phnum
    interp_bytes = b""
    if interp:
        interp_bytes = interp.encode() + b"\x00"
    total = body_offset + len(interp_bytes) + 16
    blob = bytearray(total)
    blob[0:4] = b"\x7fELF"
    blob[4] = 2  # ELFCLASS64
    blob[5] = 1  # little endian
    blob[6] = 1  # EV_CURRENT
    struct.pack_into("<H", blob, 16, 2)  # e_type = ET_EXEC
    struct.pack_into("<H", blob, 18, machine)
    struct.pack_into("<I", blob, 20, 1)  # e_version
    struct.pack_into("<Q", blob, 32, ehsize)  # e_phoff
    struct.pack_into("<H", blob, 52, ehsize)  # e_ehsize
    struct.pack_into("<H", blob, 54, phentsize)
    struct.pack_into("<H", blob, 56, phnum)
    if interp:
        struct.pack_into("<I", blob, ehsize, 3)  # PT_INTERP
        struct.pack_into("<Q", blob, ehsize + 8, body_offset)
        struct.pack_into("<Q", blob, ehsize + 32, len(interp_bytes))
        blob[body_offset:body_offset + len(interp_bytes)] = interp_bytes
    return bytes(blob)


def script(interp: str, args: str = "") -> bytes:
    line = f"#!{interp} {args}".rstrip() + "\n"
    return line.encode() + b"echo hello\n"


def make_layer(entries, mtime=FIXED_MTIME) -> bytes:
    """entries: (name, kind, payload, mode) or 3-tuples.

    kind: file / dir / symlink / hardlink / whiteout / opaque
    """
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for entry in entries:
            name, kind, payload = entry[:3]
            mode = entry[3] if len(entry) > 3 else None
            ti = tarfile.TarInfo(name)
            ti.mtime = mtime
            ti.uid = ti.gid = 0
            if kind == "dir":
                ti.type = tarfile.DIRTYPE
                ti.mode = 0o755 if mode is None else mode
                tf.addfile(ti)
            elif kind == "file":
                data = payload if isinstance(payload, bytes) else payload.encode()
                ti.type = tarfile.REGTYPE
                ti.mode = 0o644 if mode is None else mode
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
            elif kind == "symlink":
                ti.type = tarfile.SYMTYPE
                ti.mode = 0o777 if mode is None else mode
                ti.linkname = payload
                tf.addfile(ti)
            elif kind == "hardlink":
                ti.type = tarfile.LNKTYPE
                ti.mode = 0o644 if mode is None else mode
                ti.linkname = payload
                tf.addfile(ti)
            elif kind == "whiteout":
                ti.type = tarfile.REGTYPE
                ti.mode = 0o000
                ti.size = 0
                tf.addfile(ti, io.BytesIO(b""))
            elif kind == "opaque":
                ti.type = tarfile.REGTYPE
                ti.mode = 0o000
                ti.size = 0
                tf.addfile(ti, io.BytesIO(b""))
            else:
                raise ValueError(kind)
    return buf.getvalue()


def make_image(layers, config=None, gzip_layers=(), architecture="amd64", os_name="linux"):
    """layers: list of layer tar bytes.  config: image config dict."""
    config = dict(config or {})
    config.setdefault("architecture", architecture)
    config.setdefault("os", os_name)
    config.setdefault(
        "rootfs",
        {
            "type": "layers",
            # diff_ids are computed on the *uncompressed* tar
            "diff_ids": [f"sha256:{sha256(layer)}" for layer in layers],
        },
    )
    config_b = json.dumps(config, sort_keys=True).encode()

    layer_descs = []
    blobs = {}
    for i, layer in enumerate(layers):
        if i in gzip_layers:
            blob = gzip.compress(layer, compresslevel=9, mtime=FIXED_MTIME)
            media = MT_LAYER_GZ
        else:
            blob = layer
            media = MT_LAYER
        blobs[f"blobs/sha256/{sha256(blob)}"] = blob
        layer_descs.append(
            {"mediaType": media, "digest": f"sha256:{sha256(blob)}", "size": len(blob)}
        )

    manifest = {
        "schemaVersion": 2,
        "mediaType": MT_MANIFEST,
        "config": {
            "mediaType": MT_CONFIG,
            "digest": f"sha256:{sha256(config_b)}",
            "size": len(config_b),
        },
        "layers": layer_descs,
    }
    manifest_b = json.dumps(manifest, sort_keys=True).encode()
    blobs[f"blobs/sha256/{sha256(config_b)}"] = config_b
    blobs[f"blobs/sha256/{sha256(manifest_b)}"] = manifest_b

    index = {
        "schemaVersion": 2,
        "mediaType": MT_INDEX,
        "manifests": [{
            "mediaType": MT_MANIFEST,
            "digest": f"sha256:{sha256(manifest_b)}",
            "size": len(manifest_b),
        }],
    }
    index_b = json.dumps(index, sort_keys=True).encode()

    def add(tf, name, data):
        ti = tarfile.TarInfo(name)
        ti.mtime = FIXED_MTIME
        ti.uid = ti.gid = 0
        ti.size = len(data)
        tf.addfile(ti, io.BytesIO(data))

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        add(tf, "oci-layout", b'{"imageLayoutVersion":"1.0.0"}')
        add(tf, "index.json", index_b)
        for name in sorted(blobs):
            add(tf, name, blobs[name])
    return buf.getvalue()
