"""Every upstream image this module builds on or runs is a release, never a
floating tag; an application image (not a distribution base) is pinned by
digest as well (P3 of the fix plan)."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).parents[2] / "module"
DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")
FLOATING = {"latest", "edge", "main", "master", "dev", "nightly", "rawhide"}
# Distribution bases on a release branch get that release's security fixes;
# they may stay unpinned. Everything else needs a digest.
DISTRO = re.compile(
    r"^(docker\.io/library/)?(alpine|fedora|debian|ubuntu)$|fedoraproject\.org/fedora$"
)


def _refs():
    for cf in ROOT.rglob("Containerfile"):
        for line in cf.read_text().splitlines():
            if m := re.match(r"\s*FROM\s+(\S+)", line):
                yield str(cf.relative_to(ROOT)), m[1]
    for py in ROOT.rglob("*.py"):
        text = re.sub(r'"\s*\n\s*"', "", py.read_text())  # join split string literals
        for m in re.finditer(
            r'"((?:docker\.io|quay\.io|ghcr\.io|registry\.[\w.]+)/[^"\s]+)"', text
        ):
            yield str(py.relative_to(ROOT)), m[1]


def _problem(ref: str) -> str | None:
    name, _, tag = ref.split("@")[0].rpartition(":")
    if not name or "/" in tag:
        return "no tag"
    if tag in FLOATING:
        return f"floating tag {tag!r}"
    if not DIGEST.search(ref) and not DISTRO.search(name):
        return "no digest"
    return None


def test_upstream_images_are_releases_pinned_by_digest():
    found = list(_refs())
    assert found, "the check found no image references: its patterns are out of date"
    loose = [f"{where}: {ref} ({why})" for where, ref in found if (why := _problem(ref))]
    assert not loose, "unpinned upstream images:\n  " + "\n  ".join(loose)


def test_the_check_catches_what_it_should():
    assert _problem("docker.io/qmcgaw/gluetun:latest")
    assert _problem("docker.io/qmcgaw/gluetun:v3.41.3")
    assert _problem("registry.fedoraproject.org/fedora:latest")
    assert not _problem("docker.io/library/alpine:3.25")
    assert not _problem("docker.io/x/y:1.2.3@sha256:" + "a" * 64)
