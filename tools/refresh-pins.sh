#!/usr/bin/env bash
# Show the pinned gluetun release and the newest one upstream, with its digest.
# Changes nothing: a newer release is pinned by hand after a run on the dev VM
# (WireGuard and OpenVPN exits), and the run is noted in the changelog.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
repo=docker.io/qmcgaw/gluetun
pinned=$(grep -o 'gluetun:v[0-9.]*' module/provider.py | cut -d: -f2)
newest=$(skopeo list-tags "docker://$repo" | python3 -c '
import json, re, sys
tags = [t for t in json.load(sys.stdin)["Tags"] if re.fullmatch(r"v\d+\.\d+\.\d+", t)]
print(max(tags, key=lambda t: tuple(map(int, t[1:].split(".")))))')
digest=$(skopeo inspect --raw "docker://$repo:$newest" | sha256sum | cut -d' ' -f1)
echo "pinned  $pinned"
echo "newest  $newest  $repo:$newest@sha256:$digest"
