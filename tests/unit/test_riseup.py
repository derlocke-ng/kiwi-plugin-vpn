"""Riseup VPN as a source, against recorded answers: the shape of Riseup's API
on 18 Dec 2026, with a throwaway CA and client certificates made here."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import shutil
import ssl
import subprocess

import pytest

pytestmark = pytest.mark.skipif(not shutil.which("openssl"), reason="needs openssl")

EIP = {
    "version": 3,
    "locations": {
        "Amsterdam": {"country_code": "NL", "name": "Amsterdam", "timezone": "+2"},
        "Paris": {"country_code": "FR", "name": "Paris", "timezone": "+2"},
        "New York City": {"country_code": "US", "name": "New York", "timezone": "-4"},
        "Seattle": {"country_code": "US", "name": "Seattle", "timezone": "-7"},
    },
    "gateways": [
        {"host": "vpn02-par.riseup.net", "ip_address": "198.51.100.2", "location": "Paris",
         "capabilities": {"transport": [{"type": "openvpn", "protocols": ["tcp", "udp"], "ports": ["53", "80", "1194"]},
                                        {"type": "obfs4", "protocols": ["tcp"], "ports": ["9443"]}]}},
        {"host": "vpn03-par.riseup.net", "ip_address": "198.51.100.3", "location": "Paris",
         "capabilities": {"transport": [{"type": "openvpn", "protocols": ["tcp", "udp"], "ports": ["53", "80", "1194"]}]}},
        {"host": "vpn04-ams.riseup.net", "ip_address": "198.51.100.4", "location": "Amsterdam",
         "capabilities": {"transport": [{"type": "openvpn", "protocols": ["tcp", "udp"], "ports": ["1194"]}]}},
        {"host": "vpn05-nyc.riseup.net", "ip_address": "198.51.100.5", "location": "New York City",
         "capabilities": {"transport": [{"type": "openvpn", "protocols": ["tcp", "udp"], "ports": ["1194"]}]}},
        {"host": "obfs-sea.riseup.net", "ip_address": "198.51.100.6", "location": "Seattle",
         "capabilities": {"transport": [{"type": "obfs4", "protocols": ["tcp"], "ports": ["9443"]}]}},
    ],
}  # fmt: skip


def _openssl(*args, cwd):
    subprocess.run(["openssl", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture(scope="module")
def pki(tmp_path_factory):
    d = tmp_path_factory.mktemp("pki")
    _openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
             "-nodes", "-keyout", "ca.key", "-out", "ca.crt", "-days", "3650",
             "-subj", "/CN=Test Root CA", cwd=d)  # fmt: skip

    def client(days):
        name = f"c{days}"
        _openssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                 "-keyout", f"{name}.key", "-out", f"{name}.csr", "-subj", "/CN=anon", cwd=d)  # fmt: skip
        _openssl("x509", "-req", "-in", f"{name}.csr", "-CA", "ca.crt", "-CAkey", "ca.key",
                 "-CAcreateserial", "-out", f"{name}.crt", "-days", str(days), cwd=d)  # fmt: skip
        return (d / f"{name}.key").read_text() + (d / f"{name}.crt").read_text()

    ca = (d / "ca.crt").read_text()
    der = ssl.PEM_cert_to_DER_cert(ca)
    return {"ca": ca, "fp": "SHA256: " + hashlib.sha256(der).hexdigest(), "client": client}


@pytest.fixture
def api(module, monkeypatch, pki):
    """Riseup's endpoints, answered from here; `calls` counts what was asked."""
    state = {"calls": [], "cert_days": 28, "down": False, "fp": pki["fp"]}

    def get(url, **_k):
        state["calls"].append(url)
        if state["down"]:
            raise module.riseup.RiseupError("Riseup did not answer (test)")
        if url.endswith("/provider.json"):
            return json.dumps({"ca_cert_fingerprint": state["fp"]}).encode()
        if url.endswith("/ca.crt"):
            return pki["ca"].encode()
        if url.endswith("/eip-service.json"):
            return json.dumps(EIP).encode()
        if url.endswith("/cert"):
            return pki["client"](state["cert_days"]).encode()
        raise AssertionError(url)

    monkeypatch.setattr(module.riseup, "_get", get)
    return state


