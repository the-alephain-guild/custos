"""The scenario matrix: what is done to the candidate and what must come back.

Each group builds its own network, broker and control plane, so no scenario can
lean on what another one left behind. A scenario passes only by reaching its end;
anything raised on the way is its failure.
"""

from __future__ import annotations

import base64
import json
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from acceptance.runtime import wire
from acceptance.runtime.broker import Broker
from acceptance.runtime.containers import RUNNER_UID, Container, File, Lab, docker
from acceptance.runtime.control_plane import ControlPlane
from acceptance.runtime.disclosure import Curtain, brief
from acceptance.runtime.fixtures import Case, FixtureSet
from acceptance.runtime.pki import Authority
from acceptance.runtime.runner import ARTIFACTS, INPUTS, STATE, Lifecycle, Runner, World

# Give a wrong extra message or a wrong restart the time to show itself.
SETTLE = 1.5


class ScenarioFailed(AssertionError):
    """The candidate did something other than what the scenario requires."""


def require(condition: object, message: str) -> None:
    if not condition:
        raise ScenarioFailed(message)


@dataclass(frozen=True)
class Subject:
    """The candidate and the inputs, the same for every group."""

    image: str
    index_digest: str
    source_revision: str
    broker_image: str
    fixtures: FixtureSet
    curtain: Curtain
    manifest: Mapping[str, Any]
    platform: str
    observations: dict[str, list[str]] = field(default_factory=dict)
    capabilities: list[dict[str, Any]] = field(default_factory=list)

    def note(self, scenario: str, text: str) -> None:
        self.observations.setdefault(scenario, []).append(text)


@dataclass
class Bench:
    subject: Subject
    world: World

    @property
    def fixtures(self) -> FixtureSet:
        return self.subject.fixtures

    def material(self, case: Case) -> dict[str, Any]:
        snapshot = case.command["deployment_spec"]["artifact_source"]["snapshot"]
        path = f"{ARTIFACTS}/sha256/{snapshot['source_sha256']}"
        return wire.development_material(case.subject, case.envelope, path)

    def runner(self, start: str = "start", policy: str = "policy") -> Runner:
        """A Runner with every authority it needs, not started yet."""
        case, limits = self.fixtures[start], self.fixtures[policy]
        command = case.command
        runner = Runner(self.world, command["tenant_id"], command["runner_id"])
        runner.prepare()
        runner.enroll()
        runner.transport("enroll")
        runner.publish_capability([command])
        self.subject.capabilities.append((runner.tenancy.capability or {})["capability_manifest"])
        scope = command["deployment_spec"]["credential_scope"]
        runner.put_credential(scope["scope_id"], scope["scope_digest"])
        runner.tenancy.policies["sandbox"] = (limits.subject, limits.envelope)
        runner.tenancy.materials[case.fingerprint] = self.material(case)
        return runner

    def applied(self, runner: Runner, start: str = "start") -> Lifecycle:
        case = self.fixtures[start]
        runner.send(case.subject, case.envelope)
        facts = runner.wait_lifecycle(1)
        require(len(facts) == 1, f"expected one lifecycle fact, found {len(facts)}")
        fact = facts[0]
        require(
            (fact.outcome, fact.state, fact.generation) == ("applied", "running", 1),
            f"the first command was answered {fact.outcome}/{fact.state}/{fact.generation}",
        )
        require(fact.fingerprint == case.fingerprint, "the fact names another command")
        require(
            fact.instance == case.command["deployment_instance_id"],
            "the fact names another instance",
        )
        return fact


@contextmanager
def bench(subject: Subject) -> Iterator[Bench]:
    lab = Lab(f"custos-acceptance-{uuid4().hex[:12]}", subject.broker_image)
    broker: Broker | None = None
    plane: ControlPlane | None = None
    try:
        authority = Authority()
        broker = Broker(lab, subject.broker_image, authority)
        plane = ControlPlane(lab.gateway, authority, broker)
        yield Bench(
            subject,
            World(
                lab=lab,
                image=subject.image,
                image_digest=subject.index_digest,
                broker=broker,
                plane=plane,
                ca=authority.certificate,
                domain_keys=subject.fixtures.test_public_keys,
                manifest=subject.manifest,
                artifacts=subject.fixtures.artifacts,
                producer=subject.fixtures.producer,
            ),
        )
    finally:
        if plane is not None:
            plane.close()
        if broker is not None:
            broker.close()
        lab.close()


