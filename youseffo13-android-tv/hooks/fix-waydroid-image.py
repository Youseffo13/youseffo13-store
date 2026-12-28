#!/usr/bin/env python3
"""Download supechicken/waydroid and repackage it without SELinux PAX xattrs.

Docker Engine 29.7.x (moby/go-archive#109) fails to extract images built with
buildah/podman when a symlink entry carries a security.selinux xattr and its
target has not been created yet (usr-merge layouts such as bin -> usr/bin).
The WayDroid-ATV image has these xattrs on every tar entry, so docker pull
fails with:

    failed to register layer: lsetxattr /system/etc: xattr "security.selinux":
    no such file or directory

This script streams the registry layer, drops only that SELinux PAX xattr,
and writes a docker-archive (manifest.json, config.json, layer-*.tar.gz)
that `docker load` can import without hitting the bug.
"""

import gzip
import hashlib
import io
import json
import os
import struct
import sys
import tarfile
import time
import urllib.request

REPO = "supechicken/waydroid"
TAG = "lineage-23.2"
REGISTRY = "https://registry-1.docker.io"
TOKEN_URL = (
    "https://auth.docker.io/token"
    "?service=registry.docker.io&scope=repository:%s:pull" % REPO
)
ACCEPT = ", ".join(
    [
        "application/vnd.docker.distribution.manifest.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.index.v1+json",
    ]
)

WORKDIR = os.environ.get("WORKDIR", "/work")

PATCH_LABEL = "org.youseffo13.androidtv.dockerfix"
# waydroid-preinit checks /.dockerenv; in Docker it does umount2("/dev") and
# mounts a fresh tmpfs, then requires binderfs (mount("binder", ...)), which the
# umbrelOS kernel does not provide (CONFIG_ANDROID_BINDERFS is unset). The
# non-Docker branch keeps the container /dev (with the legacy /dev/binder bind
# mount from compose) and skips binderfs when /dev/binder is a char device.
# At 0x2c154c `jne 0x2c16f2` selects the Docker branch: patch it to NOPs.
PREINIT_NAME = "system/bin/waydroid-preinit"
PREINIT_JUMP_VADDR = 0x2C154C
PREINIT_JUMP_BYTES = bytes.fromhex("0f85a0010000")


def log(message):
    print("android-tv: %s" % message, flush=True)


def patch_preinit(data):
    if len(data) < 64 or data[:4] != b"\x7fELF" or data[4] != 2:
        raise SystemExit("waydroid-preinit: unexpected ELF format")
    e_phoff = struct.unpack_from("<Q", data, 0x20)[0]
    e_phentsize = struct.unpack_from("<H", data, 0x36)[0]
    e_phnum = struct.unpack_from("<H", data, 0x38)[0]
    offset = None
    for i in range(e_phnum):
        fields = struct.unpack_from("<IIQQQQQQ", data, e_phoff + i * e_phentsize)
        p_type, _p_flags, p_offset, p_vaddr, _p_paddr, p_filesz = fields[:6]
        if p_type == 1 and p_vaddr <= PREINIT_JUMP_VADDR < p_vaddr + p_filesz:
            offset = p_offset + (PREINIT_JUMP_VADDR - p_vaddr)
            break
    if offset is None:
        raise SystemExit("waydroid-preinit: jump address not mapped")
    if data[offset:offset + len(PREINIT_JUMP_BYTES)] != PREINIT_JUMP_BYTES:
        raise SystemExit("waydroid-preinit: unexpected bytes at Docker branch")
    patched = data[:offset] + b"\x90" * len(PREINIT_JUMP_BYTES) + data[offset + len(PREINIT_JUMP_BYTES):]
    log("patched waydroid-preinit to skip the Docker /dev+binderfs branch")
    return patched


def patch_build_prop(data):
    if b"ro.waydroid.running_in_docker=" in data:
        return data
    patched = data.rstrip(b"\n") + b"\n# Docker: keep waydroid-init Docker mode (preinit patched to non-Docker)\nro.waydroid.running_in_docker=1\n"
    log("patched system/build.prop with ro.waydroid.running_in_docker=1")
    return patched


def patched_payload(normalized_name, data):
    if normalized_name == PREINIT_NAME:
        return patch_preinit(data)
    if normalized_name == "system/build.prop":
        return patch_build_prop(data)
    return None