def test_a_config_for_one_location(module, api):
    text = module.riseup.build("paris")
    assert module.riseup.location_of(text) == "Paris"
    remotes = [ln for ln in text.splitlines() if ln.startswith("remote ")]
    assert len(remotes) == 6 and all("198.51.100.2" in r or "198.51.100.3" in r for r in remotes)
    assert "proto udp" in text and "hand-window 20" in text, "UDP by default"
    assert "<ca>" in text and "<cert>" in text and "<key>" in text
    assert "riseup.net/en/vpn" in text, "the donation page is named in the config"
    # The VPN plugin's own check takes it as a full-tunnel OpenVPN config.
    assert "OpenVPN" in module.check_config(text)


def test_the_nearest_location_by_time_zone_without_a_lookup(module):
    svc = module.riseup.json.loads(json.dumps(EIP))
    assert module.riseup.nearest(svc, offset_hours=1)["id"] == "Paris", "ties: more servers"
    assert module.riseup.nearest(svc, offset_hours=-5)["id"] == "New York City"
    # Seattle offers obfs4 only: not an OpenVPN location here.
    assert "seattle" not in [loc["key"] for loc in module.riseup.locations(svc)]


def test_a_wrong_ca_is_refused(module, api):
    api["fp"] = "SHA256: " + "00" * 32
    with pytest.raises(module.riseup.RiseupError, match="fingerprint"):
        module.riseup.build("paris")


def test_an_unknown_location_names_the_known_ones(module, api):
    with pytest.raises(module.riseup.RiseupError, match="amsterdam, new-york-city, paris"):
        module.riseup.build("berlin")


def test_sources_list_the_nearest_and_each_location(provider, api, ctx):
    found = provider.config_sources(ctx)
    ids = [s.id for s in found if s.id.startswith("riseup")]
    assert ids[0] == "riseup" and set(ids[1:]) == {
        "riseup:amsterdam",
        "riseup:paris",
        "riseup:new-york-city",
    }
    assert provider.source_help(ctx, "riseup:paris") and "donate" in provider.source_help(
        ctx, "riseup"
    )
    assert provider.source_help(ctx, "u-1") is None


def test_adding_from_riseup_asks_for_one_certificate(provider, api, ctx):
    text = provider.config_from(ctx, "riseup:amsterdam")
    assert sum(u.endswith("/cert") for u in api["calls"]) == 1
    assert "198.51.100.4" in text


def test_a_start_renews_a_certificate_with_less_than_a_week(module, api, monkeypatch):
    stored = {}
    monkeypatch.setattr(
        module.secrets, "store", lambda lease, text, kind=None, **k: stored.update({lease: text})
    )
    api["cert_days"] = 3
    old = module.riseup.build("paris")
    assert module.riseup.due(old)
    api["cert_days"] = 28
    api["calls"].clear()
    new = module._renewed("exit-1", old)
    assert new != old and stored["exit-1"] == new and not module.riseup.due(new)
    assert sum(u.endswith("/cert") for u in api["calls"]) == 1


def test_a_fresh_certificate_is_left_alone(module, api):
    text = module.riseup.build("paris")
    api["calls"].clear()
    assert module._renewed("exit-1", text) is text
    assert api["calls"] == [], "no request on an ordinary start"


def test_riseup_down_with_a_valid_certificate_still_starts(module, api):
    api["cert_days"] = 3
    text = module.riseup.build("paris")
    api["down"] = True
    assert module._renewed("exit-1", text) is text