def last_result(runner: Runner) -> dict[str, str]:
    results = runner.events("runner_command_processed")
    require(results, "the Runner logged no command result")
    return results[-1]


def deployed(runner: Runner) -> int:
    return len(runner.events("sandbox_simulation_engine_deployed"))


# Scenarios ------------------------------------------------------------------------------


def image_and_files(b: Bench, note: Callable[[str, str], None]) -> Iterator[str]:
    runner = b.runner()
    process = runner.start()
    b.applied(runner)
    details = process.inspect()
    require(details["HostConfig"]["ReadonlyRootfs"], "the root filesystem was writable")
    status, uid = process.execute("id", "-u")
    require(status == 0 and uid.strip() == str(RUNNER_UID), f"the Runner runs as uid {uid!r}")
    status, revision = process.execute("cat", "/usr/local/share/custos/source-revision")
    require(
        status == 0 and revision.strip() == b.subject.source_revision,
        "the image's source revision differs from the candidate's",
    )
    changed = [
        line
        for line in docker("diff", process.name).stdout.decode().splitlines()
        if not line.endswith((" /tmp", f" {INPUTS}", " /run")) and STATE not in line
        and line not in {"C /home", "C /home/custos"}
    ]  # fmt: skip
    require(not changed, f"the Runner changed its image: {changed[:5]}")
    files = runner.files()
    owners = {entry.uid for entry in files.values()}
    require(owners == {RUNNER_UID}, f"the state volume has files of uid {sorted(owners)}")
    note("image-user-and-volume", f"uid {RUNNER_UID} owns all {len(files)} paths of the volume")
    yield "image-user-and-volume"

    secret_files = [path for path in files if path.endswith(".enc")]
    require(len(secret_files) == 3, f"expected three encrypted files, found {secret_files}")
    for path in secret_files:
        entry = files[path]
        require(entry.mode & 0o077 == 0, f"{path} is readable by others ({entry.mode:o})")
        require(b'"sops"' in entry.content, f"{path} is not a sops envelope")
    exposed = [
        path
        for path, entry in files.items()
        if entry.kind == "file"
        and any(
            marker in entry.content
            for marker in (runner.tenancy.credential.encode(), b"rkc1.", b"unusable-")
        )
    ]
    require(not exposed, f"a secret is stored in plain text in {exposed}")
    require("rkc1." not in process.logs(), "the machine credential was logged")
    note("state-files-private", "machine, transport and venue credential files are mode 0600 sops")
    yield "state-files-private"


def commands(b: Bench, note: Callable[[str, str], None]) -> Iterator[str]:
    fixtures = b.fixtures
    runner = b.runner()
    runner.start()
    first = b.applied(runner)
    start = fixtures["start"]
    runner.send(start.subject, start.envelope)
    time.sleep(SETTLE)
    require(runner.lifecycle() == [first], "an exact repeat was recorded again")
    require(deployed(runner) == 1, "an exact repeat started the engine again")
    note("command-applied-once", "two deliveries, one signed applied fact, one engine start")
    yield "command-applied-once"

    other = fixtures["start-other-runner"]
    before = runner.lifecycle()
    refused = len(b.world.plane.seen("/runner-material/resolve", runner.runner))
    for scenario, subject, envelope, expected in (
        *(
            (f"refuses-{case}", fixtures[case].subject, fixtures[case].envelope,
             fixtures[case].reason_code)
            for case in ("issuer", "changed-byte", "mode", "generation", "digest")
        ),
        # The signature covers the subject, so another Runner's command fails there.
        ("refuses-other-runner", start.subject, other.envelope, "invalid_signature"),
    ):  # fmt: skip
        count = len(runner.events("runner_command_processed"))
        runner.send(subject, envelope)
        time.sleep(0.3)
        results = runner.events("runner_command_processed")
        require(len(results) == count + 1, f"{scenario}: {len(results) - count} results logged")
        reason = results[-1]["reason_code"]
        require(reason == expected, f"{scenario}: refused as {reason}, expected {expected}")
        require(runner.lifecycle() == before, f"{scenario}: a lifecycle fact was published")
        require(deployed(runner) == 1, f"{scenario}: the engine was started")
        require(
            len(b.world.plane.seen("/runner-material/resolve", runner.runner)) == refused,
            f"{scenario}: material was requested for a refused command",
        )
        note(scenario, f"answered {reason}; no fact, no material request, no engine start")
        yield scenario


