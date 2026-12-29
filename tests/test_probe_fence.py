"""Probe ownership uses the platform's actual locks and persistent registry."""

from contextlib import closing
from dataclasses import replace
from uuid import uuid4

import pytest

from custos.core.account_verification import _db
from custos.core.platform_process_fence import PlatformProcessRegistry, _close
from custos.core.platform_process_identity import PlatformFenceError
from custos.core.probe_fence import ProbeFence, _aliases
from tests.test_managed_account import job as job
from tests.test_managed_probe import managed as managed
from tests.test_order_probe_evidence import APPROVAL, EXPECTED

E = EXPECTED


@pytest.fixture
def fence(tmp_path, managed):
    authority = managed[0].execution.authority
    with closing(_db(authority.database)):
        pass
    registry = PlatformProcessRegistry.initialize(tmp_path / "authority", host_scope_id=uuid4())
    try:
        yield ProbeFence(registry, authority.database, authority.registered.key.key_id)
    finally:
        registry.close()


def test_strategy_and_probe_cannot_take_the_same_locks(fence):
    aliases = _aliases(E.credential_scope_id, E.binance_uid)
    with fence.claim(E) as lease:
        assert not lease.check()
        for alias in aliases:
            with pytest.raises(PlatformFenceError, match="occupied"):
                fence.registry._lock_aliases((alias,))
    with pytest.raises(PlatformFenceError, match="owner_stale"):
        lease.check()
    locks = fence.registry._lock_aliases(aliases)
    try:
        with pytest.raises(PlatformFenceError, match="occupied"):
            with fence.claim(E):
                pytest.fail("strategy lease was crossed")
    finally:
        for _, fd in locks:
            _close(fd)


def test_abandoned_attempt_retains_both_aliases_and_only_exact_recovery(fence):
    with fence.claim(E) as lease:
        lease.arm()
        assert lease.check()
    with closing(PlatformProcessRegistry.open_registered(fence.registry.binding)) as reopened:
        restored = replace(fence, registry=reopened)
        assert restored.pending(E.approval_id)
        assert restored.busy(str(uuid4()), E.binance_uid)
        assert restored.busy(E.credential_scope_id, "1771")
        assert not restored.busy(str(uuid4()), "1771")
        for alias in _aliases(E.credential_scope_id, E.binance_uid):
            with pytest.raises(PlatformFenceError, match="occupied"):
                reopened._lock_aliases((alias,))
        with restored.claim(E) as recovered:
            assert recovered.check()
            with pytest.raises(PlatformFenceError, match="occupied"):
                recovered.arm()
        for other in [
            replace(E, execution_id=str(uuid4())),
            replace(E, tenant_id="another"),
            replace(E, credential_scope_digest="9" * 64),
        ]:
            with pytest.raises(PlatformFenceError, match="occupied"):
                with restored.claim(other):
                    pytest.fail("binding was replaced")
        with pytest.raises(PlatformFenceError, match="occupied"):
            with replace(restored, machine_key_id="other").claim(E):
                pytest.fail("machine key was replaced")


def test_state_replacement_refused_even_for_original_approval(fence):
    with fence.claim(E) as lease:
        lease.arm()
        fence.database.rename(fence.database.with_suffix(".prior"))
        with closing(_db(fence.database)):
            pass
        with pytest.raises(PlatformFenceError, match="owner_stale"):
            lease.check()
    with pytest.raises(PlatformFenceError, match="occupied"):
        with fence.claim(E):
            pytest.fail("fresh journal must not replay an old attempt")


def test_release_needs_committed_control_closure_and_account_handoff(fence, managed):
    task, env = managed
    with fence.claim(E) as lease:
        lease.arm()
        env.lost = "close"
        with pytest.raises(TimeoutError):
            task.advance(APPROVAL)
        with pytest.raises(PlatformFenceError, match="owner_stale"):
            lease.finish()
        assert fence.pending(E.approval_id)
    env.lost = None
    with fence.claim(E) as lease:
        assert task.advance(APPROVAL) == "handed_off"
        lease.finish()
    assert not fence.busy(E.credential_scope_id, E.binance_uid)
    assert len(env.sends) == 1
    with pytest.raises(PlatformFenceError, match="occupied"):
        with fence.claim(E):
            pytest.fail("closed approval cannot be armed again")
