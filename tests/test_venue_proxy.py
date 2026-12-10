"""An operator can send venue traffic through a forward proxy.

Where the venue cannot be reached directly -- a poisoned resolver, a filtered
network, an allow-listed egress address -- the runner sends every venue request
through one proxy the operator names. The proxy address may carry credentials,
so it is read from the environment, never echoed and only logged redacted. A
venue that cannot route through the proxy refuses to deploy rather than
connecting directly behind the operator's back.
"""

from __future__ import annotations

import pytest

from custos.core.venue_proxy import (
    VENUE_PROXY_ENV,
    VenueProxy,
    VenueProxyError,
    require_no_process_proxy,
    venue_proxy_from_environment,
)

SECRET = "hunter2-proxy-secret"


def test_an_http_proxy_is_accepted_and_redacted() -> None:
    proxy = VenueProxy.parse(f"http://alice:{SECRET}@proxy.example:8080")

    assert proxy.url == f"http://alice:{SECRET}@proxy.example:8080"
    assert proxy.redacted == "http://proxy.example:8080"
    assert SECRET not in repr(proxy)
    assert SECRET not in str(proxy)


def test_an_http_proxy_without_a_port_is_accepted() -> None:
    assert VenueProxy.parse("http://proxy.example").redacted == "http://proxy.example"


def test_an_https_proxy_is_refused_because_the_ledger_cannot_speak_tls_to_it() -> None:
    # urllib opens its tunnel with a plaintext CONNECT even to an https:// proxy,
    # so the independent ledger and the key-restriction reading would fail there
    # while the engine's clients went through: refused here, before anything runs.
    with pytest.raises(VenueProxyError, match="http://") as raised:
        VenueProxy.parse(f"https://alice:{SECRET}@proxy.example:8443")

    assert SECRET not in str(raised.value)


@pytest.mark.parametrize(
    "value",
    [
        f"https://alice:{SECRET}@proxy.example:8443",
        f"socks5://alice:{SECRET}@proxy.example:1080",
        f"ftp://alice:{SECRET}@proxy.example",
        f"http://alice:{SECRET}@:8080",
        f"alice:{SECRET}@proxy.example:8080",
        "http://proxy.example:not-a-port",
    ],
)
def test_an_unusable_proxy_is_refused_without_echoing_it(value: str) -> None:
    with pytest.raises(VenueProxyError) as raised:
        VenueProxy.parse(value)

    assert SECRET not in str(raised.value)
    assert value not in str(raised.value)


def test_the_environment_names_the_proxy() -> None:
    proxy = venue_proxy_from_environment({VENUE_PROXY_ENV: "http://proxy.example:3128"})

    assert proxy is not None
    assert proxy.redacted == "http://proxy.example:3128"


@pytest.mark.parametrize("environ", [{}, {VENUE_PROXY_ENV: ""}, {VENUE_PROXY_ENV: "   "}])
def test_no_proxy_is_configured_by_default(environ: dict[str, str]) -> None:
    assert venue_proxy_from_environment(environ) is None


def test_a_general_https_proxy_variable_is_not_a_venue_proxy() -> None:
    # Venue traffic follows only the variable meant for it. A proxy set for the
    # whole machine may not be one the operator wants its exchange keys to cross.
    assert venue_proxy_from_environment({"HTTPS_PROXY": "http://proxy.example:3128"}) is None


@pytest.mark.parametrize(
    "name", ["HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "ALL_PROXY", "all_proxy", "NO_PROXY"]
)
def test_live_refuses_a_process_wide_proxy_variable_by_name_only(name: str) -> None:
    # The engine's clients read these variables and urllib honours NO_PROXY, so
    # live could reach the venue from two egress addresses: one the key's IP
    # restriction names and one it does not.
    environ = {name: f"http://alice:{SECRET}@proxy.example:3128"}

    with pytest.raises(VenueProxyError) as raised:
        require_no_process_proxy(environ)

    assert name.lower() in str(raised.value)
    assert SECRET not in str(raised.value)
    assert "proxy.example" not in str(raised.value)


@pytest.mark.parametrize(
    "environ",
    [{}, {"HTTPS_PROXY": ""}, {VENUE_PROXY_ENV: "http://proxy.example:3128"}, {"PATH": "/bin"}],
)
def test_an_unset_or_empty_process_proxy_is_accepted(environ: dict[str, str]) -> None:
    require_no_process_proxy(environ)
