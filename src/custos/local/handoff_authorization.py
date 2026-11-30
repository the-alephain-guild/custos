"""Authenticate a protected operator request to drain the local source."""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Callable

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from custos.core.local_runtime_state import RuntimeLease
from custos.core.log import get_logger
from custos.core.runtime_handoff import (
    RuntimeHandoffConflict,
    RuntimeHandoffRequest,
    parse_handoff_request,
)
from custos.local.production_identity import PRODUCTION_POLICY, ProductionIdentity, read_system_file

HANDOFF_REQUEST_FILE = PRODUCTION_POLICY.with_name("handoff-drain.json")
_SIGNING_DOMAIN = b"alephain.custos.local-handoff-drain.v1\x00"
_MAX_ENVELOPE_BYTES = 4096
_log = get_logger("custos.handoff")


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def sign_handoff_request(
    request: RuntimeHandoffRequest, *, operator_id: str, key: Ed25519PrivateKey
) -> bytes:
    body = {
        "schema_version": 1,
        "operator_id": operator_id,
        "request": json.loads(request.canonical_payload()),
    }
    signature = key.sign(_SIGNING_DOMAIN + _canonical(body))
    return _canonical({"body": body, "signature_base64": base64.b64encode(signature).decode()})


def verify_handoff_request(data: bytes, profile: ProductionIdentity) -> RuntimeHandoffRequest:
    if not 0 < len(data) <= _MAX_ENVELOPE_BYTES:
        raise ValueError("handoff envelope size is invalid")
    try:
        envelope = json.loads(data)
        if type(envelope) is not dict or set(envelope) != {"body", "signature_base64"}:
            raise ValueError("handoff envelope fields are invalid")
        if _canonical(envelope) != data:
            raise ValueError("handoff envelope is not canonical")
        body = envelope["body"]
        if (
            type(body) is not dict
            or set(body) != {"operator_id", "request", "schema_version"}
            or type(body["schema_version"]) is not int
            or body["schema_version"] != 1
            or body["operator_id"] != profile.operator_id
        ):
            raise ValueError("handoff envelope authority differs")
        supplied = envelope["signature_base64"]
        signature = base64.b64decode(supplied, validate=True)
        if len(signature) != 64 or base64.b64encode(signature).decode() != supplied:
            raise ValueError("handoff envelope signature is not canonical")
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(profile.operator_public_key))
        key.verify(signature, _SIGNING_DOMAIN + _canonical(body))
        return parse_handoff_request(_canonical(body["request"]).decode())
    except (
        ValueError,
        TypeError,
        AttributeError,
        KeyError,
        binascii.Error,
        InvalidSignature,
        RecursionError,
    ):
        raise ValueError("handoff request could not be verified") from None


class LocalHandoffIngress:
    """Poll the protected inbox while the source owns the native execution lease."""

    def __init__(
        self, profile: ProductionIdentity, lease: RuntimeLease, *, freeze: Callable[[], None]
    ) -> None:
        self._profile = profile
        self._lease = lease
        self._freeze = freeze
        self._rejected_payload: bytes | None = None
        self._read_error: str | None = None

    def __call__(self) -> bool:
        if self._lease.pending_handoff() is not None:
            return True
        try:
            HANDOFF_REQUEST_FILE.lstat()
        except FileNotFoundError:
            return False
        except OSError as error:
            return self._refuse_read(error)
        try:
            payload = read_system_file(HANDOFF_REQUEST_FILE, maximum=_MAX_ENVELOPE_BYTES)
        except (OSError, ValueError) as error:
            return self._refuse_read(error)
        self._read_error = None
        if payload == self._rejected_payload:
            return False
        try:
            request = verify_handoff_request(payload, self._profile)
            request.require_source(self._lease.control_registry_id, self._lease.fence)
        except ValueError as error:
            return self._refuse_payload(payload, error)
        try:
            self._lease.begin_handoff_drain(request, freeze=self._freeze)
        except RuntimeHandoffConflict as error:
            return self._refuse_payload(payload, error)
        return True

    def _refuse_payload(self, payload: bytes, error: ValueError) -> bool:
        self._rejected_payload = payload
        _log.warning("local_handoff_request_refused", error_type=type(error).__name__)
        return False

    def _refuse_read(self, error: OSError | ValueError) -> bool:
        reason = type(error).__name__
        if reason != self._read_error:
            _log.warning("local_handoff_inbox_unavailable", error_type=reason)
            self._read_error = reason
        return False
