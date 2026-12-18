"""VPN provider: exit through your own WireGuard or OpenVPN config, using gluetun.

A VPN exit is a tunnel exit (``joins="tunnel"``): the exit's own gluetun owns the
network namespace, gluetun's firewall is the kill switch and its route is the
tunnel. The exit's gateway joins it, so whatever runs on the exit — a Kiwi
Custodia box, a browser — gets TCP and UDP through the VPN, and nothing leaves
any other way.

Each exit has its own config, a WireGuard ``.conf`` or an OpenVPN ``.ovpn``,
checked here when the exit is added (``kiwi-proxy add NAME --module vpn --config
FILE``) and kept as the exit's secret. On start it is prepared for gluetun's
custom provider (a WireGuard endpoint given by name is resolved; OpenVPN servers
on port 53 go last, since gluetun connects to the first ``remote``) and handed
over as a podman secret. gluetun's own lookups are off — its DNS server, its
public-IP check, its version check: the exit's DNS and blocklists are kiwi's,
and kiwi measures the exit itself.

A VPN exit is for the internet (WAN): a WireGuard config must route 0.0.0.0/0.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import ipaddress
import json
import random
import re
import shutil
import socket
import subprocess
import tempfile
from pathlib import Path

from kiwi_proxy import podman, secrets
from kiwi_proxy.models import ContainerSpec, Lease, ProviderManifest
from kiwi_proxy.providers.base import ProviderError, TunnelProvider


def _sibling(name: str):
    """A file beside this one (kiwi-proxy loads provider.py by path, not as a
    package)."""
    import importlib.util
    import sys

    key = f"{__name__}_{name}"
    if key in sys.modules:
        return sys.modules[key]
    spec = importlib.util.spec_from_file_location(key, Path(__file__).with_name(f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[key] = mod
    spec.loader.exec_module(mod)
    return mod


riseup = _sibling("riseup")

# Pinned to a release by digest: "latest" is gluetun's development build.
# tools/refresh-pins.sh shows newer releases; one is taken after a run on the
# dev VM (WireGuard and OpenVPN).
GLUETUN_IMAGE = (
    "docker.io/qmcgaw/gluetun:v3.41.3"
    "@sha256:fa19cc76b2af13d57a8d3dc3066f2ada061b1c761b8aecf989b3877c0486e027"
)
CONFIG_KIND = "vpnconfig"
WIREGUARD_TARGET = "/gluetun/wireguard/wg0.conf"
OPENVPN_TARGET = "/gluetun/custom.conf"
READY_MARKS = ("Initialization Sequence Completed", "wireguard setup is complete")

MANIFEST = ProviderManifest(
    name="vpn",
    title="VPN",
    description="exit through your WireGuard or OpenVPN config",
    version="0.9.0",
    image=GLUETUN_IMAGE,
    auth="none",
    needs_account=True,
    requires=[],
    joins="tunnel",
    notes="one config per exit: kiwi-proxy add NAME --module vpn --config FILE",
)

# gluetun's own lookups, off: kiwi resolves (per exit, with its blocklists) and
# measures. Its health check dials addresses, not names, and a failed check does
# not restart the VPN: none is needed. Measured on the dev VM (2026-11-13), the
# server unreachable for three minutes: WireGuard came back 2 s and OpenVPN (its
# own ping-restart) 14 s after it answered again, by themselves, in the same
# namespace, nothing leaking meanwhile; with restarts on, WireGuard restarted
# every 6 s through the outage and OpenVPN came back later (26 s). The startup
# check failures seen on 2026-11-11 were an MTU too big for the VM's path (now
# fitted). kiwi-proxy (0.18) asks the tunnel itself whether it passes traffic.
QUIET = {
    "DNS_SERVER": "off",
    "DNS_UPSTREAM_RESOLVER_TYPE": "plain",
    "DNS_UPSTREAM_PLAIN_ADDRESSES": "1.1.1.1:53",
    "BLOCK_MALICIOUS": "off",
    "BLOCK_ADS": "off",
    "PUBLICIP_ENABLED": "off",
    "VERSION_INFORMATION": "off",
    "HEALTH_RESTART_VPN": "off",
    "HEALTH_TARGET_ADDRESSES": "1.1.1.1:443,9.9.9.9:443",
}


# ------------------------------------------------------------------ the config
def kind_of(text: str) -> str:
    if re.search(r"(?mi)^\s*\[Interface\]", text):
        return "wireguard"
    if re.search(r"(?m)^\s*remote\s+\S+", text) and re.search(
        r"(?m)^\s*(client|tls-client)\b", text
    ):
        return "openvpn"
    raise ProviderError("not a WireGuard (.conf) or OpenVPN (.ovpn) client config")


def _wg_values(text: str, key: str) -> list[str]:
    out: list[str] = []
    for m in re.finditer(rf"(?mi)^\s*{key}\s*=\s*(.+?)\s*$", text):
        out += [v.strip() for v in m.group(1).split(",") if v.strip()]
    return out


def _full_tunnel(allowed: list[str]) -> bool:
    for net in allowed:
        try:
            n = ipaddress.ip_network(net, strict=False)
        except ValueError:
            continue
        if n.version == 4 and n.prefixlen == 0:
            return True
    return False


def check_config(text: str) -> str:
    """What a config is, in a few words, or a ProviderError saying why it cannot be
    a VPN exit. Nothing is resolved or started."""
    kind = kind_of(text)
    if kind == "wireguard":
        for key in ("PrivateKey", "PublicKey", "Endpoint"):
            if not _wg_values(text, key):
                raise ProviderError(f"the WireGuard config has no {key}")
        allowed = _wg_values(text, "AllowedIPs")
        if not _full_tunnel(allowed):
            reach = ", ".join(allowed) or "nothing"
            raise ProviderError(
                f"this config only reaches {reach}; a VPN exit needs a full tunnel "
                "(AllowedIPs = 0.0.0.0/0)"
            )
        return f"WireGuard · {_wg_values(text, 'Endpoint')[0]}"
    if needs_login(text):
        raise ProviderError(
            "the OpenVPN config asks for a username and password: give them "
            "(--login USER, or the rows under Config in the app)"
        )
    if expired := cert_expired(text):
        raise ProviderError(
            f"the client certificate expired on {expired}; get a fresh config from your VPN"
        )
    remotes = re.findall(r"(?m)^\s*remote\s+\S+", text)
    proto = re.search(r"(?m)^\s*proto\s+(\w+)", text)
    p = proto.group(1).upper().split("-")[0] if proto else "UDP"
    return f"OpenVPN · {len(remotes)} server{'s' if len(remotes) != 1 else ''}, {p}"


def server_of(text: str) -> tuple[str, int] | None:
    """The VPN server a config connects to, for the exit's label: WireGuard's
    Endpoint, or OpenVPN's first remote."""
    if kind_of(text) == "wireguard":
        m = re.match(r"\[?([^\]]+?)\]?:(\d+)$", _wg_values(text, "Endpoint")[0])
        return (m.group(1), int(m.group(2))) if m else None
    m = re.search(r"(?m)^\s*remote\s+(\S+)(?:\s+(\d+))?", text)
    return (m.group(1), int(m.group(2) or 1194)) if m else None