def conflict(b: Bench, note: Callable[[str, str], None]) -> Iterator[str]:
    runner = b.runner()
    runner.start()
    b.applied(runner)
    case = b.fixtures["start-conflict"]
    runner.send(case.subject, case.envelope)
    facts = runner.wait_lifecycle(2)
    result = last_result(runner)
    require(result["reason_code"] == case.reason_code, f"answered {result['reason_code']}")
    require(
        len(facts) == 2 and (facts[1].outcome, facts[1].state) == ("conflict", "stopped"),
        f"expected a conflict fact, found {[(f.outcome, f.state) for f in facts]}",
    )
    require(facts[1].fingerprint == case.fingerprint, "the conflict fact names another command")
    require(deployed(runner) == 1, "the conflicting command started an engine")
    note("command-conflict", f"answered {result['reason_code']}; signed conflict fact, stopped")
    yield "command-conflict"


def superseded(b: Bench, note: Callable[[str, str], None]) -> Iterator[str]:
    runner = b.runner()
    runner.start()
    b.applied(runner)
    pause, start = b.fixtures["pause"], b.fixtures["start"]
    runner.send(pause.subject, pause.envelope)
    facts = runner.wait_lifecycle(2)
    require(
        len(facts) == 2
        and (facts[1].outcome, facts[1].state, facts[1].generation) == ("applied", "paused", 2),
        f"the next generation was answered {[(f.outcome, f.state) for f in facts]}",
    )
    runner.send(start.subject, start.envelope)
    time.sleep(SETTLE)
    result = last_result(runner)
    require(result["reason_code"] == "older_generation", f"answered {result['reason_code']}")
    require(deployed(runner) == 1, "the earlier generation was started again")
    note("command-superseded", "generation 2 applied paused; late generation 1: older_generation")
    yield "command-superseded"


def _refuses_to_start(b: Bench, runner: Runner, arguments: list[str] | None = None) -> str:
    process = runner.launch(arguments)
    status = process.wait(45)
    require(status != 0, "the Runner ended without an error")
    require(not runner.events("runner_command_processed"), "the Runner took a command")
    return process.logs().strip().splitlines()[-1][-200:]


def policies(b: Bench, note: Callable[[str, str], None]) -> Iterator[str]:
    fixtures = b.fixtures
    runner = b.runner()
    start = fixtures["start"]
    b.world.broker.publish(start.subject, start.envelope)
    current = runner.tenancy.policies
    current.clear()
    note("policy-required", _refuses_to_start(b, runner))
    yield "policy-required"

    foreign = fixtures["policy-other-runner"]
    current["sandbox"] = (foreign.subject, foreign.envelope)
    note("policy-other-runner", _refuses_to_start(b, runner))
    require(not runner.lifecycle(), "a command was applied on another Runner's policy")
    yield "policy-other-runner"

    # The same Runner, volume and queued command work once the policy is right, so
    # the refusals above were about the policy.
    current["sandbox"] = (fixtures["policy"].subject, fixtures["policy"].envelope)
    runner.start()
    facts = runner.wait_lifecycle(1)
    require(
        [fact.outcome for fact in facts] == ["applied"],
        f"with a current policy the command was answered {[fact.outcome for fact in facts]}",
    )
    renewal = fixtures["policy-next"]
    runner.send(renewal.subject, renewal.envelope)
    require(not runner.events("runner_safety_policy_rejected"), "the next revision was refused")
    require(not runner.events("runner_safety_policy_commit_failed"), "the revision was not stored")
    runner.stop()
    refusal = _refuses_to_start(b, runner)
    require(
        len(runner.lifecycle()) == 1, "a command was applied under a policy that was superseded"
    )
    current["sandbox"] = (renewal.subject, renewal.envelope)
    runner.start()
    note("policy-renewed", f"revision 2 kept; offered revision 1 again: {refusal}")
    yield "policy-renewed"


