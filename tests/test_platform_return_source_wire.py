"""Cross-language fixture for the Runner's signed platform return source."""

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from custos_toolkit.contracts.strategy_execution import canonical_json_bytes

from custos.core.platform_papertrade_stop import PlatformPapertradeStopWitness
from custos.core.runtime_authority import RuntimeAuthorityError
from custos.core.runtime_handoff import SourceSessionWitness, SourceStopWitness
from tests.test_handoff_opening_wire import _NOW, _id, _inputs

_FIXTURE = Path(__file__).with_name("fixtures") / "runtime_handoff_return_source_v1.json"


def _return_inputs():
    original, observation, machine = _inputs()
    source = PlatformPapertradeStopWitness(
        deployment_instance_id=original.request.target_run_id,
        owner_id=_id(14),
        process_epoch=2,
        store_id=_id(15),
        store_sequence=19,
        account_scope=original.request.account_scope,
        handoff_commit_sha256=hashlib.sha256(original.canonical_payload().encode()).hexdigest(),
        stop_fingerprint="6" * 64,
        stop_generation=2,
        stopped_at_unix=_NOW - 2,
        flat=SourceStopWitness(
            SourceSessionWitness("0x" + "7" * 40, _id(16), 9, "0x" + "8" * 64, 117, _NOW - 3),
            trading_covered_block=118,
        ),
    )
    return original, source, observation.flat, machine


def return_source_vector() -> bytes:
    from custos.local.handoff_commit_signing import sign_platform_return_source

    original, source, flat, machine = _return_inputs()
    envelope = sign_platform_return_source(
        original, source, flat, machine, issued_at_unix=_NOW, maximum_age=15
    )
    return canonical_json_bytes(
        {
            "receipt": json.loads(original.canonical_payload()),
            "runner_public_key_hex": machine.public_key_bytes.hex(),
            "return_source_envelope": json.loads(envelope),
        }
    )


def test_platform_return_source_wire_vector_is_exact():
    actual = return_source_vector()
    assert actual == _FIXTURE.read_bytes()


@pytest.mark.parametrize(
    ("fault", "error", "reason"),
    [
        ("other_commit", ValueError, "differs from the original ownership commit"),
        ("other_runner", ValueError, "does not name the committed tenant and target runner"),
        ("pre_retirement", ValueError, "requires finalized coverage after retirement"),
        ("low_block", RuntimeAuthorityError, "behind the original stop"),
        ("stale", RuntimeAuthorityError, "flat witness expired"),
    ],
)
def test_platform_return_signing_requires_the_retired_source_and_fresh_revocation(
    fault, error, reason
):
    from custos.local.handoff_commit_signing import sign_platform_return_source

    original, source, flat, machine = _return_inputs()
    if fault == "other_commit":
        source = replace(source, handoff_commit_sha256="0" * 64)
    elif fault == "other_runner":
        machine = replace(machine, runner_id=_id(17))
    elif fault == "pre_retirement":
        flat = replace(flat, finalized_timestamp=source.stopped_at_unix - 1)
    elif fault == "low_block":
        flat = replace(flat, finalized_block=source.flat.trading_covered_block - 1)
    else:
        source = replace(
            source,
            stopped_at_unix=_NOW - 17,
            flat=replace(
                source.flat,
                checkpoint=replace(source.flat.checkpoint, source_timestamp=_NOW - 18),
            ),
        )
        flat = replace(flat, finalized_timestamp=_NOW - 16)
    with pytest.raises(error, match=reason):
        sign_platform_return_source(
            original, source, flat, machine, issued_at_unix=_NOW, maximum_age=15
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("source_changed", [False, True])
async def test_protected_return_source_export_rechecks_before_signing(monkeypatch, source_changed):
    from custos.engines.nautilus import production_handoff as handoff

    original, source, flat, machine = _return_inputs()
    calls = []
    profile = SimpleNamespace(
        runner="fixed-runner",
        nautilus=SimpleNamespace(path="/fixed-native", sha256="f" * 64, version="fixed-engine"),
    )
    platform, store, context, stop = object(), object(), object(), object()

    def runner(spec, distribution, package):
        assert (spec, distribution, package) == ("fixed-runner", "custos-runner", "custos")
        calls.append("runner")

    async def engine(path, *, archive_sha256, distribution_version):
        assert (path, archive_sha256, distribution_version) == (
            "/fixed-native",
            "f" * 64,
            "fixed-engine",
        )
        calls.append("engine")

    def original_commit(selected):
        assert selected is context
        calls.append("commit")
        return original

    async def observe(*args, maximum_age):
        assert args == (guard, platform, store, context, stop) and maximum_age == 15
        calls.append("venue")
        return source, flat

    def principal(selected):
        assert selected is profile
        calls.append("principal")
        return machine

    def current_source(*args):
        assert args == (platform, store, context, stop)
        calls.append("source")
        return replace(source, owner_id=_id(18)) if source_changed else source

    guard = SimpleNamespace(
        verify_platform_handoff_opening=original_commit,
        verify_platform_return_source=current_source,
    )
    monkeypatch.setattr(handoff, "measure_installed_python_wheel", runner)
    monkeypatch.setattr(handoff, "system_path", lambda path: path)
    monkeypatch.setattr(handoff, "measure_native_runtime_archive", engine)
    monkeypatch.setattr(handoff, "observe_platform_return_venue", observe)
    monkeypatch.setattr(handoff, "read_production_handoff_principal", principal)
    monkeypatch.setattr(handoff, "time", SimpleNamespace(time_ns=lambda: _NOW * 1_000_000_000))
    pending = handoff.export_signed_platform_return_source(
        profile, guard, platform, store, context, stop
    )
    if source_changed:
        with pytest.raises(ValueError, match="source changed before attestation"):
            await pending
    else:
        actual = await pending
        expected = json.loads(_FIXTURE.read_bytes())["return_source_envelope"]
        assert json.loads(actual) == expected
    assert calls == ["runner", "engine", "commit", "venue", "principal", "source"]
