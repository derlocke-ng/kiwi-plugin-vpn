"""The VPN module: one WireGuard/OpenVPN config per exit, gluetun as a tunnel
the exit's gateway joins (TCP and UDP through the VPN)."""

from __future__ import annotations

import random
import subprocess
from pathlib import Path

import pytest
from kiwi_proxy import podman, secrets
from kiwi_proxy.providers.base import ProviderError, TunnelProvider

WG = """[Interface]
PrivateKey = aGVsbG8gd29ybGQ=
Address = 10.8.0.2/24
DNS = 10.8.0.1
MTU = 1352

[Peer]
PublicKey = d29ybGQgaGVsbG8=
AllowedIPs = 0.0.0.0/0, ::/0
Endpoint = vpn.example.org:51820
PersistentKeepalive = 25
"""
WG_SPLIT = WG.replace("AllowedIPs = 0.0.0.0/0, ::/0", "AllowedIPs = 10.8.0.1/24")
OVPN = """client
dev tun
proto tcp
remote 203.0.113.1 53
remote 203.0.113.2 1194
remote 203.0.113.3 80
remote-random
remote-cert-tls server
<ca>
-----BEGIN CERTIFICATE-----
x
-----END CERTIFICATE-----
</ca>
"""


def test_manifest_is_a_tunnel_the_gateway_joins(manifest, provider):
    assert manifest.name == "vpn" and manifest.joins == "tunnel"
    assert isinstance(provider, TunnelProvider)


def test_a_full_wireguard_tunnel_is_accepted(module):
    assert module.check_config(WG) == "WireGuard · vpn.example.org:51820"


def test_a_config_that_only_reaches_subnets_is_refused(module):
    with pytest.raises(ProviderError, match=r"only reaches 10\.8\.0\.1/24.*full tunnel"):
        module.check_config(WG_SPLIT)


def test_an_openvpn_config_with_its_keys_inside_is_accepted(module):
    assert module.check_config(OVPN) == "OpenVPN · 3 servers, TCP"


def test_an_openvpn_config_asking_for_a_login_takes_it_inline(module):
    asking = OVPN + "auth-user-pass\n"
    assert module.needs_login(asking) and not module.needs_login(OVPN)
    with pytest.raises(ProviderError, match="--login USER"):
        module.check_config(asking)
    whole = module.with_login(asking, "me", "s3cret")
    assert "auth-user-pass\n" not in whole.replace("<auth-user-pass>\n", "")
    assert whole.endswith("<auth-user-pass>\nme\ns3cret\n</auth-user-pass>\n")
    assert not module.needs_login(whole)
    assert module.check_config(whole) == "OpenVPN · 3 servers, TCP"
    with pytest.raises(ProviderError, match="one line each"):
        module.with_login(asking, "me", "")


def test_something_else_is_refused(module):
    with pytest.raises(ProviderError, match="not a WireGuard"):
        module.check_config("hello\n")


def test_wireguard_gets_its_endpoint_resolved_and_its_mtu(module, monkeypatch):
    monkeypatch.setattr(module.socket, "gethostbyname", lambda h: "198.51.100.4")
    kind, text, extra = module.prepare(WG)
    assert kind == "wireguard"
    assert "Endpoint = 198.51.100.4:51820" in text and "vpn.example.org" not in text
    assert extra == {"WIREGUARD_MTU": "1352"}


def test_openvpn_servers_on_port_53_go_last(module):
    _kind, text, extra = module.prepare(OVPN, rng=random.Random(1))
    remotes = [ln.split()[2] for ln in text.splitlines() if ln.startswith("remote ")]
    assert remotes[-1] == "53" and sorted(remotes[:2]) == ["1194", "80"]
    assert text.splitlines()[:3] == ["client", "dev tun", "proto tcp"]  # the rest stays
    assert "<ca>" in text and extra == {}