def policy_expired(b: Bench, note: Callable[[str, str], None]) -> Iterator[str]:
    """The engine that places orders asks for the policy before it builds anything.

    The simulator has no orders to limit and never asks, so this is the one place
    that uses the real engine. It cannot reach a venue from here; the second Runner
    shows that a current policy lets the same start get as far as building its node.
    """
    fixtures = b.fixtures
    runner = b.runner(policy="expired-policy")
    runner.start(runner.start_arguments(engine="nautilus"))
    start = fixtures["start"]
    b.world.broker.publish(start.subject, start.envelope)
    results = runner.wait_event("runner_command_processed")
    require(results, "the command got no result")
    failures = runner.events("nt_startup_failure")
    require(
        failures
        and failures[0].get("error") == "verified runner safety policy is not available yet",
        f"the start failed for another reason: {brief([*failures[:1], *results[:1]])}",
    )
    require(results[0]["status"] == "retry_scheduled", f"answered {results[0]['status']}")
    require(not runner.events("runner_fact_bridge_attached"), "a trading node was built")
    require(not runner.lifecycle(), "the command was reported as handled")

    control = b.runner("start-other-runner", "policy-other-runner")
    control.start(control.start_arguments(engine="nautilus"))
    case = fixtures["start-other-runner"]
    b.world.broker.publish(case.subject, case.envelope)
    require(
        control.wait_event("runner_fact_bridge_attached"),
        "with a current policy no trading node was built, so the refusal proves nothing",
    )
    note("policy-expired", "no trading node on the expired policy; one is built on a current one")
    yield "policy-expired"


def recovers_applied(b: Bench, note: Callable[[str, str], None]) -> Iterator[str]:
    runner = b.runner()
    runner.start()
    first = b.applied(runner)
    runner.crash()
    runner.start()
    deadline = time.monotonic() + 20
    while deployed(runner) < 1 and time.monotonic() < deadline:
        time.sleep(0.2)
    require(deployed(runner) == 1, "the applied command was not started after the kill")
    require(not runner.events("runner_command_processed"), "the command had to be sent again")
    facts = runner.lifecycle()
    require(facts[0] == first, "the first applied fact changed")
    require(
        all(fact.fingerprint == first.fingerprint for fact in facts),
        "recovery applied another command",
    )
    note("recovers-applied", "killed with SIGKILL; started again from the volume, nothing resent")
    yield "recovers-applied"


def recovers_desired(b: Bench, note: Callable[[str, str], None]) -> Iterator[str]:
    runner = b.runner()
    case = b.fixtures["start"]
    material = runner.tenancy.materials.pop(case.fingerprint)
    runner.start()
    b.world.plane.available = False
    b.world.broker.publish(case.subject, case.envelope)
    asked = b.world.plane.wait_for("/runner-material/resolve", runner.runner)
    require(asked, "the Runner never asked for the material of the accepted command")
    runner.crash()
    require(not runner.lifecycle(), "the command was reported before it could be applied")
    runner.tenancy.materials[case.fingerprint] = material
    b.world.plane.available = True
    runner.start()
    facts = runner.wait_lifecycle(1, timeout=45)
    require(
        [(f.outcome, f.fingerprint) for f in facts] == [("applied", case.fingerprint)],
        f"after the restart the command was answered {[f.outcome for f in facts]}",
    )
    require(deployed(runner) == 1, "the recovered command started more than one engine")
    note("recovers-desired", "killed while material was unavailable; applied once after restart")
    yield "recovers-desired"


def restart_budget(b: Bench, note: Callable[[str, str], None]) -> Iterator[str]:
    runner = b.runner()
    runner.start()
    b.applied(runner)
    restarts = 0
    while restarts < 6:
        restarts += 1
        runner.crash()
        runner.start()
        deadline = time.monotonic() + 15
        while not deployed(runner) and time.monotonic() < deadline:
            if len(runner.lifecycle()) > 1:
                break
            time.sleep(0.3)
        if not deployed(runner):
            break
    else:
        raise ScenarioFailed("six killed processes in a row did not spend the restart budget")
    facts = runner.wait_lifecycle(2)
    require(
        facts[-1].outcome == "retry_exhausted",
        f"the spent budget was reported as {facts[-1].outcome}",
    )
    runner.crash()
    runner.start()
    time.sleep(SETTLE)
    require(deployed(runner) == 0, "a quarantined instance was started again")
    note("restart-budget", f"refused at restart {restarts}, signed retry_exhausted, stays down")
    yield "restart-budget"