def open_url(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    return urllib.request.urlopen(req, timeout=300)


def fetch_json(url, headers=None):
    with open_url(url, headers) as response:
        return json.load(response)


class HashingWriter:
    """Hash the uncompressed tar bytes while forwarding them to gzip."""

    def __init__(self, target):
        self.target = target
        self.hasher = hashlib.sha256()
        self.size = 0

    def write(self, data):
        self.hasher.update(data)
        self.size += len(data)
        return self.target.write(data)

    def flush(self):
        return self.target.flush()


def rewrite_layer(token, layer, index):
    digest = layer["digest"]
    log("downloading layer %d (%s, %.0f MB compressed)" % (
        index + 1, digest[:19], layer["size"] / 1000000.0))

    out_name = "layer-%d.tar.gz" % index
    out_path = os.path.join(WORKDIR, out_name)

    headers = {"Authorization": "Bearer %s" % token}
    started = time.time()
    entries = 0

    with open_url("%s/v2/%s/blobs/%s" % (REGISTRY, REPO, digest), headers) as response:
        with tarfile.open(fileobj=response, mode="r|*") as source:
            with open(out_path, "wb") as raw:
                compressed = gzip.GzipFile(
                    filename="", mode="wb", compresslevel=1, fileobj=raw, mtime=0
                )
                hashing = HashingWriter(compressed)
                # PAX_FORMAT preserves long names, xattrs (capabilities) and
                # entry types; path/linkpath/time PAX records are regenerated
                # or dropped to keep the rewritten layer compact.
                tarfile.copybufsize = 1024 * 1024
                with tarfile.open(
                    fileobj=hashing, mode="w|", format=tarfile.PAX_FORMAT
                ) as target:
                    for member in source:
                        member.pax_headers = {
                            key: value
                            for key, value in member.pax_headers.items()
                            if key
                            not in (
                                "SCHILY.xattr.security.selinux",
                                "path",
                                "linkpath",
                                "atime",
                                "ctime",
                            )
                        }
                        if member.isreg():
                            fileobj = source.extractfile(member)
                            normalized = member.name[2:] if member.name.startswith("./") else member.name
                            patched = None
                            if normalized in (PREINIT_NAME, "system/build.prop") and fileobj is not None:
                                raw = fileobj.read()
                                new_data = patched_payload(normalized, raw)
                                if new_data is not None and new_data != raw:
                                    member.size = len(new_data)
                                    patched = io.BytesIO(new_data)
                            if patched is not None:
                                target.addfile(member, patched)
                            elif fileobj is not None:
                                target.addfile(member, fileobj)
                            else:
                                target.addfile(member)
                        else:
                            target.addfile(member)
                        entries += 1
                        if entries % 1000 == 0:
                            log("rewrote %d entries (%.0fs)" % (
                                entries, time.time() - started))
                compressed.close()

    diff_id = "sha256:%s" % hashing.hasher.hexdigest()
    log("layer %d ready: %d entries, %.0f MB, diff_id %s" % (
        index + 1, entries, os.path.getsize(out_path) / 1000000.0, diff_id))
    return {"file": out_name, "diff_id": diff_id}


def main():
    tags = sys.argv[1:] or [
        "youseffo13-android-tv-server:latest",
        "youseffo13-waydroid-atv-base:lineage-23.2",
    ]
    os.makedirs(WORKDIR, exist_ok=True)

    token = fetch_json(TOKEN_URL)["token"]
    headers = {"Authorization": "Bearer %s" % token, "Accept": ACCEPT}
    manifest = fetch_json(
        "%s/v2/%s/manifests/%s" % (REGISTRY, REPO, TAG), headers
    )
    if "manifests" in manifest:
        selected = None
        for candidate in manifest["manifests"]:
            platform = candidate.get("platform", {})
            if platform.get("os") == "linux" and platform.get("architecture") == "amd64":
                selected = candidate
                break
        if selected is None:
            raise SystemExit("no linux/amd64 manifest for %s:%s" % (REPO, TAG))
        manifest = fetch_json(
            "%s/v2/%s/manifests/%s" % (REGISTRY, REPO, selected["digest"]),
            headers,
        )

    config = fetch_json(
        "%s/v2/%s/blobs/%s" % (REGISTRY, REPO, manifest["config"]["digest"]),
        headers,
    )
    layers = [
        rewrite_layer(token, layer, index)
        for index, layer in enumerate(manifest.get("layers", []))
    ]
    if not layers:
        raise SystemExit("image has no layers")

    config["rootfs"] = {
        "type": "layers",
        "diff_ids": ["sha256:" + item["diff_id"].split(":", 1)[1] for item in layers],
    }
    labels = dict(config.get("config", {}).get("Labels") or {})
    labels[PATCH_LABEL] = "1"
    config.setdefault("config", {})["Labels"] = labels

    with open(os.path.join(WORKDIR, "config.json"), "w", encoding="utf-8") as handle:
        json.dump(config, handle, separators=(",", ":"))

    archive_manifest = [
        {
            "Config": "config.json",
            "RepoTags": tags,
            "Layers": [item["file"] for item in layers],
        }
    ]
    with open(os.path.join(WORKDIR, "manifest.json"), "w", encoding="utf-8") as handle:
        json.dump(archive_manifest, handle)

    log("image archive ready for docker load")


if __name__ == "__main__":
    main()
