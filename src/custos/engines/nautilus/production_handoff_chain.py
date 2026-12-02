"""Read Papertrade session registrations at a canonical finalized block."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from urllib.request import Request, urlopen

from Crypto.Hash import keccak

from custos.core.runtime_authority import PAPERTRADE_CHAIN_ID, RuntimeAccountIdentity

_RPC_URL = "https://rpc.hyperliquid.xyz/evm"
_MAX_RESPONSE_BYTES = 262_144
_SESSION_MANAGER = "0x8326eb8896e358717f10502ec73ce8d28e37b108"
_IMPLEMENTATION_SLOT = "0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc"
_EXCHANGE_IMPLEMENTATION = "0x476bf18161bc5d5ef6b64fa58d2563883eb3fc50"
_MANAGER_IMPLEMENTATION = "0x0a2db5c7614b714fd9ec12b29bff3b4f4c545d82"

# These pins bind the getter interpretation to the inspected deployment.
_PROXY_DIGEST = "93076ef48e1d48172af505f739606cf1fa8425dbf9dbc6bee6743307bd4bd63b"
_EXCHANGE_DIGEST = "f2c6732fe6191707594cf23d264d316a4b40587f511578c77a950c996dd3f5d3"
_MANAGER_DIGEST = "7b210b9342a6f31028a03bcd100725c38dbba0c666310d40d78e60a6f1b34f7f"
_MANAGER_SELECTOR = "0x0b826190"  # sessionKeyManager()
_SESSION_SELECTOR = "0x96ade1f9"  # sessionKeys(address,address)


@dataclass(frozen=True)
class FinalizedSessionObservation:
    finalized_block: int
    finalized_block_hash: str
    finalized_timestamp: int
    old_sessions_absent: bool
    target_session_expiry: int | None = None


def _rpc(requests: list[tuple[str, list[object]]]) -> list[object]:
    payload = [
        {"jsonrpc": "2.0", "id": index, "method": method, "params": parameters}
        for index, (method, parameters) in enumerate(requests)
    ]
    request = Request(
        _RPC_URL,
        data=json.dumps(payload).encode("ascii"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(request, timeout=5) as response:
        if response.geturl() != _RPC_URL:
            raise ValueError("handoff chain RPC redirected")
        body = response.read(_MAX_RESPONSE_BYTES + 1)
    if len(body) > _MAX_RESPONSE_BYTES:
        raise ValueError("handoff chain RPC response exceeded size limit")
    replies = json.loads(body)
    if not isinstance(replies, list) or len(replies) != len(payload):
        raise ValueError("handoff chain RPC returned an incomplete batch")
    by_id = {}
    for reply in replies:
        if not isinstance(reply, dict):
            raise ValueError("handoff chain RPC returned an invalid reply")
        reply_id = reply.get("id")
        if (
            reply.get("jsonrpc") != "2.0"
            or type(reply_id) is not int
            or not 0 <= reply_id < len(payload)
            or reply_id in by_id
            or "error" in reply
            or "result" not in reply
        ):
            raise ValueError("handoff chain RPC returned an uncorrelated or failed reply")
        by_id[reply_id] = reply["result"]
    return [by_id[index] for index in range(len(payload))]


def _hex_bytes(value: object, size: int | None = None) -> bytes:
    if not isinstance(value, str) or not re.fullmatch(r"0x(?:[0-9a-fA-F]{2})*", value):
        raise ValueError("handoff chain returned malformed hex data")
    data = bytes.fromhex(value[2:])
    if size is not None and len(data) != size:
        raise ValueError("handoff chain returned an unexpected ABI size")
    return data


def _quantity(value: object) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"0x(?:0|[1-9a-f][0-9a-f]{0,15})", value):
        raise ValueError("handoff chain returned a malformed quantity")
    return int(value, 16)


def _address_word(address: str) -> str:
    return _hex_bytes(address, 20).hex().rjust(64, "0")


def _code_digest(code: bytes) -> str:
    return keccak.new(data=code, digest_bits=256).hexdigest()


def _check_contract_pins(exchange: str, block_ref: dict[str, object]) -> None:
    deployments = (
        (exchange, _EXCHANGE_IMPLEMENTATION, _EXCHANGE_DIGEST),
        (_SESSION_MANAGER, _MANAGER_IMPLEMENTATION, _MANAGER_DIGEST),
    )
    requests: list[tuple[str, list[object]]] = []
    for proxy, implementation, _ in deployments:
        requests.extend(
            [
                ("eth_getStorageAt", [proxy, _IMPLEMENTATION_SLOT, block_ref]),
                ("eth_getCode", [proxy, block_ref]),
                ("eth_getCode", [implementation, block_ref]),
            ]
        )
    requests.append(("eth_call", [{"to": exchange, "data": _MANAGER_SELECTOR}, block_ref]))
    *runtime, selected_manager = _rpc(requests)
    if _hex_bytes(selected_manager, 32).hex() != _address_word(_SESSION_MANAGER):
        raise ValueError("handoff chain Exchange selected a different session manager")
    for index, (_, implementation, digest) in enumerate(deployments):
        slot, proxy_code, implementation_code = runtime[3 * index : 3 * index + 3]
        if (
            _hex_bytes(slot, 32).hex() != _address_word(implementation)
            or _code_digest(_hex_bytes(proxy_code)) != _PROXY_DIGEST
            or _code_digest(_hex_bytes(implementation_code)) != digest
        ):
            raise ValueError(
                "handoff chain contract identity differs from the inspected deployment"
            )


def observe_old_sessions_on_chain(
    account: RuntimeAccountIdentity,
    *,
    addresses: set[str],
    minimum_block: int,
    minimum_timestamp: int,
    maximum_age: int,
    target_session: str | None = None,
) -> FinalizedSessionObservation:
    if not addresses:
        raise ValueError("handoff chain requires the original session history")
    normalized = {_address_word(address) for address in addresses}
    target = _address_word(target_session) if target_session is not None else None
    if target is not None:
        if target in normalized or int(target, 16) == 0:
            raise ValueError("handoff chain target session must be new and nonzero")
        normalized.add(target)
    chain, head = _rpc([("eth_chainId", []), ("eth_getBlockByNumber", ["finalized", False])])
    if _quantity(chain) != PAPERTRADE_CHAIN_ID or not isinstance(head, dict):
        raise ValueError("handoff chain returned an unexpected finalized deployment")
    block = _quantity(head.get("number"))
    timestamp = _quantity(head.get("timestamp"))
    block_hash = "0x" + _hex_bytes(head.get("hash"), 32).hex()
    if block < minimum_block or timestamp < minimum_timestamp:
        raise ValueError("handoff chain has not finalized the venue observation")
    if not 0 <= time.time() - timestamp <= maximum_age:
        raise ValueError("handoff chain finalized block is not fresh")
    block_ref = {"blockHash": block_hash, "requireCanonical": True}
    _check_contract_pins(account.exchange, block_ref)

    wallet_word = _address_word(account.wallet_address)
    absent = True
    target_expiry = None
    ordered = sorted(normalized)
    for start in range(0, len(ordered), 32):
        chunk = ordered[start : start + 32]
        results = _rpc(
            [
                (
                    "eth_call",
                    [
                        {"to": _SESSION_MANAGER, "data": _SESSION_SELECTOR + wallet_word + address},
                        block_ref,
                    ],
                )
                for address in chunk
            ]
        )
        for address, result in zip(chunk, results, strict=True):
            registration = _hex_bytes(result, 64)
            if any(registration[:24]) or any(registration[32:44]):
                raise ValueError("handoff chain returned an invalid session registration")
            if address == target:
                target_expiry = int.from_bytes(registration[24:32], "big")
            elif any(registration):
                absent = False
    now = time.time()
    if not 0 <= now - timestamp <= maximum_age:
        raise ValueError("handoff chain finalized block expired during observation")
    if target is not None and (target_expiry is None or target_expiry <= now):
        raise ValueError("handoff chain target session is missing or expired")
    return FinalizedSessionObservation(block, block_hash, timestamp, absent, target_expiry)
