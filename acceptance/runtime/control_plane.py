"""The HTTPS control plane a Runner talks to, reduced to what acceptance needs.

It authenticates each request the way the owner does, and refuses anything else:
the machine credential, its version, the key it was issued to and the signature
over the exact body. Every request is recorded with the answer it got, so that a
scenario can show both what the Runner asked for and what it was refused.
"""

from __future__ import annotations

import base64
import json
import secrets
import ssl
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from uuid import UUID, uuid4

from acceptance.runtime import wire
from acceptance.runtime.broker import Broker
from acceptance.runtime.pki import Authority

_MAX_BODY = 1_048_576
_CLOCK_SKEW = timedelta(seconds=60)


class Refusal(Exception):
    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


@dataclass
class Transport:
    generation: int = 0
    user_key: str = ""
    token: str = ""
    result: dict[str, Any] | None = None


@dataclass
class Tenancy:
    """What the control plane holds about one Runner."""

    tenant: str
    runner: str
    enrollment_token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    credential_id: str = field(default_factory=lambda: str(uuid4()))
    credential_version: int = 0
    credential: str = ""
    public_key: bytes = b""
    valid_until: str = ""
    transports: dict[str, Transport] = field(default_factory=dict)
    policies: dict[str, tuple[str, bytes]] = field(default_factory=dict)
    materials: dict[str, dict[str, Any]] = field(default_factory=dict)
    capability: dict[str, Any] | None = None


@dataclass(frozen=True)
class Exchange:
    path: str
    runner: str
    status: int
    code: str
    body: dict[str, Any]


