"""One Runner under test: its state volume, its keys and the candidate image."""

from __future__ import annotations

import base64
import json
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from acceptance.runtime import wire
from acceptance.runtime.broker import SERVER_NAME, Broker
from acceptance.runtime.containers import Container, Entry, File, Lab, docker
from acceptance.runtime.control_plane import ControlPlane, Tenancy
from acceptance.runtime.disclosure import summary

STATE = "/home/custos/.arx"
INPUTS = "/run/acceptance"
ARTIFACTS = f"{STATE}/artifacts/development"
READY_WITHIN = 60


class RunnerError(RuntimeError):
    """The candidate did not do a step that the scenario depends on."""


@dataclass(frozen=True)
class Lifecycle:
    """One signed lifecycle fact, checked against the Runner's enrolled key."""

    instance: str
    generation: int
    state: str
    outcome: str
    fingerprint: str
    source_sequence: int


@dataclass
class World:
    lab: Lab
    image: str
    image_digest: str
    broker: Broker
    plane: ControlPlane
    ca: bytes
    domain_keys: Mapping[str, str]
    manifest: Mapping[str, Any]
    artifacts: Mapping[str, bytes]
    producer: str


@dataclass
class Runner:
    world: World
    tenant: str
    runner: str
    mode: str = "sandbox"
    state: str = ""
    inputs: str = ""
    recipient: str = ""
    process: Container | None = None
    keys: list[bytes] = field(default_factory=list)
    # What the next container of this Runner is given on top of the usual variables.
    environment: Mapping[str, str] = field(default_factory=dict)
    launched: datetime = datetime.min.replace(tzinfo=UTC)

    @property
    def tenancy(self) -> Tenancy:
        return self.world.plane.tenancy(self.tenant, self.runner)

    # Setup ---------------------------------------------------------------------------

    def new_age_key(self) -> tuple[bytes, str]:
        result = docker(
            "run", "--rm", "--pull", "never", "--network", "none", "--entrypoint", "age-keygen",
            self.world.image,
        )  # fmt: skip
        recipient = next(
            line.split()[-1]
            for line in result.stdout.decode().splitlines()
            if line.startswith("# public key:")
        )
        return result.stdout, recipient

    def prepare(self) -> None:
        lab = self.world.lab
        self.state, self.inputs = lab.volume("state"), lab.volume("inputs")
        identity, self.recipient = self.new_age_key()
        ((_, public),) = self.world.domain_keys.items()
        lab.write(
            self.inputs,
            {
                "age.txt": File(identity),
                "token": File(self.tenancy.enrollment_token.encode()),
                "ca.pem": File(self.world.ca, 0o444),
                "domain.pub": File(base64.b64encode(bytes.fromhex(public)), 0o444),
            },
        )

    def options(self) -> list[str]:
        environment = {
            "SOPS_AGE_KEY_FILE": f"{INPUTS}/age.txt",
            "SOPS_AGE_RECIPIENT": self.recipient,
            "SSL_CERT_FILE": f"{INPUTS}/ca.pem",
            "CUSTOS_RUNTIME_IMAGE_DIGEST": self.world.image_digest,
            "CUSTOS_DEVELOPMENT_PRODUCER_REPOSITORIES": self.world.producer,
            **self.environment,
        }
        return [
            "--read-only", "--tmpfs", "/tmp:mode=1777", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--mount", f"type=volume,src={self.state},dst={STATE}",
            "--mount", f"type=volume,src={self.inputs},dst={INPUTS},readonly",
            *(part for name, value in environment.items() for part in ("-e", f"{name}={value}")),
        ]  # fmt: skip

    def command(self, *arguments: str, timeout: float = 60) -> tuple[int, str]:
        """Run one management command of the candidate to its end."""
        container = Container.start(
            self.world.lab, "command", self.world.image, arguments, options=self.options()
        )
        try:
            status = container.wait(timeout)
            return status, container.logs()
        finally:
            container.remove()

    def must(self, *arguments: str) -> str:
        status, output = self.command(*arguments)
        if status != 0:
            raise RunnerError(f"{' '.join(arguments[:2])} exited {status}: {output[-400:]}")
        return output

    def enroll(self) -> None:
        self.must(
            "enroll", "--token-file", f"{INPUTS}/token", "--backend", self.world.plane.url,
            "--tenant-id", self.tenant, "--runner-id", self.runner,
        )  # fmt: skip
        self.keys.append(self.tenancy.public_key)
        # Written only now, because the image itself has to set up an empty volume.
        # A production state root keeps artifacts here; the Runner accepts no other place.
        self.world.lab.write(
            self.state,
            {
                f"artifacts/development/{path}": File(content, 0o444)
                for path, content in self.world.artifacts.items()
            },
        )

    def rotate_machine_key(self) -> None:
        self.must("credential", "rotate", "--reason", "acceptance")
        self.keys.append(self.tenancy.public_key)

    def transport(self, action: str, mode: str | None = None) -> None:
        self.must(
            "nats-transport", action, "--trading-mode", mode or self.mode,
            "--crucible-url", self.world.plane.url,
            "--nats-url", f"tls://{SERVER_NAME}:4222", "--nats-server-name", SERVER_NAME,
            "--nats-ca", f"{INPUTS}/ca.pem", "--issuer-public-key", self.world.broker.issuer,
            "--authorization-intent-id", str(uuid4()),
        )  # fmt: skip

    def publish_capability(self, commands: Sequence[Mapping[str, Any]]) -> None:
        manifest = wire.bound_manifest(self.world.manifest, commands)
        name = f"manifest-{uuid4()}.json"
        self.world.lab.write(self.inputs, {name: File(wire.canonical(manifest), 0o444)})
        self.must("publish-capability", "--manifest", f"{INPUTS}/{name}")

    def put_credential(self, scope_id: str, scope_digest: str) -> None:
        """Store a credential of random bytes; no venue would accept it."""
        entry = f"vault/{scope_id}.enc"
        if entry in self.files():  # The command never overwrites; an operator deletes first.
            self.world.lab.delete(self.state, entry)
        name = self.world.lab.next_name("vault")
        result = subprocess.run(
            [
                "docker", "run", "-i", "--rm", "--pull", "never", "--name", name,
                "--label", self.world.lab.label, "--network", "none", *self.options(),
                self.world.image, "vault", "put", "--key-id", scope_id,
                "--tenant-id", self.tenant, "--api-key", f"unusable-{uuid4()}",
                "--scope-digest", scope_digest, "--api-secret-stdin",
            ],
            input=f"unusable-{uuid4()}".encode(), capture_output=True, check=False, timeout=60,
        )  # fmt: skip
        if result.returncode != 0:
            raise RunnerError(f"vault put exited {result.returncode}: {result.stderr[-400:]!r}")

    # Daemon --------------------------------------------------------------------------

    def start_arguments(self, *, mode: str | None = None, engine: str = "sandbox-sim") -> list[str]:
        chosen = mode or self.mode
        side = wire.transport_domain(chosen)
        ((key_id, _),) = self.world.domain_keys.items()
        return [
            "start", "--production-state-root", STATE, "--enabled-mode", chosen, "--reconcile",
            "--engine", engine,
            f"--nats-{side}-url", f"tls://{SERVER_NAME}:4222",
            f"--nats-{side}-server-name", SERVER_NAME,
            f"--nats-{side}-ca", f"{INPUTS}/ca.pem",
            f"--nats-{side}-issuer-public-key", self.world.broker.issuer,
            "--crucible-domain-public-key", f"{INPUTS}/domain.pub",
            "--crucible-domain-key-id", key_id,
            # The simulator has no safety boundary, and the Runner's periodic safety
            # check ends the process when a deployment has none. Until that is
            # settled, keep the first check beyond the end of every scenario.
            "--runner-fact-snapshot-interval-secs", "3600",
        ]  # fmt: skip

    def launch(self, arguments: Sequence[str] | None = None) -> Container:
        """Start the daemon without waiting for it to become ready."""
        if self.process is not None:
            self.process.remove()
        self.launched = datetime.now(UTC)
        self.process = Container.start(
            self.world.lab,
            "runner",
            self.world.image,
            arguments or self.start_arguments(),
            options=self.options(),
        )
        return self.process

    def start(self, arguments: Sequence[str] | None = None) -> Container:
        process = self.launch(arguments)
        deadline = time.monotonic() + READY_WITHIN
        while time.monotonic() < deadline:
            if not process.running:
                raise RunnerError(
                    f"the Runner exited before it was ready: {summary(process.logs())}"
                )
            if self._health(process)[0]:
                return process
            time.sleep(0.3)
        raise RunnerError(f"the Runner was not ready in {READY_WITHIN}s: {summary(process.logs())}")

    def _health(self, process: Container) -> tuple[bool, dict[str, Any]]:
        """Whether this process calls itself ready, and what it reports.

        A Runner that was killed leaves its last report on the volume, and the next one
        needs a moment to remove it. Only a report made since the launch counts.
        """
        status, output = process.execute("arx-runner", "health", "--json")
        try:
            report = json.loads(output.strip().splitlines()[-1])
            made = datetime.fromisoformat(report["runtime_metrics"]["collected_at"])
        except (IndexError, KeyError, TypeError, ValueError):
            return False, {}
        return (status == 0, report) if made >= self.launched else (False, {})

    def wait_health(self, expected: Mapping[str, Any]) -> dict[str, Any]:
        """The Runner's own health report, once it holds these values. It may not be ready."""
        deadline = time.monotonic() + READY_WITHIN
        report: dict[str, Any] = {}
        while time.monotonic() < deadline and self.process and self.process.running:
            report = self._health(self.process)[1]
            if {name: report.get(name) for name in expected} == expected:
                return report
            time.sleep(0.3)
        seen = {name: report.get(name) for name in expected}
        raise RunnerError(f"the Runner reported {seen}, expected {dict(expected)}")

    def crash(self) -> None:
        """Kill the process without warning, as a host failure would."""
        if self.process is None:
            raise RunnerError("no Runner to kill")
        self.process.kill()
        self.process.wait(10)

    def stop(self) -> int:
        if self.process is None:
            raise RunnerError("no Runner to stop")
        self.process.kill("TERM")
        return self.process.wait(30)

    # Observation ---------------------------------------------------------------------

    def send(self, subject: str, envelope: bytes, *, timeout: float = 30) -> None:
        """Publish one control message and wait until the Runner has answered it."""
        self.world.broker.publish(subject, envelope)
        self.wait_settled(timeout)

    def wait_settled(self, timeout: float = 30) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.world.broker.settled(self.tenant, self.runner, self.mode):
                return
            time.sleep(0.1)
        logs = summary(self.process.logs()) if self.process else ""
        raise RunnerError(f"the control message was not answered in {timeout:g}s: {logs}")

    def events(self, name: str) -> list[dict[str, str]]:
        """Structured log lines of this process with the given event name."""
        found = []
        for line in (self.process.logs() if self.process else "").splitlines():
            if name not in line:
                continue
            start = line.find("{")
            try:
                found.append(json.loads(line[start:]) if start >= 0 else {"line": line})
            except json.JSONDecodeError:
                found.append({"line": line})
        return found

    def admission_lines(self) -> list[dict[str, Any]]:
        """What this process decided about its runtime admission, in the order it said so."""
        mark = "custos-runtime-admission-v1 "
        lines = (self.process.logs() if self.process else "").splitlines()
        return [json.loads(line.removeprefix(mark)) for line in lines if line.startswith(mark)]

    def batches(self) -> list[dict[str, Any]]:
        subject = f"crucible.runner.fact.v1.{self.tenant}.{self.runner}.{self.mode}"
        found = []
        for name, payload in self.world.broker.facts():
            if name != subject:
                continue
            signer = json.loads(payload)["key_id"]
            key = next((item for item in self.keys if wire.key_id(item) == signer), None)
            if key is None:
                raise RunnerError("a fact is signed by a key this Runner never enrolled")
            found.append(wire.fact_batch(payload, key))
        return found

    def lifecycle(self) -> list[Lifecycle]:
        return [
            Lifecycle(
                fact["deployment_instance_id"], fact["generation"], fact["lifecycle_state"],
                fact["outcome"], fact["command_fingerprint"], fact["seq"],
            )
            for batch in self.batches()
            for fact in batch["facts"]
            if fact["kind"] == "RunnerDeploymentLifecycleFact.v1"
        ]  # fmt: skip

    def wait_event(self, name: str, *, count: int = 1, timeout: float = 30) -> list[dict[str, str]]:
        """The log events of this name, once there are `count` of them or time is up."""
        deadline = time.monotonic() + timeout
        while len(found := self.events(name)) < count and time.monotonic() < deadline:
            time.sleep(0.2)
        return found

    def wait_lifecycle(self, count: int, timeout: float = 20) -> list[Lifecycle]:
        deadline = time.monotonic() + timeout
        while len(found := self.lifecycle()) < count and time.monotonic() < deadline:
            time.sleep(0.2)
        return found

    def files(self) -> dict[str, Entry]:
        return self.world.lab.read(self.state)