@pytest.fixture
def stored(monkeypatch):
    kept: dict[str, str] = {}
    monkeypatch.setattr(secrets, "lookup", lambda item, kind="endpoint": kept.get(f"{item}/{kind}"))
    monkeypatch.setattr(podman, "secret_set", lambda name, value: kept.__setitem__(name, value))
    monkeypatch.setattr(podman, "secret_rm", lambda name: kept.pop(name, None))
    return kept


def test_the_tunnel_gets_its_config_as_a_secret_and_stays_quiet(provider, module, ctx, stored):
    stored["exit-1/vpnconfig"] = OVPN
    spec = provider.tunnel_spec(ctx, lease="exit-1")
    assert spec.name == ctx.container_name("exit-1") and spec.network == "kf-providers"
    assert spec.secrets == [("kf-vpn-exit-1", "/gluetun/custom.conf")]
    assert stored["kf-vpn-exit-1"].count("remote ") == 3  # the prepared config
    env = spec.env
    assert env["VPN_SERVICE_PROVIDER"] == "custom" and env["VPN_TYPE"] == "openvpn"
    assert env["OPENVPN_CUSTOM_CONFIG"] == "/gluetun/custom.conf"
    for off in ("DNS_SERVER", "PUBLICIP_ENABLED", "VERSION_INFORMATION", "HEALTH_RESTART_VPN"):
        assert env[off] == "off"
    assert spec.devices == ["/dev/net/tun"] and "NET_ADMIN" in spec.cap_add
    assert spec.cap_drop == ["all"] and "NET_RAW" not in spec.cap_add
    assert {"CHOWN", "SETUID", "SETGID"} <= set(spec.cap_add)  # gluetun chowns, switches users
    assert spec.userns is None  # container-root, for the tun device


def test_wireguard_goes_where_gluetun_reads_it(provider, module, ctx, stored, monkeypatch):
    monkeypatch.setattr(module.socket, "gethostbyname", lambda h: "198.51.100.4")
    stored["exit-2/vpnconfig"] = WG
    spec = provider.tunnel_spec(ctx, lease="exit-2")
    assert spec.secrets == [("kf-vpn-exit-2", "/gluetun/wireguard/wg0.conf")]
    assert spec.env["VPN_TYPE"] == "wireguard" and spec.env["WIREGUARD_MTU"] == "1352"


def _path(limit: int, *, tells: bool = True, answers: bool = True):
    """A fake path to the server that takes packets up to `limit` bytes; the
    kernel names the limit after the first too-big packet when `tells`."""
    seen: list[int] = []

    def fits(ip, size):
        seen.append(size)
        ok = answers and size <= limit
        return ok, (limit if tells and not ok and answers else None)

    return fits, seen


def test_the_path_mtu_comes_from_what_the_kernel_says(module):
    fits, seen = _path(1376)
    assert module.path_mtu("198.51.100.4", 1412, fits=fits) == 1376
    assert seen == [1412, 1376]  # one try, the kernel's answer checked: no search


def test_the_path_mtu_is_searched_when_nobody_says(module):
    fits, seen = _path(1376, tells=False)
    assert module.path_mtu("198.51.100.4", 1412, fits=fits) == 1376
    assert len(seen) < 14


def test_ping_names_the_path_mtu_two_ways(module):
    assert module.told_mtu("From 192.0.0.2 icmp_seq=1 Frag needed and DF set (mtu = 1452)") == 1452
    assert module.told_mtu("ping: local error: message too long, mtu=1376") == 1376
    assert module.told_mtu("ping: sendmsg: Message too long") is None


def test_a_path_that_fits_takes_one_try(module):
    fits, seen = _path(1500)
    assert module.path_mtu("198.51.100.4", 1412, fits=fits) == 1412 and seen == [1412]


def test_a_server_that_does_not_answer_pings_tells_nothing(module):
    fits, _seen = _path(1376, answers=False)
    assert module.path_mtu("198.51.100.4", 1412, fits=fits) is None


