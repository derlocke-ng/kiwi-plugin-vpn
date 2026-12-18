"""Riseup VPN as a source: a free, anonymous OpenVPN exit, built the way
Riseup's own client (RiseupVPN) does it — no account, no configuration.

Riseup runs it on donations ("Please donate", in its provider description);
it costs them about $60 a person a year (https://riseup.net/en/vpn). So: one
certificate request per exit every three to four weeks, the server list only
when an exit is made or renewed, and nothing about the user in any request.

    provider.json        the API's address and the fingerprint of Riseup's CA
    ca.crt               the CA, checked against that fingerprint
    3/config/eip-service.json   servers, locations, OpenVPN settings
    3/cert               a client key and certificate, valid 28 days

The config carries a first line naming its source and location, so a start
can tell a Riseup config from any other and renew its certificate when fewer
than RENEW_DAYS are left.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import ssl
import subprocess
import time
import urllib.request

PROVIDER_URL = "https://riseup.net/provider.json"
CA_URL = "https://black.riseup.net/ca.crt"
API = "https://api.black.riseup.net/3"
DONATE = "https://riseup.net/en/vpn"
SOURCE = "riseup"
MARK = "# kiwi-source: riseup"
RENEW_DAYS = 7
PORTS = ("1194", "80", "53")
PROTOS = ("udp", "tcp")  # UDP first: faster for a VPN; TCP when UDP does not get through
TIMEOUT = 30
AGENT = "kiwi-proxy"  # nothing about the user or the machine
LIMIT = 1 << 20

HELP = (
    "Riseup VPN is run by Riseup, a non-profit collective, on donations: no account, "
    "no logs of your address, free for everyone. It costs them about $60 a person a "
    f"year; if you use it, please donate at {DONATE}. Its exits are shared by many "
    "users in a few cities."
)


class RiseupError(RuntimeError):
    pass


def _get(url: str, *, limit: int = LIMIT) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": AGENT})  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:  # noqa: S310
            body = resp.read(limit + 1)
    except OSError as exc:
        raise RiseupError(f"Riseup did not answer ({url}): {exc}") from exc
    if len(body) > limit:
        raise RiseupError(f"Riseup's answer from {url} is far bigger than it should be")
    return body


def service() -> dict:
    """Riseup's servers, locations and OpenVPN settings."""
    try:
        svc = json.loads(_get(f"{API}/config/eip-service.json"))
    except ValueError as exc:
        raise RiseupError("Riseup's server list is not JSON") from exc
    if not svc.get("gateways") or not svc.get("locations"):
        raise RiseupError("Riseup's server list has no servers")
    return svc


def ca() -> str:
    """Riseup's CA, after checking it against the fingerprint Riseup publishes."""
    try:
        provider = json.loads(_get(PROVIDER_URL))
    except ValueError as exc:
        raise RiseupError("Riseup's provider description is not JSON") from exc
    # "SHA256: 825fe0…": the algorithm, then the hex digest
    algo, _, digest = str(provider.get("ca_cert_fingerprint", "")).partition(":")
    want = re.sub(r"[^0-9a-f]", "", digest.lower()) if algo.strip().upper() == "SHA256" else ""
    pem = _get(CA_URL).decode("ascii", "replace")
    try:
        der = ssl.PEM_cert_to_DER_cert(pem.strip())
    except ValueError as exc:
        raise RiseupError("Riseup's CA is not a certificate") from exc
    if not want or hashlib.sha256(der).hexdigest() != want:
        raise RiseupError("Riseup's CA does not match the fingerprint Riseup publishes")
    return pem.strip()


