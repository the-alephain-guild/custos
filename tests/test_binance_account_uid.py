"""The account a Binance credential belongs to, read before an engine starts."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.parse

import pytest

from custos.engines.nautilus.binance_account_uid import (
    BinanceAccountUidError,
    BinanceAccountUids,
    specified_account_uid,
)

CREDENTIAL = {"api_key": "key-one", "api_secret": "secret-one"}


def spec(uid="34567890", *, mode="testnet", connector="binance_perpetual"):
    venue = {} if uid is None else {"binance_uid": uid}
    return {
        "trading_mode": mode,
        "connector": connector,
        "nautilus_config": {"venue": venue},
    }


class Opener:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []

    def open(self, request, timeout):
        self.requests.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return io.BytesIO(answer if isinstance(answer, bytes) else json.dumps(answer).encode())


def http_error(status, code):
    return urllib.error.HTTPError(
        "https://example.invalid", status, "refused", {}, io.BytesIO(json.dumps(code).encode())
    )


@pytest.mark.parametrize(
    ("mode", "host"), [("testnet", "demo-api.binance.com"), ("live", "api.binance.com")]
)
async def test_the_account_is_read_once_for_a_key_and_compared_each_time(mode, host):
    opener = Opener({"uid": 34567890, "balances": []})
    uids = BinanceAccountUids(opener=opener, clock_ms=lambda: 1)
    assert uids.known(mode, CREDENTIAL) is None
    await uids.require(spec(mode=mode), CREDENTIAL)
    await uids.require(spec(mode=mode), CREDENTIAL)
    (request,) = opener.requests
    target = urllib.parse.urlsplit(request.full_url)
    assert (target.hostname, target.path) == (host, "/api/v3/account")
    assert request.get_method() == "GET"
    assert CREDENTIAL["api_secret"] not in request.full_url
    assert uids.known(mode, CREDENTIAL) == 34567890
    with pytest.raises(BinanceAccountUidError) as refused:
        await uids.require(spec("34567891", mode=mode), CREDENTIAL)
    assert (refused.value.reason_code, refused.value.violation) == (
        "binance_account_uid_differs",
        True,
    )


async def test_another_key_under_the_same_reference_is_read_again_and_refused():
    opener = Opener({"uid": 34567890}, {"uid": 99})
    uids = BinanceAccountUids(opener=opener)
    await uids.require(spec(), CREDENTIAL)
    with pytest.raises(BinanceAccountUidError, match="uid_differs"):
        await uids.require(spec(), {**CREDENTIAL, "api_key": "key-two"})


@pytest.mark.parametrize(
    "answer",
    [{}, {"uid": "34567890"}, {"uid": 0}, {"uid": True}, {"uid": 2**53}, [], TimeoutError()],
)
async def test_an_account_that_cannot_be_read_is_retried_and_never_assumed(answer):
    opener = Opener(answer, {"uid": 34567890})
    uids = BinanceAccountUids(opener=opener)
    with pytest.raises(BinanceAccountUidError) as unread:
        await uids.require(spec(), CREDENTIAL)
    assert unread.value.violation is False
    assert uids.known("testnet", CREDENTIAL) is None
    await uids.require(spec(), CREDENTIAL)


@pytest.mark.parametrize(
    ("answer", "final"),
    [
        (http_error(401, {"code": -2015, "msg": "ip 203.0.113.9"}), True),
        (http_error(400, {"code": -1021, "msg": "clock"}), False),
        (http_error(429, {}), False),
        (http_error(503, {}), False),
    ],
)
async def test_the_venue_refusing_the_key_is_final_and_its_text_is_not_repeated(answer, final):
    uids = BinanceAccountUids(opener=Opener(answer))
    with pytest.raises(BinanceAccountUidError) as refused:
        await uids.require(spec(), CREDENTIAL)
    assert refused.value.violation is final
    assert "203.0.113.9" not in str(refused.value)


@pytest.mark.parametrize("uid", [None, "", "0", "012", "-1", " 1", "1 ", "12345678901234567", 7])
async def test_a_specification_without_an_exact_account_is_refused_before_any_request(uid):
    opener = Opener()
    with pytest.raises(BinanceAccountUidError, match="uid_unspecified"):
        await BinanceAccountUids(opener=opener).require(spec(uid), CREDENTIAL)
    assert opener.requests == []


def test_the_largest_exact_account_is_the_last_one_a_double_keeps():
    assert specified_account_uid(spec(str(2**53 - 1))) == 2**53 - 1
    with pytest.raises(BinanceAccountUidError):
        specified_account_uid(spec(str(2**53)))


@pytest.mark.parametrize(
    "other", [spec(mode="sandbox"), spec(connector="sodex_perpetual"), spec(connector="okx")]
)
async def test_other_venues_and_sandbox_are_not_asked(other):
    opener = Opener()
    await BinanceAccountUids(opener=opener).require(other, CREDENTIAL)
    assert opener.requests == []


@pytest.mark.parametrize("mode", ["testnet", "live"])
@pytest.mark.parametrize(
    "payload",
    [
        b'{"uid":99,"uid":34567890}',
        b'{"uid":34567890,"balances":[{"free":"1","free":"2"}]}',
        b'{"uid":34567890,"data":Infinity}',
        b'{"code":-2015,"uid":34567890}',
    ],
)
async def test_ambiguous_account_answers_cannot_be_cached(mode, payload):
    opener = Opener(payload, {"uid": 34567890})
    uids = BinanceAccountUids(opener=opener)
    with pytest.raises(BinanceAccountUidError, match="binance_account_uid_unread") as unread:
        await uids.require(spec(mode=mode), CREDENTIAL)
    assert not unread.value.violation
    assert uids.known(mode, CREDENTIAL) is None
    await uids.require(spec(mode=mode), CREDENTIAL)
    assert len(opener.requests) == 2
    assert uids.known(mode, CREDENTIAL) == 34567890