def test_a_config_mtu_too_big_for_the_path_is_fitted(module):
    text = WG.replace("vpn.example.org", "198.51.100.4")
    fits, _ = _path(1376)

    def measured(ip, want):
        return module.path_mtu(ip, want, fits=fits)

    assert module.fit_mtu(text, measure=measured) == (1316, 1352, 1376)  # 1376 - 60
    six = text.replace("198.51.100.4:51820", "[2001:db8::4]:51820")
    assert module.fit_mtu(six, measure=measured) == (1296, 1352, 1376)  # IPv6 adds 80
    roomy, _ = _path(1500)
    assert module.fit_mtu(text, measure=lambda ip, w: module.path_mtu(ip, w, fits=roomy)) is None
    no_mtu = "\n".join(ln for ln in text.splitlines() if not ln.startswith("MTU"))
    assert module.fit_mtu(no_mtu, measure=measured) is None  # gluetun finds the path's own


def test_the_tunnel_gets_the_fitted_mtu_and_says_so(provider, module, ctx, stored, monkeypatch):
    monkeypatch.setattr(module.socket, "gethostbyname", lambda h: "198.51.100.4")
    fits, _ = _path(1376)
    monkeypatch.setattr(module, "_ping_fits", fits)
    stored["exit-9/vpnconfig"] = WG
    spec = provider.tunnel_spec(ctx, lease="exit-9")
    assert spec.env["WIREGUARD_MTU"] == "1316"
    assert "MTU = 1316" in stored["kf-vpn-exit-9"]  # what gluetun reads
    assert "MTU = 1352" in stored["exit-9/vpnconfig"]  # the exit's own config stays
    assert spec.labels[module.NOTE_LABEL] == "MTU 1316, fitted to the path (config 1352)"
    assert "packets of 1376 bytes" in spec.labels[module.NOTE_HELP_LABEL]


def test_a_tunnel_whose_mtu_fits_has_no_note(provider, module, ctx, stored, monkeypatch):
    monkeypatch.setattr(module.socket, "gethostbyname", lambda h: "198.51.100.4")
    stored["exit-10/vpnconfig"] = WG
    spec = provider.tunnel_spec(ctx, lease="exit-10")  # the server does not answer pings
    assert spec.env["WIREGUARD_MTU"] == "1352" and module.NOTE_LABEL not in spec.labels


def test_an_exit_without_a_config_says_how_to_give_one(provider, ctx, stored):
    with pytest.raises(ProviderError, match="--config FILE"):
        provider.tunnel_spec(ctx, lease="exit-3")


def test_ready_when_openvpn_or_wireguard_says_so(provider, ctx, monkeypatch):
    for line, ready in (
        ("[openvpn] Initialization Sequence Completed", True),
        ("[vpn] wireguard setup is complete. Note wireguard is a silent protocol", True),
        # gluetun v3.41.3, the pinned release, as it really writes it
        ("INFO [wireguard] Wireguard setup is complete. Note Wireguard is a silent protocol", True),
        ("[openvpn] TLS Error: client->client", False),
    ):
        monkeypatch.setattr(podman, "logs", lambda name, tail=200, line=line: line)
        assert provider.tunnel_ready(ctx, "c") is ready


def test_down_takes_the_config_secret_away(provider, ctx, stored, monkeypatch):
    monkeypatch.setattr(podman, "rm", lambda name, **k: None)
    stored["kf-vpn-exit-1"] = "x"
    provider.down(ctx, lease="exit-1")
    assert "kf-vpn-exit-1" not in stored