def machine_key(b: Bench, note: Callable[[str, str], None]) -> Iterator[str]:
    runner = b.runner()
    kept = b.world.lab.copy(runner.state, "old-machine-key")
    runner.rotate_machine_key()
    runner.publish_capability([b.fixtures["start"].command])
    old = Runner(b.world, runner.tenant, runner.runner, state=kept, inputs=runner.inputs,
                 recipient=runner.recipient)  # fmt: skip
    calls = len(b.world.plane.seen("/runner-credentials/verify"))
    _refuses_to_start(b, old)
    answers = b.world.plane.seen("/runner-credentials/verify")[calls:]
    require(
        [item.code for item in answers] == ["credential_not_active"],
        f"the old machine key was answered {[item.code for item in answers]}",
    )
    status, output = old.command("credential", "verify")
    require(status != 0, f"the old machine key still verifies: {output[-200:]}")
    runner.start()
    b.applied(runner)
    require(
        runner.batches()[-1]["key_id"] == wire.key_id(runner.keys[-1]),
        "facts are still signed with the old machine key",
    )
    note("machine-key-rotation", "a copy made before rotation gets 401; new key signs the facts")
    yield "machine-key-rotation"


def transport_key(b: Bench, note: Callable[[str, str], None]) -> Iterator[str]:
    runner = b.runner()
    kept = b.world.lab.copy(runner.state, "old-transport-key")
    runner.transport("rotate")
    require(runner.tenancy.transports["sandbox"].generation == 2, "no second generation was issued")
    old = Runner(b.world, runner.tenant, runner.runner, state=kept, inputs=runner.inputs,
                 recipient=runner.recipient)  # fmt: skip
    process = old.launch()
    deadline = time.monotonic() + 12
    while process.running and time.monotonic() < deadline:
        status, _ = process.execute("arx-runner", "health")
        require(status != 0, "a Runner with the old NATS key became ready")
        time.sleep(0.5)
    process.remove()
    old.process = None
    runner.start()
    b.applied(runner)
    note("transport-key-rotation", "a copy made before rotation never connects; new key works")
    yield "transport-key-rotation"


def vault_key(b: Bench, note: Callable[[str, str], None]) -> Iterator[str]:
    runner = b.runner()
    lab = b.world.lab
    old_identity = lab.read(runner.inputs)["age.txt"].content
    new_identity, recipient = runner.new_age_key()
    lab.write(runner.inputs, {"age.txt": File(old_identity + new_identity)})
    runner.recipient = recipient
    runner.rotate_machine_key()
    runner.transport("rotate")
    scope = b.fixtures["start"].command["deployment_spec"]["credential_scope"]
    runner.put_credential(scope["scope_id"], scope["scope_digest"])
    runner.publish_capability([b.fixtures["start"].command])

    lab.write(runner.inputs, {"age.txt": File(old_identity)})
    refusal = _refuses_to_start(b, runner)
    lab.write(runner.inputs, {"age.txt": File(new_identity)})
    runner.start()
    b.applied(runner)
    note("vault-key-rotation", f"old age key: {refusal}; new age key starts and applies")
    yield "vault-key-rotation"


