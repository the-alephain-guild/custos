"""A real NATS server with User-JWT authority, TLS and the control plane's streams."""

from __future__ import annotations

import asyncio
import base64
import ssl
import threading
import time
from collections.abc import Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any

import nats
import nkeys  # type: ignore[import-untyped]
from nats.js.api import AckPolicy, ConsumerConfig, DeliverPolicy, ReplayPolicy
from nats.js.errors import NotFoundError

from acceptance.runtime import wire
from acceptance.runtime.containers import Container, File, Lab
from acceptance.runtime.pki import Authority

SERVER_NAME = "nats.acceptance.internal"
_UNLIMITED = {
    "subs": -1, "data": -1, "payload": -1, "imports": -1, "exports": -1, "wildcards": True,
    "conn": -1, "leaf": -1, "mem_storage": -1, "disk_storage": -1, "streams": -1,
    "consumer": -1, "max_ack_pending": -1,
}  # fmt: skip


class Broker:
    """One operator, one business account and an administrator that owns the streams."""

    def __init__(self, lab: Lab, image: str, authority: Authority) -> None:
        self._lab = lab
        self._authority = authority
        self._operator, _, _ = wire.nkey_pair(nkeys.PREFIX_BYTE_OPERATOR)
        self.account, _, self.issuer = wire.nkey_pair(nkeys.PREFIX_BYTE_ACCOUNT)
        _, _, self._system = wire.nkey_pair(nkeys.PREFIX_BYTE_ACCOUNT)
        self._revoked: dict[str, int] = {}
        self._config = lab.volume("broker-config")
        certificate, key = authority.issue(SERVER_NAME)
        operator = self._operator.public_key.decode("ascii")
        operator_jwt = wire.nats_jwt(
            self._operator,
            operator,
            {"system_account": self._system, "type": "operator", "version": 2},
            issued_at=datetime.now(UTC),
        )
        lab.write(
            self._config,
            {
                "operator.jwt": File(operator_jwt.encode(), 0o644),
                "server.crt": File(certificate, 0o644),
                "server.key": File(key, 0o644),
                "server.conf": File(self._server_config(), 0o644),
            },
        )
        self.container = Container.start(
            lab,
            "broker",
            image,
            ("--config", "/config/server.conf"),
            options=(
                "--network-alias", SERVER_NAME,
                "--mount", f"type=volume,src={self._config},dst=/config,readonly",
            ),
        )  # fmt: skip
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._thread.start()
        self._admin = self._await(self._connect(), 30)
        self._js = self._admin.jetstream()
        for name, subjects in (
            (wire.FACT_STREAM, [wire.FACT_SUBJECTS]),
            (wire.SIGNAL_STREAM, [wire.SIGNAL_SUBJECTS]),
        ):
            self._await(self._js.add_stream(name=name, subjects=subjects))
        for mode in ("sandbox", "live"):
            kinds = ("command", "policy")
            modes = ("sandbox", "testnet") if mode == "sandbox" else ("live",)
            subjects = [f"crucible.runner.{k}.v1.*.*.{m}" for k in kinds for m in modes]
            self._await(self._js.add_stream(name=wire.control_stream(mode), subjects=subjects))

    def _await(self, work: Coroutine[Any, Any, Any], timeout: float = 15) -> Any:
        return asyncio.run_coroutine_threadsafe(work, self._loop).result(timeout)

    def _server_config(self) -> bytes:
        now = datetime.now(UTC)

        def account(subject: str, claims: dict[str, Any]) -> str:
            body = {"limits": _UNLIMITED, **claims, "type": "account", "version": 2}
            return wire.nats_jwt(self._operator, subject, body, issued_at=now)

        revoked = {"revocations": dict(self._revoked)} if self._revoked else {}
        system = {"limits": {**_UNLIMITED, "mem_storage": 0, "disk_storage": 0, "streams": 0,
                             "consumer": 0}}  # fmt: skip
        return (
            'port: 4222\nserver_name: "custos-acceptance"\n'
            'jetstream { store_dir: "/tmp/jetstream" }\n'
            'operator: "/config/operator.jwt"\nresolver: MEMORY\nresolver_preload: {\n'
            f'  {self._system}: "{account(self._system, system)}"\n'
            f'  {self.issuer}: "{account(self.issuer, revoked)}"\n}}\n'
            'tls { cert_file: "/config/server.crt", key_file: "/config/server.key", timeout: 5 }\n'
        ).encode()

    async def _connect(self) -> Any:
        _, seed, public = wire.nkey_pair(nkeys.PREFIX_BYTE_USER)
        now = datetime.now(UTC)
        token = wire.nats_jwt(
            self.account,
            public,
            {"pub": {"allow": [">"]}, "sub": {"allow": [">"]}, "subs": -1, "data": -1,
             "payload": -1, "type": "user", "version": 2},
            issued_at=now,
            expires_at=now + timedelta(hours=12),
        )  # fmt: skip
        return await self.open(token, seed, retry_for=20)

    async def open(self, token: str, seed: bytes, *, retry_for: float = 0) -> Any:
        context = ssl.create_default_context(cadata=self._authority.certificate.decode())
        address = f"tls://{self.container.address}:4222"
        deadline = time.monotonic() + retry_for

        def sign(nonce: str) -> bytes:
            return base64.b64encode(nkeys.from_seed(bytearray(seed)).sign(nonce.encode()))

        async def quiet(_: Exception) -> None:
            return None

        while True:
            try:
                return await nats.connect(
                    [address], tls=context, tls_hostname=SERVER_NAME, error_cb=quiet,
                    user_jwt_cb=lambda: bytearray(token.encode()), signature_cb=sign,
                    allow_reconnect=retry_for > 0, connect_timeout=3,
                )  # fmt: skip
            except Exception:  # noqa: BLE001 - only the wait for the server to listen retries
                if time.monotonic() >= deadline:
                    raise
                await asyncio.sleep(0.2)

    # Runner authority ----------------------------------------------------------------

    def provision(self, tenant: str, runner: str, mode: str) -> None:
        durable = wire.durable_config(tenant, runner, mode)
        self._await(
            self._js.add_consumer(
                durable["stream_name"],
                ConsumerConfig(
                    durable_name=durable["durable_name"],
                    deliver_subject=durable["delivery_subject"],
                    filter_subjects=durable["filter_subjects"],
                    deliver_policy=DeliverPolicy.ALL,
                    ack_policy=AckPolicy.EXPLICIT,
                    replay_policy=ReplayPolicy.INSTANT,
                    max_ack_pending=1,
                    ack_wait=30,
                ),
            )
        )

    def revoke_user(self, user_key: str) -> None:
        """Revoke a user in the account claims and have the server reload them."""
        self._revoked[user_key] = int(time.time())
        self._lab.write(self._config, {"server.conf": File(self._server_config(), 0o644)})
        self.container.kill("HUP")
        time.sleep(0.5)

    # Traffic -------------------------------------------------------------------------

    def publish(self, subject: str, payload: bytes) -> int:
        return int(self._await(self._js.publish(subject, payload)).seq)

    def settled(self, tenant: str, runner: str, mode: str) -> bool:
        """Whether the Runner has answered every control message sent to it."""
        info = self._await(
            self._js.consumer_info(
                wire.control_stream(mode), wire.durable_name(tenant, runner, mode)
            )
        )
        return info.num_pending == 0 and info.num_ack_pending == 0

    def facts(self) -> list[tuple[str, bytes]]:
        """Every message on the fact stream, oldest first."""

        async def read() -> list[tuple[str, bytes]]:
            state = (await self._js.stream_info(wire.FACT_STREAM)).state
            found = []
            for sequence in range(state.first_seq or 1, state.last_seq + 1):
                try:
                    message = await self._js.get_msg(wire.FACT_STREAM, sequence)
                except NotFoundError:
                    continue
                found.append((message.subject, message.data))
            return found

        return self._await(read(), 60)

    def try_as_user(self, token: str, seed: bytes, action: str, subject: str) -> str:
        """What the server says when this user publishes to or subscribes to `subject`."""

        async def attempt() -> str:
            refusals: list[str] = []
            try:
                client = await self.open(token, seed)
            except Exception as error:  # noqa: BLE001 - the refusal itself is the observation
                return f"connection refused: {type(error).__name__}"

            async def record(error: Exception) -> None:
                refusals.append(str(error))

            client._error_cb = record
            try:
                if action == "publish":
                    await client.publish(subject, b"{}")
                else:
                    await client.subscribe(subject)
                await client.flush(timeout=5)
                await asyncio.sleep(0.3)
            finally:
                await client.close()
            return refusals[0] if refusals else "allowed"

        return str(self._await(attempt(), 20))

    def close(self) -> None:
        try:
            self._await(self._admin.close())
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(5)