def test_a_wireguard_key_up_on_another_exit_is_refused(provider, module, ctx, stored, monkeypatch):
    from kiwi_proxy import exits, paths
    from kiwi_proxy.models import Endpoint

    other = exits.create("home", Endpoint(host="10.89.231.9", port=1080, module="vpn"))
    stored[f"{other.id}/vpnconfig"] = WG
    stored["exit-4/vpnconfig"] = WG  # the same key
    monkeypatch.setattr(
        podman,
        "ps",
        lambda all_=True, labels=None: [{"Labels": {paths.LEASE_LABEL: other.id}}],
    )
    with pytest.raises(
        ProviderError, match="'home' is up with the same WireGuard key to the same server"
    ):
        provider.tunnel_spec(ctx, lease="exit-4")
    # the same key towards another server (a provider's per-server configs): fine
    monkeypatch.setattr(module.socket, "gethostbyname", lambda h: "198.51.100.4")
    stored["exit-4/vpnconfig"] = WG.replace("d29ybGQgaGVsbG8=", "YW5vdGhlciBzZXJ2ZXI=")
    assert provider.tunnel_spec(ctx, lease="exit-4").env["VPN_TYPE"] == "wireguard"
    stored["exit-4/vpnconfig"] = WG.replace("aGVsbG8gd29ybGQ=", "b3RoZXIga2V5")  # its own key
    assert provider.tunnel_spec(ctx, lease="exit-4").env["VPN_TYPE"] == "wireguard"


def test_an_exit_is_labelled_by_its_vpn_server(module):
    assert module.server_of(WG) == ("vpn.example.org", 51820)
    assert module.server_of(OVPN) == ("203.0.113.1", 53)


def test_a_host_socks5_port_is_published_on_the_tunnel(provider, ctx, stored):
    from kiwi_proxy import exits
    from kiwi_proxy.models import Endpoint, Expose

    ex = exits.create("home", Endpoint(host="203.0.113.1", port=1194, module="vpn"))
    ex.expose = Expose(port=1091)
    exits.save(ex)
    stored[f"{ex.id}/vpnconfig"] = OVPN
    spec = provider.tunnel_spec(ctx, lease=ex.id)
    assert spec.publish == ["127.0.0.1:1091:1081/tcp"]
    assert spec.env["FIREWALL_INPUT_PORTS"] == "1081"
    assert spec.labels["kiwi-proxy.expose"] == "127.0.0.1:1091"
    other = exits.create("plain", Endpoint(host="203.0.113.2", port=1194, module="vpn"))
    stored[f"{other.id}/vpnconfig"] = OVPN
    plain = provider.tunnel_spec(ctx, lease=other.id)
    assert plain.publish == [] and "FIREWALL_INPUT_PORTS" not in plain.env


# ------------------------------------------------------ NetworkManager import
def _v(t, d):
    return {"type": t, "data": d}


NM_SETTINGS = {
    "wireguard": {
        "mtu": _v("u", 1412),
        "peers": _v(
            "aa{sv}",
            [
                {
                    "public-key": _v("s", "UGVlcktleQ=="),
                    "endpoint": _v("s", "94.16.108.143:51820"),
                    "allowed-ips": _v("as", ["0.0.0.0/0", "::/0"]),
                    "persistent-keepalive": _v("u", 25),
                }
            ],
        ),
    },
    "ipv4": {
        "address-data": _v("aa{sv}", [{"address": _v("s", "10.8.0.5"), "prefix": _v("u", 24)}])
    },
    "ipv6": {"address-data": _v("aa{sv}", [])},
}
NM_SECRETS = {
    "wireguard": {
        "private-key": _v("s", "UHJpdmF0ZUtleQ=="),
        "peers": _v(
            "aa{sv}", [{"public-key": _v("s", "UGVlcktleQ=="), "preshared-key": _v("s", "UFNL")}]
        ),
    }
}


def test_the_connection_list_keeps_names_with_colons(module):
    text = "u-1:wireguard:home\\: vpn\nu-2:vpn:riseup\nu-3:802-3-ethernet:wired\n"
    assert module.parse_nm_list(text) == [
        ("u-1", "wireguard", "home: vpn"),
        ("u-2", "vpn", "riseup"),
        ("u-3", "802-3-ethernet", "wired"),
    ]


def test_a_wireguard_connection_becomes_a_wg_quick_config(module):
    text = module.wireguard_from_nm(NM_SETTINGS, NM_SECRETS)
    assert module.check_config(text) == "WireGuard · 94.16.108.143:51820"
    for line in (
        "PrivateKey = UHJpdmF0ZUtleQ==",
        "Address = 10.8.0.5/24",
        "MTU = 1412",
        "PublicKey = UGVlcktleQ==",
        "PresharedKey = UFNL",
        "AllowedIPs = 0.0.0.0/0, ::/0",
        "Endpoint = 94.16.108.143:51820",
        "PersistentKeepalive = 25",
    ):
        assert line in text.splitlines(), line


