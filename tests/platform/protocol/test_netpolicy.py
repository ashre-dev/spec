"""Outbound URL policy (R1-10, R1-11): SSRF defence for vendor callbacks and registry fetches."""

import pytest

from ashre.netpolicy import UnsafeUrl, check_outbound_url, parse_ip_literal


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/cb", "http://127.1/cb", "http://2130706433/cb", "http://0x7f000001/cb", "http://0177.0.0.1/cb",
    "http://[::1]/cb", "http://[::ffff:127.0.0.1]/cb", "http://10.0.0.5/cb", "http://192.168.1.10/cb",
    "http://169.254.169.254/latest/meta-data", "http://0.0.0.0/cb", "http://localhost:8101/v1/payment_intents",
    "http://api.localhost/x", "ftp://example.com/x", "http://user:pw@example.com/x", "http:///nohost",
])
def test_private_loopback_and_malformed_urls_are_refused(url):
    with pytest.raises(UnsafeUrl):
        check_outbound_url(url, resolve=False)


def test_public_ip_literal_is_allowed():
    assert check_outbound_url("https://93.184.216.34/cb") == ["93.184.216.34"]


def test_every_resolved_address_must_be_public():
    good = lambda host, port: ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"]
    mixed = lambda host, port: ["93.184.216.34", "10.1.2.3"]
    assert check_outbound_url("https://shop.example/cb", resolver=good)
    with pytest.raises(UnsafeUrl):
        check_outbound_url("https://rebind.example/cb", resolver=mixed)


def test_resolution_failure_is_refused():
    def boom(host, port):
        raise OSError("nxdomain")
    with pytest.raises(UnsafeUrl):
        check_outbound_url("https://nope.example/cb", resolver=boom)


def test_dev_mode_allows_private_hosts_but_still_checks_shape():
    assert check_outbound_url("http://localhost:8000/api/callbacks/orders", allow_private=True) == []
    assert check_outbound_url("http://console.test/api/callbacks/orders", allow_private=True) == []
    with pytest.raises(UnsafeUrl):
        check_outbound_url("file:///etc/passwd", allow_private=True)


def test_ipv4_shorthand_parsing():
    assert str(parse_ip_literal("127.1")) == "127.0.0.1"
    assert str(parse_ip_literal("0x7f000001")) == "127.0.0.1"
    assert parse_ip_literal("shop.example") is None