def isolation(b: Bench, note: Callable[[str, str], None]) -> Iterator[str]:
    first = b.runner()
    second = b.runner("start-other-runner", "policy-other-runner")
    token, seed = _transport_secret(b, first)
    tenant, mode = first.tenant, first.mode
    theirs = (tenant, second.runner, mode)
    own = f"crucible.runner.strategy-signal.v1.{tenant}.{first.runner}.{mode}"
    broker = b.world.broker
    require(
        broker.try_as_user(token, seed, "publish", own) == "allowed",
        "the Runner's own subject was refused, so the refusals below prove nothing",
    )
    attempts = [
        ("publish", f"crucible.runner.fact.v1.{tenant}.{second.runner}.{mode}"),
        *(("publish", subject) for subject in wire.control_subjects(*theirs)),
        *(("publish", subject) for subject in wire.control_subjects(tenant, first.runner, mode)),
        ("publish", f"$JS.API.STREAM.INFO.{wire.control_stream(mode)}"),
        ("subscribe", wire.delivery_subject(*theirs)),
        *(("subscribe", subject) for subject in wire.control_subjects(*theirs)),
        ("subscribe", "crucible.runner.fact.v1.>"),
        ("subscribe", ">"),
    ]
    for action, subject in attempts:
        answer = broker.try_as_user(token, seed, action, subject)
        require("permissions violation" in answer.lower(), f"{action} {subject}: {answer}")
    note("runner-isolation-subjects", f"{len(attempts)} foreign subjects refused by the server")
    yield "runner-isolation-subjects"

    mixed = Runner(b.world, first.tenant, first.runner, state=first.state, inputs=second.inputs,
                   recipient=second.recipient)  # fmt: skip
    refusal = _refuses_to_start(b, mixed)
    first.start()
    second.start()
    b.applied(first)
    case = b.fixtures["start-other-runner"]
    second.send(case.subject, case.envelope)
    facts = second.wait_lifecycle(1)
    require([fact.outcome for fact in facts] == ["applied"], "the second Runner did not apply")
    require(len(first.lifecycle()) == 1, "the first Runner reported the second one's command")
    note("runner-isolation-volume", f"state opened with another Runner's keys: {refusal}")
    yield "runner-isolation-volume"


def _transport_secret(b: Bench, runner: Runner) -> tuple[str, bytes]:
    """The Runner's NATS key, decrypted with the image's own sops as its operator could."""
    container = Container.start(
        b.world.lab, "command", b.world.image,
        ("--decrypt", "--input-type", "json", "--output-type", "json",
         f"{STATE}/vault/runner-nats-transport/{runner.mode}.enc"),
        options=(*runner.options(), "--entrypoint", "sops"),
    )  # fmt: skip
    try:
        require(container.wait(30) == 0, "the transport vault could not be decrypted")
        active = json.loads(container.logs())["active"]
    finally:
        container.remove()
    return active["authority"]["user_jwt"], base64.b64decode(active["user_seed_base64"])


def admission_inputs(b: Bench, note: Callable[[str, str], None]) -> Iterator[str]:
    """Whatever is wrong with an admission closes live alone. The Runner starts and works."""
    runner = b.runner()
    names = ("promotion", "promotion-bundle", "root", "revocations", "revocations-bundle")
    b.world.lab.write(runner.inputs, {f"{name}.json": File(b"{}", 0o444) for name in names})
    complete = {
        "CUSTOS_RUNTIME_PROMOTION_RECEIPT": f"{INPUTS}/promotion.json",
        "CUSTOS_RUNTIME_PROMOTION_BUNDLE": f"{INPUTS}/promotion-bundle.json",
        "CUSTOS_RUNTIME_SIGSTORE_TRUSTED_ROOT": f"{INPUTS}/root.json",
        "CUSTOS_RUNTIME_ADMISSION_IMAGE_DIGEST": b.subject.index_digest,
        "CUSTOS_RUNTIME_ADMISSION_SOURCE_REVISION": b.subject.source_revision,
        "CUSTOS_RUNTIME_REVOCATION_LIST": f"{INPUTS}/revocations.json",
        "CUSTOS_RUNTIME_REVOCATION_BUNDLE": f"{INPUTS}/revocations-bundle.json",
    }
    receipt = "CUSTOS_RUNTIME_PROMOTION_RECEIPT"
    answers = []
    for given, expected in (
        ({}, ("absent", "inputs_absent")),
        ({receipt: complete[receipt]}, ("refused", "input_missing_promotion_bundle")),
        (complete, ("refused", "trusted_root_malformed")),
    ):
        runner.environment = given
        runner.start()
        decisions = runner.admission_lines()
        require(decisions, "the Runner printed no admission decision")
        found = {(line["outcome"], line["reason_code"]) for line in decisions}
        require(found == {expected}, f"with {len(given)} of 7 inputs it decided {sorted(found)}")
        answers.append(f"{len(given)} of 7 inputs: {': '.join(expected)}")
    b.applied(runner)
    note("live-admission-inputs", f"{'; '.join(answers)}; a sandbox command still applied")
    yield "live-admission-inputs"