def test_without_the_key_it_says_so(module):
    with pytest.raises(ProviderError, match="did not hand over the WireGuard key"):
        module.wireguard_from_nm(NM_SETTINGS, {"wireguard": {}})


def test_an_exported_openvpn_config_is_made_whole(module, tmp_path):
    (tmp_path / "ca.pem").write_text("-----BEGIN CERTIFICATE-----\nCA\n-----END CERTIFICATE-----\n")
    (tmp_path / "ta.key").write_text("TA\n")
    exported = (
        "client\nremote '203.0.113.1' 1194\nproto 'tcp-client'\nuser nm-openvpn\ngroup nm-openvpn\n"
        f"ca '{tmp_path}/ca.pem'\ntls-auth {tmp_path}/ta.key 1\nscript-security 2\n"
    )
    text = module.openvpn_inline(exported)
    assert "user " not in text and "group " not in text and "script-security" not in text
    assert "<ca>\n-----BEGIN CERTIFICATE-----\nCA\n-----END CERTIFICATE-----\n</ca>" in text
    assert "key-direction 1\n<tls-auth>\nTA\n</tls-auth>" in text
    assert "remote 203.0.113.1 1194" in text  # NetworkManager's quotes gone
    assert module.check_config(text) == "OpenVPN · 1 server, TCP"
    assert module.server_of(text) == ("203.0.113.1", 1194)


def test_the_module_offers_what_networkmanager_has(provider, module, ctx, monkeypatch):
    calls = []

    def run(args, timeout=20):
        calls.append(args)
        if args[:2] == ["nmcli", "-t"]:
            out = (
                "u-1:wireguard:home\nu-2:vpn:riseup\nu-3:vpn:work-pptp\nu-4:802-3-ethernet:wired\n"
            )
        elif args[:3] == ["nmcli", "-g", "vpn.service-type"]:
            out = (
                module.OPENVPN_SERVICE
                if args[-1] == "u-2"
                else "org.freedesktop.NetworkManager.pptp"
            )
        else:
            out = ""
        return subprocess.CompletedProcess(args, 0, stdout=out, stderr="")

    monkeypatch.setattr(module, "_run", run)
    found = provider.config_sources(ctx)
    # Riseup did not answer (no network in tests): its nearest location alone, first.
    assert [(s.id, s.label, s.detail) for s in found] == [
        ("riseup", "Riseup VPN (free)", "the nearest location"),
        ("u-1", "home", "WireGuard"),
        ("u-2", "riseup", "OpenVPN"),
    ]


def test_an_expired_client_certificate_is_named(module, tmp_path):
    import datetime as dt
    import shutil

    if not shutil.which("openssl"):
        pytest.skip("no openssl")
    key, cert = tmp_path / "k.pem", tmp_path / "c.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:prime256v1",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "1",
            "-subj",
            "/CN=kiwi-test",
        ],
        check=True,
        capture_output=True,
    )
    conf = OVPN + f"<cert>\n{cert.read_text()}</cert>\n"
    assert module.cert_expired(conf) is None  # valid today
    later = dt.datetime.now(dt.UTC) + dt.timedelta(days=400)
    tomorrow = (dt.datetime.now(dt.UTC) + dt.timedelta(days=1)).date().isoformat()
    assert module.cert_expired(conf, now=later) == tomorrow  # -days 1: ends a day from now
    assert module.check_config(conf) == "OpenVPN · 3 servers, TCP"


