"""Finalized Papertrade proof must cover the stopped run's complete session set."""

import hashlib
import json
from types import SimpleNamespace

import pytest

from custos.core.runtime_authority import PAPERTRADE_CHAIN_ID, PAPERTRADE_EXCHANGE

_WALLET = "0x" + "1" * 40
_OLD = "0x" + "2" * 40
_ROTATED = "0x" + "3" * 40
_TARGET = "0x" + "5" * 40
_BLOCK_HASH = "0x" + "4" * 64
_ZERO = "0x" + "0" * 128


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "registered",
        "address_remaining",
        "wrong_chain",
        "behind",
        "old_block",
        "future_block",
        "bad_hash",
        "exchange_code",
        "manager_implementation",
        "different_manager",
        "bad_expiry",
        "truncated",
        "target_registered",
        "target_missing",
        "target_expired",
        "target_is_old",
    ],
)
def test_finalized_chain_checks_pinned_deployment_and_all_old_sessions(monkeypatch, fault):
    from custos.engines.nautilus import production_handoff_chain as chain

    monkeypatch.setattr(chain, "_code_digest", lambda code: hashlib.sha256(code).hexdigest())
    code = bytes.fromhex("6000")
    code_hash = hashlib.sha256(code).hexdigest()
    for name in ("_PROXY_DIGEST", "_EXCHANGE_DIGEST", "_MANAGER_DIGEST"):
        monkeypatch.setattr(chain, name, code_hash)

    calls = []
    block_ref = {"blockHash": _BLOCK_HASH, "requireCanonical": True}
    target = (
        _OLD
        if fault == "target_is_old"
        else _TARGET
        if fault and fault.startswith("target_")
        else None
    )

    def rpc(requests):
        results = []
        for method, params in requests:
            calls.append((method, params))
            if method == "eth_chainId":
                results.append(hex(PAPERTRADE_CHAIN_ID + (fault == "wrong_chain")))
            elif method == "eth_getBlockByNumber":
                assert params == ["finalized", False]
                results.append(
                    {
                        "number": hex(100 if fault == "behind" else 101),
                        "hash": "0x12" if fault == "bad_hash" else _BLOCK_HASH,
                        "timestamp": hex({"old_block": 985, "future_block": 1005}.get(fault, 1002)),
                    }
                )
            else:
                assert params[-1] == block_ref
                if method == "eth_getCode":
                    changed = fault == "exchange_code" and params[0] == PAPERTRADE_EXCHANGE
                    results.append("0x6001" if changed else "0x6000")
                elif method == "eth_getStorageAt":
                    assert params[1] == chain._IMPLEMENTATION_SLOT
                    implementation = (
                        chain._EXCHANGE_IMPLEMENTATION
                        if params[0] == PAPERTRADE_EXCHANGE or fault == "manager_implementation"
                        else chain._MANAGER_IMPLEMENTATION
                    )
                    results.append("0x" + implementation[2:].rjust(64, "0"))
                else:
                    assert method == "eth_call"
                    call = params[0]
                    if call["to"] == PAPERTRADE_EXCHANGE:
                        assert call["data"] == "0x0b826190"
                        manager = (
                            _WALLET if fault == "different_manager" else chain._SESSION_MANAGER
                        )
                        results.append("0x" + manager[2:].rjust(64, "0"))
                        continue
                    assert call["to"] == chain._SESSION_MANAGER
                    assert call["data"].startswith("0x96ade1f9" + _WALLET[2:].rjust(64, "0"))
                    address = call["data"][-40:]
                    if address == _TARGET[2:]:
                        expiry = {"target_registered": 1200, "target_expired": 1004}.get(fault, 0)
                        results.append("0x" + f"{expiry:064x}" + "0" * 64)
                        continue
                    assert address in (_OLD[2:], _ROTATED[2:])
                    value = {
                        "registered": "0x" + f"{2:064x}" + "0" * 64,
                        "address_remaining": "0x" + "0" * 127 + "1",
                        "bad_expiry": "0x" + f"{2**64:064x}" + "0" * 64,
                        "truncated": _ZERO[:-2],
                    }.get(fault, _ZERO)
                    results.append(value if address == _ROTATED[2:] else _ZERO)
        return results

    monkeypatch.setattr(chain, "_rpc", rpc)
    monkeypatch.setattr(chain.time, "time", lambda: 1004)
    account = SimpleNamespace(
        chain_id=PAPERTRADE_CHAIN_ID, exchange=PAPERTRADE_EXCHANGE, wallet_address=_WALLET
    )
    with_fault = fault not in (None, "registered", "address_remaining", "target_registered")

    def inspect():
        target_options = {"target_session": target} if target is not None else {}
        return chain.observe_old_sessions_on_chain(
            account,
            addresses={_OLD, _ROTATED},
            minimum_block=101,
            minimum_timestamp=1001,
            maximum_age=15,
            **target_options,
        )

    if with_fault:
        with pytest.raises(ValueError, match="handoff"):
            inspect()
        if fault == "target_is_old":
            assert not calls
    else:
        proof = inspect()
        assert proof.finalized_block == 101
        assert proof.finalized_block_hash == _BLOCK_HASH
        assert proof.finalized_timestamp == 1002
        assert proof.old_sessions_absent is (fault in (None, "target_registered"))
        expected_expiry = 1200 if target else None
        assert proof.target_session_expiry == expected_expiry
        manager_calls = [
            params[0]["data"][-40:]
            for method, params in calls
            if method == "eth_call" and params[0]["to"] == chain._SESSION_MANAGER
        ]
        assert manager_calls == [_OLD[2:], _ROTATED[2:]] + ([_TARGET[2:]] if target else [])


@pytest.mark.parametrize("fault", [None, "reorder", "duplicate", "error", "redirect"])
def test_handoff_rpc_requires_complete_correlated_responses(monkeypatch, fault):
    from custos.engines.nautilus import production_handoff_chain as chain

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def geturl(self):
            return "https://example.org" if fault == "redirect" else chain._RPC_URL

        def read(self, limit):
            assert limit > 0
            items = [
                {"jsonrpc": "2.0", "id": 0, "result": "first"},
                {"jsonrpc": "2.0", "id": 1, "result": "second"},
            ]
            if fault == "duplicate":
                items[1]["id"] = 0
            elif fault == "error":
                items[1]["error"] = {"code": -32000}
            elif fault == "reorder":
                items.reverse()
            return json.dumps(items).encode()

    monkeypatch.setattr(chain, "urlopen", lambda request, timeout: Response())
    methods = [("eth_chainId", []), ("eth_getBlockByNumber", ["finalized", False])]
    if fault in (None, "reorder"):
        assert chain._rpc(methods) == ["first", "second"]
    else:
        with pytest.raises(ValueError, match="handoff"):
            chain._rpc(methods)