def _install_live_release(runner: Runner, fixtures: FixtureSet) -> list[str]:
    release = fixtures.release
    if release is None:
        require(fixtures.profile != "published", "the published set lacks its private release")
        return []
    # The runner applies its usual signature, toolkit and archive checks to
    # exactly these bytes. Its isolated network cannot fetch a missing layer.
    runner.world.lab.write(
        runner.state,
        {
            f"artifacts/cache/sha256/{wire.sha256(data)}": File(data, 0o400)
            for data in release.blobs()
        },
    )
    runner.world.lab.write(
        runner.inputs,
        {
            name: File(release.files[name], 0o444)
            for name in ("root.json", "policy.json", "policy.pub")
        },
    )
    runner.tenancy.materials[fixtures["start-live"].fingerprint] = release.response
    return [
        "--artifact-release-policy-envelope",
        f"{INPUTS}/policy.json",
        "--artifact-release-policy-key-id",
        release.policy_key,
        "--artifact-release-policy-public-key",
        f"{INPUTS}/policy.pub",
        "--artifact-sigstore-trusted-root",
        f"{INPUTS}/root.json",
    ]


def live(b: Bench, note: Callable[[str, str], None]) -> Iterator[str]:
    """A signed live command reaches a Runner that was given no runtime admission.

    The gate under test comes after the strategy release was verified, so the command
    has to name a real one. With a placeholder the Runner stops earlier, for another
    reason, and this scenario fails instead of claiming the gate was reached.
    """
    fixtures = b.fixtures
    command, limits = fixtures["start-live"], fixtures["policy-live"]
    runner = b.runner()
    scope = command.command["deployment_spec"]["credential_scope"]
    if scope != fixtures["start"].command["deployment_spec"]["credential_scope"]:
        runner.put_credential(scope["scope_id"], scope["scope_digest"])
    runner.transport("enroll", "live")
    runner.publish_capability([command.command])
    runner.tenancy.policies["live"] = (limits.subject, limits.envelope)
    runner.mode = "live"
    release_args = _install_live_release(runner, fixtures)
    # A Runner for live alone runs, but it must not call itself ready while live is closed.
    runner.launch([*runner.start_arguments(engine="nautilus"), *release_args])
    report = runner.wait_health({"transport_modes": {"live": True}, "live_admission": "absent"})
    require(report["ready"] is False, "a Runner for live alone is ready without an admission")
    b.world.broker.publish(command.subject, command.envelope)
    results = runner.wait_event("runner_command_processed")
    require(results, "the live command got no result")
    require(not runner.events("runner_fact_bridge_attached"), "a live trading node was built")
    require(
        "applied" not in [fact.outcome for fact in runner.lifecycle()], "the command was applied"
    )
    reason = results[0]["reason_code"]
    require(
        reason == "live_admission_refused:admission_not_accepted",
        f"stopped before the admission gate: {reason}",
    )
    note("live-needs-admission", f"not ready; answered {reason}; no trading node")
    yield "live-needs-admission"


Group = Callable[[Bench, Callable[[str, str], None]], Iterator[str]]
GROUPS: dict[Group, tuple[str, ...]] = {
    image_and_files: ("image-user-and-volume", "state-files-private"),
    commands: (
        "command-applied-once", "refuses-issuer", "refuses-changed-byte", "refuses-mode",
        "refuses-generation", "refuses-digest", "refuses-other-runner",
    ),
    conflict: ("command-conflict",),
    superseded: ("command-superseded",),
    policies: ("policy-required", "policy-other-runner", "policy-renewed"),
    policy_expired: ("policy-expired",),
    recovers_applied: ("recovers-applied",),
    recovers_desired: ("recovers-desired",),
    restart_budget: ("restart-budget",),
    machine_key: ("machine-key-rotation",),
    transport_key: ("transport-key-rotation",),
    vault_key: ("vault-key-rotation",),
    isolation: ("runner-isolation-subjects", "runner-isolation-volume"),
    admission_inputs: ("live-admission-inputs",),
    live: ("live-needs-admission",),
}  # fmt: skip