def test_an_openvpn_connection_brings_its_saved_login(module, monkeypatch):
    import json

    exported = "client\nremote '203.0.113.1' 1194\nauth-user-pass\n<ca>\nCA\n</ca>\n"
    secret_ok = {"v": True}

    def run(args, timeout=20):
        out, rc = "", 0
        if args[:2] == ["nmcli", "-t"]:
            out = "u-2:vpn:work\n"
        elif args[:3] == ["nmcli", "-g", "vpn.service-type"]:
            out = module.OPENVPN_SERVICE
        elif args[:2] == ["nmcli", "connection"] and args[2] == "export":
            Path(args[-1]).write_text(exported)
        elif args[:3] == ["nmcli", "-g", "vpn.data"]:
            out = "connection-type = password, remote = 203.0.113.1, username = me"
        elif "GetConnectionByUuid" in args:
            out = json.dumps({"type": "o", "data": ["/org/freedesktop/NetworkManager/Settings/7"]})
        elif "GetSecrets" in args:
            if not secret_ok["v"]:
                return subprocess.CompletedProcess(
                    args, 1, stdout="", stderr="Insufficient privileges"
                )
            out = json.dumps(
                {"data": [{"vpn": {"secrets": {"type": "a{ss}", "data": {"password": "s3cret"}}}}]}
            )
        return subprocess.CompletedProcess(args, rc, stdout=out, stderr="")

    monkeypatch.setattr(module, "_run", run)
    text = module.nm_config("work")
    assert text.endswith("<auth-user-pass>\nme\ns3cret\n</auth-user-pass>\n")
    assert module.check_config(text) == "OpenVPN · 1 server, UDP"
    secret_ok["v"] = False  # no right to the password: the config still asks
    assert module.needs_login(module.nm_config("work"))


@pytest.mark.parametrize(
    ("log", "outcome"),
    [
        ("[openvpn] Initialization Sequence Completed", True),
        ("[openvpn] AUTH: Received control message: AUTH_FAILED", "LoginRefused"),
        (
            "[openvpn] All connections have been connect-retry-max (1) times unsuccessful",
            "ServerGone",
        ),
        ("[openvpn] TLS Error: TLS handshake failed\n...Initialization Sequence Completed", True),
        ("[openvpn] Attempting to establish TCP connection", False),
    ],
)
def test_gluetuns_log_says_up_refused_or_gone(provider, module, ctx, monkeypatch, log, outcome):
    monkeypatch.setattr(podman, "logs", lambda name, tail=200: log)
    if isinstance(outcome, bool):
        assert provider.tunnel_ready(ctx, "c") is outcome
    else:
        with pytest.raises(getattr(module, outcome)):
            provider.tunnel_ready(ctx, "c")


def test_a_server_that_does_not_answer_is_left_for_another(
    provider, module, ctx, stored, monkeypatch
):
    from kiwi_proxy.providers.base import TunnelProvider

    calls = []

    def up(self, ctx, *, lease=None, country=None):
        calls.append(lease)
        if len(calls) < 3:
            raise module.ServerGone("the VPN server did not answer")
        return "up"

    monkeypatch.setattr(TunnelProvider, "up", up)
    stored["e1/vpnconfig"] = OVPN  # three servers
    assert provider.up(ctx, lease="e1") == "up" and len(calls) == 3
    calls.clear()
    monkeypatch.setattr(
        TunnelProvider,
        "up",
        lambda self, ctx, **k: (_ for _ in ()).throw(module.ServerGone("gone")),
    )
    with pytest.raises(ProviderError, match=r"did not answer|gone \(3 tried\)"):
        provider.up(ctx, lease="e1")
    stored["e2/vpnconfig"] = OVPN.replace("remote 203.0.113.2 1194\nremote 203.0.113.3 80\n", "")
    with pytest.raises(ProviderError, match=r"\(1 tried\)"):
        provider.up(ctx, lease="e2")  # one server: nothing else to try


def test_an_inactivity_timeout_before_the_tunnel_is_up_is_a_server_that_did_not_answer(
    provider, ctx, module, monkeypatch
):
    line = "INFO [openvpn] [UNDEF] Inactivity timeout (--ping-restart), restarting"
    monkeypatch.setattr(podman, "logs", lambda name, tail=200: line)
    with pytest.raises(module.ServerGone):
        provider.tunnel_ready(ctx, "c")