def client_cert() -> tuple[str, str]:
    """(certificate, key): an anonymous client certificate for one exit."""
    text = _get(f"{API}/cert").decode("ascii", "replace")
    cert = re.search(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", text, re.S)
    key = re.search(
        r"-----BEGIN (?:RSA |EC )?PRIVATE KEY-----.*?-----END (?:RSA |EC )?PRIVATE KEY-----",
        text,
        re.S,
    )
    if not cert or not key:
        raise RiseupError("Riseup's answer holds no client certificate")
    return cert[0], key[0]


def _tz_hours(text: str) -> float | None:
    try:
        return float(str(text).replace("+", ""))
    except ValueError:
        return None


def locations(svc: dict) -> list[dict]:
    """Every location with at least one OpenVPN server: key (lower case, for
    `riseup:<key>`), name, country, servers, time zone."""
    out = []
    for name, loc in sorted(svc.get("locations", {}).items()):
        servers = [g for g in svc["gateways"] if g.get("location") == name and _openvpn(g)]
        if servers:
            out.append({
                "key": re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-"),
                "name": loc.get("name") or name,
                "id": name,
                "country": (loc.get("country_code") or "").upper(),
                "servers": len(servers),
                "tz": _tz_hours(loc.get("timezone", "")),
            })  # fmt: skip
    return out


def _openvpn(gateway: dict, proto: str | None = None) -> dict | None:
    """The gateway's OpenVPN transport, over `proto` when given."""
    for t in gateway.get("capabilities", {}).get("transport", []):
        if t.get("type") == "openvpn" and (proto is None or proto in t.get("protocols", [])):
            return t
    return None


def nearest(svc: dict, *, offset_hours: float | None = None) -> dict:
    """The location whose time zone is closest to this computer's: no lookup,
    nothing sent anywhere. Ties go to the one with more servers."""
    if offset_hours is None:
        offset_hours = time.localtime().tm_gmtoff / 3600
    locs = locations(svc)
    if not locs:
        raise RiseupError("Riseup lists no OpenVPN servers")

    def distance(loc):
        tz = loc["tz"]
        gap = abs(tz - offset_hours) if tz is not None else 24
        return (min(gap, 24 - gap), -loc["servers"])

    return min(locs, key=distance)


def find(svc: dict, wanted: str) -> dict:
    wanted = wanted.strip().lower()
    for loc in locations(svc):
        if wanted in (loc["key"], loc["name"].lower(), loc["id"].lower()):
            return loc
    names = ", ".join(loc["key"] for loc in locations(svc))
    raise RiseupError(f"Riseup has no location {wanted!r}; one of {names}")


def build(
    location: str | None = None, *, proto: str = "udp", svc=None, ca_pem=None, cert=None
) -> str:
    """A whole OpenVPN config for one location (None: the nearest) over `proto`,
    with a new client certificate unless `cert` is given."""
    if proto not in PROTOS:
        raise RiseupError(f"Riseup VPN runs over {' or '.join(PROTOS)}, not {proto!r}")
    svc = svc or service()
    loc = find(svc, location) if location else nearest(svc)
    ca_pem = ca_pem or ca()
    crt, key = cert or client_cert()
    remotes = []
    for g in svc["gateways"]:
        t = _openvpn(g, proto) if g.get("location") == loc["id"] else None
        if not t or not g.get("ip_address"):
            continue
        for port in PORTS:
            if port in t.get("ports", []):
                remotes.append(f"remote {g['ip_address']} {port} # {g.get('host', '')}")
    if not remotes:
        raise RiseupError(f"Riseup lists no OpenVPN server over {proto.upper()} in {loc['name']}")
    # Over UDP a blocked path shows only as a handshake that never ends: give it
    # 20 seconds a server instead of OpenVPN's 60, so another (or TCP) is tried.
    timing = ["hand-window 20"] if proto == "udp" else ["server-poll-timeout 10"]
    return "\n".join([
        f"{MARK} {loc['id']}",
        f"# Riseup VPN, {loc['name']} ({loc['country']}): free, run on donations — {DONATE}",
        "client",
        "dev tun",
        f"proto {proto}",
        "nobind",
        "remote-random",
        *remotes,
        "persist-key",
        "persist-tun",
        "keepalive 10 20",
        *timing,
        "cipher AES-256-GCM",
        "data-ciphers AES-256-GCM",
        "tls-version-min 1.2",
        "remote-cert-tls server",
        "verb 1",
        f"<ca>\n{ca_pem}\n</ca>",
        f"<cert>\n{crt}\n</cert>",
        f"<key>\n{key}\n</key>",
        'pull-filter ignore "tun-ipv6"',
        'pull-filter ignore "route-ipv6"',
        'pull-filter ignore "ifconfig-ipv6"',
        "block-ipv6",
        "",
    ])  # fmt: skip


def location_of(text: str) -> str | None:
    """The Riseup location a config was made for; None when it is not Riseup's."""
    first = text.lstrip().splitlines()[0] if text.strip() else ""
    if first.startswith(MARK):
        return first[len(MARK) :].strip() or None
    return None


def proto_of(text: str) -> str:
    m = re.search(r"(?m)^\s*proto\s+(\w+)", text)
    return m.group(1).lower() if m else "udp"


def _block(text: str, tag: str) -> str | None:
    m = re.search(rf"<{tag}>\s*(.*?)\s*</{tag}>", text, re.S)
    return m.group(1) if m else None


def renew(text: str) -> str:
    """The same location and protocol, Riseup's current servers, a new certificate."""
    return build(location_of(text), proto=proto_of(text))


def over(text: str, proto: str) -> str:
    """The same location and certificate over another protocol (UDP that does
    not get through: TCP)."""
    ca_pem, crt, key = _block(text, "ca"), _block(text, "cert"), _block(text, "key")
    if not (ca_pem and crt and key):
        raise RiseupError("this Riseup config has no certificate to keep")
    return build(location_of(text), proto=proto, ca_pem=ca_pem, cert=(crt, key))


def cert_end(text: str) -> dt.datetime | None:
    """When the config's client certificate ends; None when that cannot be read."""
    m = re.search(r"<cert>(.*?)</cert>", text, re.S)
    if not m:
        return None
    try:
        proc = subprocess.run(  # noqa: S603
            ["openssl", "x509", "-noout", "-enddate"],  # noqa: S607
            input=m[1].strip() + "\n",
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    found = re.search(r"notAfter=(.+)", proc.stdout)
    if not found:
        return None
    try:
        return dt.datetime.strptime(found[1].strip(), "%b %d %H:%M:%S %Y %Z").replace(tzinfo=dt.UTC)
    except ValueError:
        return None


def due(text: str, *, now: dt.datetime | None = None) -> bool:
    """A Riseup config whose certificate ends within RENEW_DAYS (or cannot be read)."""
    if location_of(text) is None:
        return False
    end = cert_end(text)
    now = now or dt.datetime.now(dt.UTC)
    return end is None or end - now < dt.timedelta(days=RENEW_DAYS)