_BARE_LOGIN = re.compile(r"(?m)^\s*auth-user-pass\s*(\S.*)?$")


def needs_login(text: str) -> bool:
    """An OpenVPN config that asks for a username and password it does not carry."""
    if kind_of(text) != "openvpn" or "<auth-user-pass>" in text:
        return False
    return bool(_BARE_LOGIN.search(text))


def with_login(text: str, user: str, password: str) -> str:
    """The config with its login inline (<auth-user-pass>, OpenVPN 2.6), so the
    exit's secret is one whole file. The line asking for it goes."""
    if not user or not password or "\n" in user + password:
        raise ProviderError("a username and a password, one line each")
    kept = [ln for ln in text.splitlines() if not _BARE_LOGIN.match(ln)]
    return "\n".join([*kept, "<auth-user-pass>", user, password, "</auth-user-pass>"]) + "\n"


def cert_expired(text: str, *, now: dt.datetime | None = None) -> str | None:
    """The day an OpenVPN config's own client certificate (<cert>) expired, or None
    while it is valid (or when there is none, or no openssl to read it)."""
    m = re.search(r"(?s)<cert>\s*(.*?)\s*</cert>", text)
    if not m or not shutil.which("openssl"):
        return None
    proc = subprocess.run(  # noqa: S603
        ["openssl", "x509", "-noout", "-enddate"],  # noqa: S607
        input=m.group(1) + "\n",
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    found = re.search(r"notAfter=(.+)", proc.stdout)
    if not found:
        return None
    try:
        end = dt.datetime.strptime(found.group(1).strip(), "%b %d %H:%M:%S %Y %Z")
    except ValueError:
        return None
    end = end.replace(tzinfo=dt.UTC)
    return end.date().isoformat() if end < (now or dt.datetime.now(dt.UTC)) else None


def _resolve(host: str) -> str:
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    try:
        return socket.gethostbyname(host)
    except OSError as exc:
        raise ProviderError(f"cannot resolve the VPN server {host!r}: {exc}") from exc


def prepare(text: str, *, rng: random.Random | None = None) -> tuple[str, str, dict[str, str]]:
    """(kind, the config as gluetun gets it, extra gluetun settings)."""
    kind = kind_of(text)
    extra: dict[str, str] = {}
    if kind == "wireguard":

        def endpoint(m: re.Match[str]) -> str:
            return f"{m.group(1)}{_resolve(m.group(2))}:{m.group(3)}"

        text = re.sub(r"(?mi)^(\s*Endpoint\s*=\s*)([^:\s\[\]]+):(\d+)", endpoint, text)
        if mtu := _wg_values(text, "MTU"):
            extra["WIREGUARD_MTU"] = re.sub(r"\D", "", mtu[0])
        return kind, text, extra
    lines = text.splitlines(keepends=True)
    is_remote = [bool(re.match(r"\s*remote\s+\S+", ln)) for ln in lines]
    remotes = [ln for ln, r in zip(lines, is_remote, strict=True) if r]

    def port_of(ln: str) -> str:
        parts = ln.split()
        return parts[2] if len(parts) > 2 else "1194"

    first = [ln for ln in remotes if port_of(ln) != "53"]
    (rng or random.Random()).shuffle(first)
    ordered = first + [ln for ln in remotes if port_of(ln) == "53"]
    at = is_remote.index(True)
    out = [ln for ln, r in zip(lines[:at], is_remote[:at], strict=True) if not r]
    out += ordered
    out += [ln for ln, r in zip(lines[at:], is_remote[at:], strict=True) if not r]
    return kind, "".join(out), extra


# ------------------------------------------------------------- the path's MTU
# WireGuard wraps each packet in UDP: an IPv4 (20) or IPv6 (40) header, 8 for UDP
# and 32 of its own. A config's MTU is right for the network it was made on; on
# another (the dev VM sits behind a VPN gateway whose path takes 1376 bytes) the
# wrapped packets are too big, get lost, and pages stall while small exchanges
# (handshakes, DNS) still pass. Measured on the VM, 2026-11-13: MTU 1352 there
# failed every download, 1280 none.
WG_OVERHEAD = {4: 60, 6: 80}
_PING_HEADERS = {4: 28, 6: 48}  # IP + ICMP: what ping's -s leaves out
_PING_FLOOR = {4: 576, 6: 1280}
NOTE_LABEL = "kiwi-proxy.note"
NOTE_HELP_LABEL = "kiwi-proxy.note-help"


def _ping_fits(ip: str, size: int) -> tuple[bool, int | None]:
    """Does a `size`-byte packet reach `ip` without being fragmented? And the
    path MTU the kernel names when it learnt a smaller one (after the first of the
    two pings came back as "fragmentation needed")."""
    v = ipaddress.ip_address(ip).version
    if not shutil.which("ping"):
        raise OSError("no ping here")
    # Two pings, 0.2 s apart, one second each to answer, never fragmented.
    args = f"ping -{v} -n -c 2 -i 0.2 -W 1 -M do -s {size - _PING_HEADERS[v]} {ip}".split()
    proc = subprocess.run(  # noqa: S603
        args,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    return proc.returncode == 0, told_mtu(proc.stdout + proc.stderr)


def told_mtu(out: str) -> int | None:
    """The path MTU in ping's words: "Frag needed and DF set (mtu = 1452)" from a
    router, or "local error: message too long, mtu=1376" from the kernel."""
    found = re.search(r"mtu\s*=\s*(\d+)", out)
    return int(found.group(1)) if found else None


def path_mtu(ip: str, want: int, *, fits=None) -> int | None:
    """The largest packet, up to `want`, that reaches `ip` in one piece; None when
    that cannot be told (no ping here, or the server does not answer pings)."""
    fits = fits or _ping_fits
    try:
        v = ipaddress.ip_address(ip).version
        ok, told = fits(ip, want)
        if ok:
            return want
        floor = _PING_FLOOR[v]
        if told and floor <= told < want and fits(ip, told)[0]:
            return told
        if not fits(ip, floor)[0]:
            return None
        lo, hi = floor, want  # lo gets through, hi does not
        while hi - lo > 1:
            mid = (lo + hi) // 2
            lo, hi = (mid, hi) if fits(ip, mid)[0] else (lo, mid)
        return lo
    except (ValueError, OSError, subprocess.SubprocessError):
        return None


def fit_mtu(text: str, *, measure=None) -> tuple[int, int, int] | None:
    """(the MTU to use, the config's, the path's) when a WireGuard config's MTU is
    too big for the path from here to its server. None when it fits, when the
    config names none (gluetun then finds the path's own), or when the path cannot
    be measured (the config's MTU is used as it is)."""
    if kind_of(text) != "wireguard" or not (given := _wg_values(text, "MTU")):
        return None
    digits = re.sub(r"\D", "", given[0])
    server = server_of(text)
    if not digits or not server:
        return None
    try:
        ip = ipaddress.ip_address(server[0])
    except ValueError:
        return None
    mtu, over = int(digits), WG_OVERHEAD[ip.version]
    path = (measure or path_mtu)(str(ip), mtu + over)
    if path is None or path >= mtu + over:
        return None
    return path - over, mtu, path


def mtu_note(fit: tuple[int, int, int]) -> dict[str, str]:
    """What Kiwi Proxy shows on the exit while this tunnel runs: a few words, and
    the why behind its (?)."""
    used, given, path = fit
    return {
        NOTE_LABEL: f"MTU {used}, fitted to the path (config {given})",
        NOTE_HELP_LABEL: (
            f"The config's MTU, {given}, is too big for the way from this computer "
            f"to the VPN server: it takes packets of {path} bytes, and WireGuard adds "
            f"{path - used} to each. Bigger packets got lost, so pages stalled. The "
            f"tunnel uses {used}, the largest that fits; your config stays as it is."
        ),
    }


def _host_port(lease: str, env: dict[str, str]) -> tuple[list[str], dict[str, str]]:
    """An exit's host SOCKS5 port: published on this tunnel (the namespace the
    gateway shares), let in by gluetun's firewall, and labelled so kiwi-proxy
    starts the tunnel again when the port changes."""
    from kiwi_proxy import exits, gateway, paths

    try:
        ex = exits.load(lease)
    except exits.ExitError:
        return [], {}
    if not ex.expose:
        return [], {}
    env["FIREWALL_INPUT_PORTS"] = str(gateway.EXPOSE_PORT)
    return [gateway.expose_publish(ex)], {paths.EXPOSE_LABEL: ex.expose.address}


# ------------------------------------------------------ NetworkManager import
NM = "org.freedesktop.NetworkManager"
OPENVPN_SERVICE = "org.freedesktop.NetworkManager.openvpn"
# NetworkManager's OpenVPN plugin runs openvpn as its own user with its own
# scripts; none of that exists in gluetun.
_NM_ONLY = re.compile(r"^\s*(user|group|script-security|up|down|route-up|ipchange)\b")
_FILE_OPTS = {
    "ca": "ca",
    "cert": "cert",
    "key": "key",
    "tls-auth": "tls-auth",
    "tls-crypt": "tls-crypt",
    "tls-crypt-v2": "tls-crypt-v2",
}


def _run(args: list[str], timeout: int = 20) -> subprocess.CompletedProcess:
    if not shutil.which(args[0]):
        raise ProviderError(f"{args[0]} not found: NetworkManager is needed for this")
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)  # noqa: S603


def parse_nm_list(text: str) -> list[tuple[str, str, str]]:
    """`nmcli -t -e yes -f UUID,TYPE,NAME connection show` -> (uuid, type, name)."""
    out = []
    for line in text.splitlines():
        parts = line.split(":", 2)
        if len(parts) == 3:
            out.append((parts[0], parts[1], parts[2].replace("\\:", ":").replace("\\\\", "\\")))
    return out


def nm_sources() -> list[Lease]:
    """The WireGuard and OpenVPN connections NetworkManager knows here."""
    proc = _run(["nmcli", "-t", "-e", "yes", "-f", "UUID,TYPE,NAME", "connection", "show"])
    found = []
    for uuid, kind, name in parse_nm_list(proc.stdout):
        if kind == "wireguard":
            found.append(Lease(id=uuid, label=name, detail="WireGuard"))
        elif kind == "vpn":
            service = _run(["nmcli", "-g", "vpn.service-type", "connection", "show", uuid]).stdout
            if service.strip() == OPENVPN_SERVICE:
                found.append(Lease(id=uuid, label=name, detail="OpenVPN"))
    return found


def _variant(v):
    return v.get("data") if isinstance(v, dict) and "type" in v else v


def wireguard_from_nm(settings: dict, secrets_: dict) -> str:
    """A wg-quick config from NetworkManager's settings and secrets (as busctl
    --json=short gives them: every value a {"type", "data"} variant)."""
    wg = {k: _variant(v) for k, v in settings.get("wireguard", {}).items()}
    sec = {k: _variant(v) for k, v in secrets_.get("wireguard", {}).items()}
    key = sec.get("private-key")
    if not key:
        raise ProviderError("NetworkManager did not hand over the WireGuard key")
    lines = ["[Interface]", f"PrivateKey = {key}"]
    addrs = []
    for fam in ("ipv4", "ipv6"):
        for a in _variant(settings.get(fam, {}).get("address-data", {"data": []})) or []:
            a = {k: _variant(v) for k, v in a.items()}
            addrs.append(f"{a['address']}/{a['prefix']}")
    if addrs:
        lines.append("Address = " + ", ".join(addrs))
    if wg.get("mtu"):
        lines.append(f"MTU = {wg['mtu']}")
    psk = {}
    for p in sec.get("peers") or []:
        p = {k: _variant(v) for k, v in p.items()}
        if p.get("preshared-key"):
            psk[p.get("public-key")] = p["preshared-key"]
    for p in wg.get("peers") or []:
        p = {k: _variant(v) for k, v in p.items()}
        lines += ["", "[Peer]", f"PublicKey = {p['public-key']}"]
        if p.get("public-key") in psk:
            lines.append(f"PresharedKey = {psk[p['public-key']]}")
        if p.get("allowed-ips"):
            lines.append("AllowedIPs = " + ", ".join(p["allowed-ips"]))
        if p.get("endpoint"):
            lines.append(f"Endpoint = {p['endpoint']}")
        if p.get("persistent-keepalive"):
            lines.append(f"PersistentKeepalive = {p['persistent-keepalive']}")
    return "\n".join(lines) + "\n"


def openvpn_inline(text: str) -> str:
    """An exported .ovpn as one file: the files it names (ca, cert, key, tls-auth)
    inlined, and NetworkManager's own user, group and scripts left out."""
    out = []
    for line in text.splitlines():
        if _NM_ONLY.match(line):
            continue
        m = re.match(
            r"^\s*(ca|cert|key|tls-auth|tls-crypt|tls-crypt-v2)\s+(['\"]?)(.+?)\2(?:\s+(\d))?\s*$",
            line,
        )
        if m and not m.group(3).startswith("["):
            opt, path, direction = m.group(1), m.group(3), m.group(4)
            try:
                body = Path(path).expanduser().read_text().strip()
            except OSError as exc:
                raise ProviderError(f"cannot read the {opt} file {path}: {exc}") from exc
            if direction is not None:
                out.append(f"key-direction {direction}")
            out += [f"<{_FILE_OPTS[opt]}>", body, f"</{_FILE_OPTS[opt]}>"]
            continue
        # NetworkManager quotes every value ('204.13.164.252', 'tcp-client'):
        # plain words for gluetun and for the checks here.
        out.append(re.sub(r"'([^'\s]*)'", r"\1", line))
    return "\n".join(out) + "\n"


def _nm_openvpn_login(uuid: str) -> tuple[str, str]:
    data = _run(["nmcli", "-g", "vpn.data", "connection", "show", uuid]).stdout
    m = re.search(r"(?:^|,)\s*username\s*=\s*([^,]+)", data)
    user = m.group(1).strip() if m else ""
    path = _run(
        [
            "busctl",
            "--json=short",
            "call",
            NM,
            "/org/freedesktop/NetworkManager/Settings",
            f"{NM}.Settings",
            "GetConnectionByUuid",
            "s",
            uuid,
        ]
    )
    if path.returncode != 0:
        return user, ""
    obj = json.loads(path.stdout)["data"][0]
    got = _run(
        [
            "busctl",
            "--json=short",
            "call",
            NM,
            obj,
            f"{NM}.Settings.Connection",
            "GetSecrets",
            "s",
            "vpn",
        ]
    )
    if got.returncode != 0:
        return user, ""
    secrets_ = _variant(json.loads(got.stdout)["data"][0].get("vpn", {}).get("secrets", {})) or {}
    return user, secrets_.get("password", "")


def nm_config(uuid: str) -> str:
    """The config of one NetworkManager connection, ready for check_config."""
    sources = {s.id: s for s in nm_sources()}
    src = sources.get(uuid) or next((s for s in sources.values() if s.label == uuid), None)
    if src is None:
        raise ProviderError(f"NetworkManager has no WireGuard or OpenVPN connection {uuid!r}")
    if src.detail == "OpenVPN":
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "export.ovpn"
            proc = _run(["nmcli", "connection", "export", src.id, str(target)])
            if proc.returncode != 0 or not target.exists():
                raise ProviderError(
                    f"NetworkManager did not export {src.label}: {proc.stderr.strip()}"
                )
            text = openvpn_inline(target.read_text())
        if needs_login(text):
            # Its username and saved password, when NetworkManager hands them over;
            # otherwise the config still asks, and the app or --login does.
            user, password = _nm_openvpn_login(src.id)
            if user and password:
                text = with_login(text, user, password)
        return text
    proc = _run(
        [
            "busctl",
            "--json=short",
            "call",
            NM,
            "/org/freedesktop/NetworkManager/Settings",
            f"{NM}.Settings",
            "GetConnectionByUuid",
            "s",
            src.id,
        ]
    )
    if proc.returncode != 0:
        raise ProviderError(f"NetworkManager: {proc.stderr.strip()}")
    path = json.loads(proc.stdout)["data"][0]
    call = ["busctl", "--json=short", "call", NM, path, f"{NM}.Settings.Connection"]
    settings = _run([*call, "GetSettings"])
    secret = _run([*call, "GetSecrets", "s", "wireguard"])
    if secret.returncode != 0:
        raise ProviderError(
            f"NetworkManager did not hand over {src.label}'s key ({secret.stderr.strip()}); "
            "it does in your desktop session"
        )
    return wireguard_from_nm(
        json.loads(settings.stdout)["data"][0], json.loads(secret.stdout)["data"][0]
    )


def secret_name(lease: str) -> str:
    return f"kf-vpn-{lease[:12]}"


def wireguard_key(text: str) -> tuple[str, frozenset[str]] | None:
    """(the private key, the servers' public keys) of a WireGuard config."""
    if kind_of(text) != "wireguard":
        return None
    keys = _wg_values(text, "PrivateKey")
    return (keys[0], frozenset(_wg_values(text, "PublicKey"))) if keys else None


def _clash(a: tuple[str, frozenset[str]], b: tuple[str, frozenset[str]] | None) -> bool:
    """The same key towards the same server: that server follows whichever tunnel
    spoke last, and both break. The same key on other servers is fine (a provider's
    per-server configs share one key)."""
    return b is not None and a[0] == b[0] and bool(a[1] & b[1])


def _key_in_use(lease: str, key: tuple[str, frozenset[str]]) -> str | None:
    """The name of another VPN exit that is up with this WireGuard key towards the
    same server."""
    from kiwi_proxy import exits, paths

    for c in podman.ps(all_=False, labels={paths.MODULE_LABEL: "vpn", paths.ROLE_LABEL: "tunnel"}):
        other = (c.get("Labels") or {}).get(paths.LEASE_LABEL)
        if not other or other == lease:
            continue
        text = secrets.lookup(other, kind=CONFIG_KIND)
        try:
            if text and _clash(key, wireguard_key(text)):
                return exits.load(other).name
        except (ProviderError, exits.ExitError):
            continue
    return None


class LoginRefused(ProviderError):
    pass


class ServerGone(ProviderError):
    pass


# gluetun's log when an OpenVPN server does not answer (it then waits and tries
# the same one again).
SERVER_GONE = (
    # Before the tunnel is up, an inactivity timeout means the server never
    # answered: over UDP that is how a path that drops it shows (measured on
    # the dev VM, 18 Dec 2026), and another server, or TCP, is tried.
    "Inactivity timeout (--ping-restart)",
    "Exiting due to fatal error",
    "All connections have been connect-retry-max",
    "TLS Error: TLS handshake failed",
    "TLS key negotiation failed",
)


# -------------------------------------------------------------------- provider
class VpnProvider(TunnelProvider):
    manifest = MANIFEST
    # A handshake, and for OpenVPN a TLS exchange, can take a while.
    ready_timeout = 120.0
    log_marker = "[vpn]"

    def check_config(self, text: str) -> str:
        return check_config(text)

    def config_server(self, text: str) -> tuple[str, int] | None:
        return server_of(text)

    def needs_login(self, text: str) -> bool:
        return needs_login(text)

    def with_login(self, text: str, user: str, password: str) -> str:
        return with_login(text, user, password)

    def config_sources(self, ctx) -> list[Lease]:
        """Configs this machine has (NetworkManager's WireGuard and OpenVPN
        connections), and Riseup's free VPN, by location."""
        found = self.free_sources(ctx)
        # No NetworkManager here: Riseup's are still there.
        with contextlib.suppress(OSError, ProviderError, subprocess.SubprocessError):
            found += nm_sources()
        return found

    def free_sources(self, ctx) -> list[Lease]:  # noqa: ARG002
        """Sources that need no account: Riseup VPN, the nearest location first,
        then each one. Without an answer from Riseup, the nearest alone."""
        try:
            svc = riseup.service()
        except riseup.RiseupError:
            return [Lease(id="riseup", label="Riseup VPN (free)", detail="the nearest location")]
        near = riseup.nearest(svc)
        out = [Lease(id="riseup", label="Riseup VPN (free)", detail=f"nearest: {near['name']}")]
        for loc in riseup.locations(svc):
            n = loc["servers"]
            out.append(
                Lease(
                    id=f"riseup:{loc['key']}",
                    label=f"Riseup VPN (free), {loc['name']}",
                    detail=f"{loc['country']} · {n} server{'s' if n != 1 else ''}",
                )
            )
        return out

    def tunnel_due(self, ctx, lease: str | None) -> str | None:  # noqa: ARG002
        """kiwi-proxy 0.31's daily look: a running Riseup exit whose certificate
        ends within a week wants a fresh start (which renews it), before OpenVPN's
        next reconnect would fail."""
        text = secrets.lookup(lease, kind=CONFIG_KIND) if lease else None
        if not text or not riseup.due(text):
            return None
        end = riseup.cert_end(text)
        return f"its Riseup certificate ends {end:%Y-%m-%d}" if end else "its Riseup certificate"

    def source_help(self, ctx, source: str) -> str | None:  # noqa: ARG002
        """The why behind a source's (?): Riseup's is who runs it and what it costs them."""
        return riseup.HELP if _riseup_source(source) is not None else None

    def config_from(self, ctx, source: str) -> str:  # noqa: ARG002
        if (where := _riseup_source(source)) is not None:
            location, proto = _riseup_where(where)
            try:
                return riseup.build(location, proto=proto)
            except riseup.RiseupError as exc:
                raise ProviderError(str(exc)) from exc
        return nm_config(source)

    def tunnel_spec(self, ctx, *, lease=None, country=None):
        text = secrets.lookup(lease, kind=CONFIG_KIND) if lease else None
        if not text:
            raise ProviderError(
                "this VPN exit has no config; add one: "
                "kiwi-proxy add NAME --module vpn --config FILE"
            )
        text = _renewed(lease, text)
        if (key := wireguard_key(text)) and (other := _key_in_use(lease, key)):
            raise ProviderError(
                f"exit {other!r} is up with the same WireGuard key to the same server; "
                "they would take turns and break each other (take it down, or give "
                "this exit a config of its own)"
            )
        kind, prepared, extra = prepare(text)
        note: dict[str, str] = {}
        if kind == "wireguard" and (fit := fit_mtu(prepared)):
            extra["WIREGUARD_MTU"] = str(fit[0])
            prepared = re.sub(r"(?mi)^(\s*MTU\s*=\s*).*$", rf"\g<1>{fit[0]}", prepared)
            note = mtu_note(fit)
        name = secret_name(lease)
        podman.secret_set(name, prepared)
        target = WIREGUARD_TARGET if kind == "wireguard" else OPENVPN_TARGET
        env = {"VPN_SERVICE_PROVIDER": "custom", "VPN_TYPE": kind, **QUIET, **extra}
        if kind == "openvpn":
            env["OPENVPN_CUSTOM_CONFIG"] = OPENVPN_TARGET
        publish, labels = _host_port(lease, env)
        labels.update(note)
        return ContainerSpec(
            name=ctx.container_name(lease),
            image=ctx.image,
            network=ctx.network,
            env=env,
            secrets=[(name, target)],
            devices=["/dev/net/tun"],
            # NET_ADMIN for the tunnel and its firewall; gluetun also chowns and
            # writes its own files and switches users. Measured on the dev VM with
            # WireGuard and OpenVPN. No NET_RAW: on the providers bridge it would
            # let a compromised tunnel ARP-spoof its neighbours.
            cap_drop=["all"],
            cap_add=["NET_ADMIN", "CHOWN", "DAC_OVERRIDE", "FOWNER", "SETUID", "SETGID"],
            security_opt=["no-new-privileges"],
            userns=None,
            tmpfs=["/tmp"],
            publish=publish,
            labels={"kiwi-proxy.module": self.name, "kiwi-proxy.role": "tunnel", **labels},
        )

    def tunnel_ready(self, ctx, container):
        """Up once OpenVPN or WireGuard says so. While waiting, gluetun's log says
        sooner than a timeout when it will not come up: a refused login, or an
        OpenVPN server that does not answer (up() then tries another)."""
        logs = podman.logs(container, tail=200)
        # Case aside: gluetun's releases write "Wireguard", its development build "wireguard".
        if any(mark.lower() in logs.lower() for mark in READY_MARKS):
            return True
        if "AUTH_FAILED" in logs:
            raise LoginRefused(
                "the VPN refused the login (AUTH_FAILED): check the username and password"
            )
        if any(sign in logs for sign in SERVER_GONE):
            raise ServerGone("the VPN server did not answer")
        return False

    def up(self, ctx, *, lease=None, country=None, **kw):
        """An OpenVPN config lists many servers and gluetun connects to the first:
        when that one does not answer, start again with another first (prepare()
        shuffles them), up to three servers."""
        tried = 0
        while True:
            try:
                return super().up(ctx, lease=lease, country=country, **kw)
            except ServerGone as exc:
                tried += 1
                text = secrets.lookup(lease, kind=CONFIG_KIND) if lease else None
                many = text is not None and len(re.findall(r"(?m)^\s*remote\s", text)) > 1
                if not many or tried >= 3:
                    if text and _to_tcp(lease, text):
                        tried = 0  # Riseup over TCP now: its servers, tried again
                        continue
                    raise ProviderError(f"{exc} ({tried} tried)") from exc

    def down(self, ctx, *, lease=None):
        super().down(ctx, lease=lease)
        if lease:
            podman.secret_rm(secret_name(lease))

    def leases(self, ctx):
        return []  # one config per exit, not a list to choose from


def _riseup_source(source: str) -> str | None:
    """'' for Riseup's nearest location, its key for one of them, None for a
    source that is not Riseup's."""
    s = source.strip().lower()
    if s == riseup.SOURCE or s.startswith(riseup.SOURCE + ":"):
        return s[len(riseup.SOURCE) :].lstrip(":")
    return None


def _riseup_where(spec: str) -> tuple[str | None, str]:
    """'paris:tcp' -> ('paris', 'tcp'); 'tcp' -> (None, 'tcp'); '' -> (None, 'udp')."""
    parts = [p for p in spec.split(":") if p]
    proto = parts.pop() if parts and parts[-1] in riseup.PROTOS else "udp"
    return (parts[0] if parts else None), proto


def _to_tcp(lease: str, text: str) -> bool:
    """A Riseup exit whose UDP does not get through (a network that lets only
    TCP out): the same location and certificate over TCP, kept for next time.
    False for anything else, and when that cannot be made."""
    if riseup.location_of(text) is None or riseup.proto_of(text) != "udp":
        return False
    try:
        tcp = riseup.over(text, "tcp")
    except riseup.RiseupError:
        return False
    secrets.store(lease, tcp, kind=CONFIG_KIND)
    return True


def _renewed(lease: str, text: str) -> str:
    """A Riseup config whose certificate ends within a week gets a new one (and
    Riseup's current servers for its location) before the start; stored as the
    exit's config. Riseup not answering: a certificate still valid is used and
    the start goes on; an expired one stops it, saying why."""
    if not riseup.due(text):
        return text
    try:
        fresh = riseup.renew(text)
    except riseup.RiseupError as exc:
        end = riseup.cert_end(text)
        if end is not None and end > dt.datetime.now(dt.UTC):
            return text
        raise ProviderError(
            f"this Riseup exit's certificate has expired and a new one could not be had: {exc}"
        ) from exc
    secrets.store(lease, fresh, kind=CONFIG_KIND)
    return fresh


PROVIDER = VpnProvider()