def test_riseup_down_with_an_expired_certificate_says_why(module, api, monkeypatch):
    text = module.riseup.build("paris")
    api["down"] = True
    later = dt.datetime.now(dt.UTC) + dt.timedelta(days=40)
    monkeypatch.setattr(module.riseup, "due", lambda t, now=None: True)
    monkeypatch.setattr(module.riseup, "cert_end", lambda t: later - dt.timedelta(days=12))
    real_dt = module.dt

    class Later(real_dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return later

    monkeypatch.setattr(module.dt, "datetime", Later)
    with pytest.raises(module.ProviderError, match="expired"):
        module._renewed("exit-1", text)
    monkeypatch.setattr(module.dt, "datetime", real_dt.datetime)


def test_an_ordinary_config_is_never_renewed(module, api):
    assert not module.riseup.due("client\nremote 192.0.2.1 1194\n")


# ------------------------------------------------------------ UDP, then TCP
def test_tcp_when_asked(provider, api, ctx):
    text = provider.config_from(ctx, "riseup:paris:tcp")
    assert "proto tcp" in text and "server-poll-timeout 10" in text and "hand-window" not in text
    assert module_proto(provider, ctx, "riseup:tcp") == "tcp"
    assert module_proto(provider, ctx, "riseup") == "udp"


def module_proto(provider, ctx, source):
    import re

    return re.search(r"(?m)^proto (\w+)", provider.config_from(ctx, source)).group(1)


def test_switching_to_tcp_keeps_the_location_and_certificate(module, api):
    udp = module.riseup.build("amsterdam")
    api["calls"].clear()
    tcp = module.riseup.over(udp, "tcp")
    assert "proto tcp" in tcp and module.riseup.location_of(tcp) == "Amsterdam"
    assert module.riseup._block(tcp, "cert") == module.riseup._block(udp, "cert")
    assert not any(u.endswith("/cert") for u in api["calls"]), "no new certificate for it"


def test_a_renewal_keeps_the_protocol(module, api):
    tcp = module.riseup.build("paris", proto="tcp")
    assert "proto tcp" in module.riseup.renew(tcp)


def test_udp_that_does_not_get_through_falls_back_to_tcp(provider, module, api, ctx, monkeypatch):
    store = {"exit-1": module.riseup.build("paris")}
    monkeypatch.setattr(module.secrets, "lookup", lambda lease, kind=None: store.get(lease))
    monkeypatch.setattr(
        module.secrets, "store", lambda lease, text, kind=None, **k: store.update({lease: text})
    )
    tried = []

    def up(self, ctx, *, lease=None, country=None, **kw):
        proto = module.riseup.proto_of(store[lease])
        tried.append(proto)
        if proto == "udp":
            raise module.ServerGone("the VPN server did not answer")
        return "up"

    monkeypatch.setattr(module.TunnelProvider, "up", up)
    assert provider.up(ctx, lease="exit-1") == "up"
    assert tried == ["udp", "udp", "udp", "tcp"]
    assert "proto tcp" in store["exit-1"], "kept for next time"


def test_tcp_that_fails_too_says_so(provider, module, api, ctx, monkeypatch):
    store = {"exit-1": module.riseup.build("paris")}
    monkeypatch.setattr(module.secrets, "lookup", lambda lease, kind=None: store.get(lease))
    monkeypatch.setattr(
        module.secrets, "store", lambda lease, text, kind=None, **k: store.update({lease: text})
    )

    def up(self, ctx, *, lease=None, country=None, **kw):
        raise module.ServerGone("the VPN server did not answer")

    monkeypatch.setattr(module.TunnelProvider, "up", up)
    with pytest.raises(module.ProviderError, match="did not answer"):
        provider.up(ctx, lease="exit-1")


def test_an_ordinary_udp_config_never_turns_into_tcp(module):
    assert not module._to_tcp("exit-1", "client\nproto udp\nremote 192.0.2.1 1194\n")


def test_a_running_riseup_exit_is_due_a_week_before_its_end(
    provider, module, api, ctx, monkeypatch
):
    store = {}
    monkeypatch.setattr(module.secrets, "lookup", lambda lease, kind=None: store.get(lease))
    api["cert_days"] = 3
    store["exit-1"] = module.riseup.build("paris")
    assert "Riseup certificate ends" in provider.tunnel_due(ctx, "exit-1")
    api["cert_days"] = 28
    store["exit-1"] = module.riseup.build("paris")
    assert provider.tunnel_due(ctx, "exit-1") is None
    store["exit-2"] = "client\\nremote 192.0.2.1 1194\\n"
    assert provider.tunnel_due(ctx, "exit-2") is None, "not Riseup: never"