class ControlPlane:
    def __init__(self, address: str, authority: Authority, broker: Broker) -> None:
        self._broker = broker
        self._lock = threading.RLock()
        self._tenancies: dict[tuple[str, str], Tenancy] = {}
        self._requests: set[str] = set()
        self.exchanges: list[Exchange] = []
        self.available = True
        certificate, key = authority.issue(address)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        with tempfile.NamedTemporaryFile() as pem:
            pem.write(certificate + key)
            pem.flush()
            context.load_cert_chain(pem.name)
        plane = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                plane._serve(self)

            def log_message(self, format: str, *args: object) -> None:
                return None

        self._server = ThreadingHTTPServer((address, 0), Handler)
        self._server.daemon_threads = True
        self._server.socket = context.wrap_socket(
            self._server.socket, server_side=True, do_handshake_on_connect=False
        )
        self.url = f"https://{address}:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(5)

    def tenancy(self, tenant: str, runner: str) -> Tenancy:
        with self._lock:
            return self._tenancies.setdefault((tenant, runner), Tenancy(tenant, runner))

    def seen(self, path: str, runner: str | None = None) -> list[Exchange]:
        with self._lock:
            return [
                item for item in self.exchanges
                if item.path.endswith(path) and runner in (None, item.runner)
            ]  # fmt: skip

    # Requests ------------------------------------------------------------------------

    def _serve(self, handler: BaseHTTPRequestHandler) -> None:
        runner = str(handler.headers.get("X-Crucible-Runner-Id", ""))
        body: dict[str, Any] = {}
        try:
            length = int(handler.headers.get("Content-Length", "0"))
            if not 0 < length <= _MAX_BODY:
                raise Refusal(413, "body_length")
            raw = handler.rfile.read(length)
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise Refusal(400, "body_shape")
            if not self.available:
                raise Refusal(503, "unavailable")
            route = _ROUTES.get(handler.path)
            if route is None:
                raise Refusal(404, "unknown_path")
            answer = route(self, handler, body, raw)
            status, code = 200, "ok"
        except Refusal as refusal:
            status, code = refusal.status, refusal.code
            answer = {"code": code, "correlation_id": str(uuid4())}
        except (KeyError, TypeError, ValueError) as error:
            status, code = 400, f"malformed: {type(error).__name__}"
            answer = {"code": "malformed", "correlation_id": str(uuid4())}
        runner = runner or str(body.get("runner_id", ""))
        with self._lock:
            self.exchanges.append(Exchange(handler.path, runner, status, code, body))
        payload = json.dumps(answer).encode()
        try:
            handler.send_response(status)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(payload)))
            handler.end_headers()
            handler.wfile.write(payload)
        except OSError:
            return  # The Runner was killed mid-request; that is part of the matrix.

    def _authenticate(
        self, handler: BaseHTTPRequestHandler, body: dict[str, Any], raw: bytes
    ) -> Tenancy:
        headers = {name: str(handler.headers.get(f"X-Crucible-{name}", "")) for name in _HEADERS}
        tenancy = self._tenancies.get((headers["Tenant-Id"], headers["Runner-Id"]))
        if tenancy is None or not tenancy.public_key:
            raise Refusal(401, "unknown_machine")
        if (
            headers["Credential-Id"] != tenancy.credential_id
            or headers["Credential-Version"] != str(tenancy.credential_version)
            or not secrets.compare_digest(headers["Credential"], tenancy.credential)
            or headers["Machine-Key-Id"] != wire.key_id(tenancy.public_key)
        ):
            raise Refusal(401, "credential_not_active")
        if headers["Body-Sha256"] != wire.sha256(raw):
            raise Refusal(401, "body_digest")
        issued = datetime.fromisoformat(headers["Issued-At"].replace("Z", "+00:00"))
        if abs(datetime.now(UTC) - issued) > _CLOCK_SKEW:
            raise Refusal(401, "stale_request")
        message = wire.proof(
            wire.REQUEST,
            {
                "method": "POST",
                "path": handler.path,
                "tenant_id": tenancy.tenant,
                "runner_id": tenancy.runner,
                "credential_id": tenancy.credential_id,
                "credential_version": tenancy.credential_version,
                "machine_key_id": headers["Machine-Key-Id"],
                "request_id": headers["Request-Id"],
                "issued_at": headers["Issued-At"],
                "deployment_instance_id": headers["Deployment-Instance-Id"],
                "deployment_spec_id": headers["Deployment-Spec-Id"],
                "deployment_spec_digest": headers["Deployment-Spec-Digest"],
                "body_sha256": headers["Body-Sha256"],
            },
        )
        signature = base64.b64decode(headers["Machine-Signature"], validate=True)
        if not wire.verify(tenancy.public_key, message, signature):
            raise Refusal(401, "machine_signature")
        with self._lock:
            if headers["Request-Id"] in self._requests:
                raise Refusal(409, "request_replayed")
            self._requests.add(headers["Request-Id"])
        return tenancy

    def _enroll(
        self, handler: BaseHTTPRequestHandler, body: dict[str, Any], raw: bytes
    ) -> dict[str, Any]:
        tenancy = self._tenancies.get((str(body["tenant_id"]), str(body["runner_id"])))
        if tenancy is None:
            raise Refusal(404, "unknown_runner")
        public_key = base64.b64decode(body["public_key_base64"], validate=True)
        message = wire.proof(
            wire.ENROLLMENT,
            {
                "tenant_id": tenancy.tenant,
                "runner_id": tenancy.runner,
                "challenge_nonce": body["challenge_nonce"],
                "machine_key_id": wire.key_id(public_key),
                "public_key_sha256": wire.sha256(public_key),
                "enrollment_token_sha256": wire.sha256(tenancy.enrollment_token.encode()),
            },
        )
        proof = base64.b64decode(body["proof_signature_base64"], validate=True)
        if not wire.verify(public_key, message, proof):
            raise Refusal(401, "enrollment_proof")
        with self._lock:
            if tenancy.credential_version:
                raise Refusal(409, "already_enrolled")
            self._issue(tenancy, public_key)
        return {**self._credential(tenancy), "enrolled_at": wire.timestamp(datetime.now(UTC))}

    def _issue(self, tenancy: Tenancy, public_key: bytes) -> None:
        tenancy.credential_version += 1
        tenancy.credential = f"rkc1.{secrets.token_urlsafe(32)}"
        tenancy.public_key = public_key
        expiry = datetime.now(UTC).replace(microsecond=0) + timedelta(days=1)
        tenancy.valid_until = wire.timestamp(expiry)

    @staticmethod
    def _credential(tenancy: Tenancy) -> dict[str, Any]:
        return {
            "tenant_id": tenancy.tenant,
            "runner_id": tenancy.runner,
            "credential_id": tenancy.credential_id,
            "credential_version": tenancy.credential_version,
            "machine_key_id": wire.key_id(tenancy.public_key),
            "credential_valid_until": tenancy.valid_until,
            "long_term_credential": tenancy.credential,
            "state": "active",
        }

    def _verify(
        self, handler: BaseHTTPRequestHandler, body: dict[str, Any], raw: bytes
    ) -> dict[str, Any]:
        document = self._credential(self._authenticate(handler, body, raw))
        del document["long_term_credential"]
        return document

    def _rotate(
        self, handler: BaseHTTPRequestHandler, body: dict[str, Any], raw: bytes
    ) -> dict[str, Any]:
        tenancy = self._authenticate(handler, body, raw)
        public_key = base64.b64decode(body["new_public_key_base64"], validate=True)
        message = wire.proof(
            wire.ROTATION,
            {
                "tenant_id": tenancy.tenant,
                "runner_id": tenancy.runner,
                "credential_id": tenancy.credential_id,
                "credential_version": tenancy.credential_version,
                "challenge_nonce": body["challenge_nonce"],
                "correlation_id": body["correlation_id"],
                "new_machine_key_id": wire.key_id(public_key),
                "new_public_key_sha256": wire.sha256(public_key),
                "reason_sha256": wire.sha256(str(body["reason"]).encode()),
            },
        )
        proof = base64.b64decode(body["proof_signature_base64"], validate=True)
        if not wire.verify(tenancy.public_key, message, proof):
            raise Refusal(401, "rotation_proof")
        with self._lock:
            self._issue(tenancy, public_key)
        return self._credential(tenancy)

    def _capability(
        self, handler: BaseHTTPRequestHandler, body: dict[str, Any], raw: bytes
    ) -> dict[str, Any]:
        tenancy = self._authenticate(handler, body, raw)
        manifest = body["capability_manifest"]
        digest = wire.digest(manifest)
        public = wire.sha256(tenancy.public_key)
        message = wire.proof(
            wire.CAPABILITY,
            {
                "tenant_id": tenancy.tenant,
                "runner_id": tenancy.runner,
                "capability_version_id": body["capability_version_id"],
                "capability_version": body["capability_version"],
                "manifest_digest": digest,
                "key_id": wire.key_id(tenancy.public_key),
                "algorithm": "ed25519",
                "public_key_sha256": public,
                "idempotency_key": handler.headers["X-Crucible-Request-Id"],
            },
        )
        proof = base64.b64decode(body["proof_signature_base64"], validate=True)
        if body["manifest_digest"] != digest or not wire.verify(tenancy.public_key, message, proof):
            raise Refusal(401, "capability_proof")
        tenancy.capability = body
        return {
            "runner_id": tenancy.runner,
            "capability_version_id": body["capability_version_id"],
            "capability_version": body["capability_version"],
            "manifest_digest": digest,
            "key_id": wire.key_id(tenancy.public_key),
            "key_version": 1,
            "public_key_digest": public,
            "valid_from": wire.timestamp(datetime.now(UTC)),
            "key_authority_digest": wire.sha256(tenancy.public_key + b"authority"),
            "proof_digest": wire.sha256(proof),
            "binding_status": "validated",
            "binding_evidence_digest": wire.binding_evidence_digest(
                tenancy.tenant, tenancy.runner, manifest
            ),
            "restart_required": True,
        }

    def _policy(
        self, handler: BaseHTTPRequestHandler, body: dict[str, Any], raw: bytes
    ) -> dict[str, Any]:
        tenancy = self._authenticate(handler, body, raw)
        mode = str(body["trading_mode"])
        if mode not in tenancy.policies:
            raise Refusal(404, "no_current_policy")
        subject, envelope = tenancy.policies[mode]
        return {
            "schema_version": 1,
            "tenant_id": tenancy.tenant,
            "runner_id": tenancy.runner,
            "trading_mode": mode,
            "exact_subject": subject,
            "signed_envelope_base64url": wire.b64url(envelope),
        }

    def _material(
        self, handler: BaseHTTPRequestHandler, body: dict[str, Any], raw: bytes
    ) -> dict[str, Any]:
        tenancy = self._authenticate(handler, body, raw)
        material = tenancy.materials.get(str(body["command_fingerprint"]))
        if material is None:
            raise Refusal(404, "no_material")
        return material

    def _transport_begin(
        self, handler: BaseHTTPRequestHandler, body: dict[str, Any], raw: bytes
    ) -> dict[str, Any]:
        tenancy = self._authenticate(handler, body, raw)
        mode, kind, user = (
            str(body["trading_mode"]),
            str(body["operation_kind"]),
            str(body["user_public_key"]),
        )
        transport = tenancy.transports.setdefault(mode, Transport())
        expected = body["expected_active_generation"]
        fields = (
            "tenant_id", "runner_id", "credential_id", "credential_version",
            "machine_request_id", "authorization_intent_id", "operation_id", "trading_mode",
            "operation_kind", "expected_active_generation", "user_public_key",
        )  # fmt: skip
        message = wire.proof(
            wire.NATS_KEY, {name: "-" if body[name] is None else body[name] for name in fields}
        )
        signature = base64.b64decode(body["user_key_possession_signature_base64"], validate=True)
        if not wire.verify_user_key(user, message, signature):
            raise Refusal(401, "user_key_possession")
        if kind not in {"issue", "rotate"} or (expected or 0) != transport.generation:
            raise Refusal(409, "transport_generation")
        fingerprint = wire.digest({k: body[k] for k in fields if k != "machine_request_id"})
        now = datetime.now(UTC).replace(microsecond=0)
        previous, transport.generation = transport.user_key, transport.generation + 1
        authority = wire.transport_authority(
            self._broker.account,
            tenant=tenancy.tenant,
            runner=tenancy.runner,
            mode=mode,
            generation=transport.generation,
            user_key=user,
            operation_id=str(UUID(str(body["operation_id"]))),
            issued_at=now - timedelta(seconds=1),
            expires_at=now + timedelta(hours=12),
        )
        if previous:
            self._broker.revoke_user(previous)
        else:
            self._broker.provision(tenancy.tenant, tenancy.runner, mode)
        transport.user_key, transport.token = user, authority["user_jwt"]
        transport.result = {
            "schema_version": 1,
            "operation_id": body["operation_id"],
            "trading_mode": mode,
            "operation_kind": kind,
            "target_generation": transport.generation,
            "phase": "pending_readback",
            "outcome": "succeeded",
            "request_fingerprint": fingerprint,
            "authority": authority,
            "revocation_receipt_digest": wire.sha256(previous.encode()) if previous else None,
        }
        return {
            "operation_id": body["operation_id"],
            "target_generation": transport.generation,
            "request_fingerprint": fingerprint,
            "phase": "pending_signing",
            "replayed": False,
        }

    def _transport_result(
        self, handler: BaseHTTPRequestHandler, body: dict[str, Any], raw: bytes
    ) -> dict[str, Any]:
        tenancy = self._authenticate(handler, body, raw)
        for transport in tenancy.transports.values():
            if transport.result and transport.result["operation_id"] == body["operation_id"]:
                return transport.result
        raise Refusal(404, "unknown_operation")

    def wait_for(
        self, path: str, runner: str, *, after: int = 0, timeout: float = 30
    ) -> list[Exchange]:
        deadline = time.monotonic() + timeout
        while len(found := self.seen(path, runner)) <= after and time.monotonic() < deadline:
            time.sleep(0.1)
        return found[after:]


_HEADERS = (
    "Credential", "Tenant-Id", "Runner-Id", "Credential-Id", "Credential-Version",
    "Machine-Key-Id", "Request-Id", "Issued-At", "Deployment-Instance-Id",
    "Deployment-Spec-Id", "Deployment-Spec-Digest", "Body-Sha256", "Machine-Signature",
)  # fmt: skip
_Route = Callable[[ControlPlane, BaseHTTPRequestHandler, dict[str, Any], bytes], dict[str, Any]]
_ROUTES: dict[str, _Route] = {
    "/api/v1/runner-enrollments": ControlPlane._enroll,
    "/api/v1/runner-credentials/verify": ControlPlane._verify,
    "/api/v1/runner-credentials/rotate": ControlPlane._rotate,
    "/api/v1/runner/capability-publications": ControlPlane._capability,
    "/api/v1/runner-safety-policy/resolve": ControlPlane._policy,
    "/api/v1/runner-material/resolve": ControlPlane._material,
    "/api/v1/runner-nats/transport-operations": ControlPlane._transport_begin,
    "/api/v1/runner-nats/transport-operation-results": ControlPlane._transport_result,
}
