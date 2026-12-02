"""Prepare a closed Native node for the signed Papertrade target."""

from __future__ import annotations

import asyncio
import time
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from custos.core.engine_protocol import EngineLifecycleAuthority
from custos.core.local_runtime_state import RuntimeAuthorityRegistry
from custos.core.platform_process_fence import PlatformProcessLease, PlatformProcessRegistry
from custos.core.platform_process_identity import (
    PlatformAccountAliases,
    PlatformFenceError,
    canonical_platform_bytes,
    papertrade_opening_account,
    signed_account_aliases,
)
from custos.core.runner_fact import RunnerStateStore
from custos.core.runtime_account_guard import HandoffAccountLease
from custos.core.runtime_authority import (
    RuntimeAccountIdentity,
    RuntimeAccountOccupied,
    RuntimeAuthorityError,
)
from custos.core.runtime_handoff_flat import HandoffFlatWitness
from custos.engines.nautilus.local_host import _require_direct_connection, wait_for_native_stop
from custos.engines.nautilus.order_evidence import decode_document, journal_identity
from custos.engines.nautilus.production_handoff import (
    _flat_witness,
    _observe_chain,
    check_handoff_venue_observation,
)
from custos.engines.nautilus.production_preflight import (
    build_readonly_papertrade_node,
    read_papertrade_observation,
)
from custos.engines.nautilus.runtime_storage import NativeJournalProbe

_ACCOUNT_ID = "PAPERTRADE-001"
_CLIENT_ID = "PAPERTRADE"
# Match the accepted Plan 43 production run's account freshness window.
_MAXIMUM_ACCOUNT_AGE = 15


def _build_native_node(account: RuntimeAccountIdentity, journal: Path):
    return build_readonly_papertrade_node(
        account, journal, build_id="custos-platform-papertrade-opening"
    )


def _native_journal_probe(node):
    from nautilus_trader.model import ClientId

    return node.journal_identity_probe(ClientId(_CLIENT_ID), require_sole_execution_client=True)


class PapertradeClosedOpening:
    """Keep the original lock through build, native proof and disposal."""

    def __init__(
        self,
        platform: PlatformProcessRegistry,
        store: RunnerStateStore,
        handoff: RuntimeAuthorityRegistry,
        authority: EngineLifecycleAuthority,
    ) -> None:
        self._platform = platform
        self._store = store
        self._handoff = handoff
        self._authority = authority
        self._account_lock: HandoffAccountLease | None = None
        self._lease: PlatformProcessLease | None = None
        self._scratch: TemporaryDirectory | None = None
        self._node: Any = None
        self._prepared: tuple[RuntimeAccountIdentity, Path, NativeJournalProbe] | None = None
        self._handle: Any = None
        self._running: asyncio.Task | None = None
        self._stop_requested = False

    def prepare(self) -> None:
        if self._account_lock is not None:
            raise PlatformFenceError("platform_owner_still_held")
        context = self._store.platform_process_snapshot(self._authority).context
        try:
            account = papertrade_opening_account(context)
            with self._handoff.account_guard(account, require_registered=True) as guard:
                if self._store.platform_process_snapshot(self._authority).context != context:
                    raise PlatformFenceError("platform_desired_stale")
                self._account_lock = guard.claim_platform_handoff_opening(context)
        except RuntimeAccountOccupied as error:
            raise PlatformFenceError("platform_account_occupied") from error
        except (OSError, RuntimeAuthorityError) as error:
            raise PlatformFenceError("platform_handoff_account_unavailable") from error

        try:
            self._scratch = TemporaryDirectory(
                prefix=".papertrade-opening-", dir=self._handoff.root
            )
            journal = (Path(self._scratch.name) / "readonly.redb").resolve()
            self._node = _build_native_node(account, journal)
            try:
                probe = _native_journal_probe(self._node)
                owner = (
                    f"{account.chain_id}:{account.exchange}:{account.wallet_address}:{_ACCOUNT_ID}"
                )
                journal_identity(
                    decode_document(probe.snapshot_json(), maximum_bytes=4096),
                    owner=owner,
                    path=journal,
                )
            except (ValueError, RuntimeError) as error:
                raise PlatformFenceError("platform_adapter_identity_differs") from error
            native_account = PlatformAccountAliases._from_native_resolution(
                context, signed_account_aliases(context), canonical_platform_bytes(asdict(account))
            )
            self._lease = self._platform.claim_closed(
                self._store, native_account, held_handoff=self._account_lock
            )
            self._prepared = account, journal, probe
        except BaseException:
            self.close()
            raise

    def request_stop(self) -> None:
        self._stop_requested = True
        if self._running is not None and not self._running.done():
            self._handle.stop()

    async def wait_for_stop(self) -> None:
        if self._running is not None:
            await wait_for_native_stop(self._running, lambda _: None)

    async def observe(self) -> HandoffFlatWitness:
        """Read current flat and old-session evidence on the same held Native node."""
        lease, prepared = self._lease, self._prepared
        if lease is None or prepared is None or self._running is not None:
            raise RuntimeAuthorityError("Papertrade opening observation requires a prepared node")
        _require_direct_connection()
        account, journal, probe = prepared
        lease.assert_current()
        source = self._handoff.read_handoff_source(account)
        committed = self._handoff.read_handoff_commit(account, expected_source=source)
        if committed is None:
            raise RuntimeAuthorityError("Papertrade opening requires the committed boundary")
        chain = await _observe_chain(
            account,
            source,
            committed.flat.finalized_block,
            committed.flat.finalized_timestamp,
            _MAXIMUM_ACCOUNT_AGE,
        )
        if not chain.old_sessions_absent:
            raise RuntimeAuthorityError("Papertrade opening found a previous session on chain")
        lease.assert_current()
        if self._stop_requested:
            raise RuntimeAuthorityError("Papertrade opening was stopped before observation")

        self._handle = self._node.handle()
        running = self._running = asyncio.create_task(self._node.run_async())
        try:
            native, public = await read_papertrade_observation(
                probe, running, account, journal, _MAXIMUM_ACCOUNT_AGE
            )
            report = check_handoff_venue_observation(
                source.stop,
                source.sessions,
                native,
                public,
                maximum_age=_MAXIMUM_ACCOUNT_AGE,
                now=time.time(),
            )
            if report["old_sessions_absent_from_venue"] is not True:
                raise RuntimeAuthorityError("Papertrade opening found a previous venue session")
            witness = _flat_witness(native, public, chain)
            witness.require_source(source)
            witness.require_not_behind(committed.flat)
        finally:
            if not running.done():
                self._handle.stop()
            await self.wait_for_stop()
        if self._stop_requested:
            raise RuntimeAuthorityError("Papertrade opening was stopped during observation")
        lease.assert_current()
        witness.require_fresh(now=time.time(), maximum_age=_MAXIMUM_ACCOUNT_AGE)
        return witness

    def close(self) -> None:
        if self._running is not None and not self._running.done():
            raise RuntimeAuthorityError("Papertrade observation cannot be disposed while running")
        if self._node is not None:
            self._node.dispose()
            self._node = None
        self._handle = None
        self._prepared = None
        self._running = None
        if self._scratch is not None:
            self._scratch.cleanup()
            self._scratch = None
        if self._lease is not None:
            self._lease.close()
            self._lease = None
        elif self._account_lock is not None:
            self._account_lock.close()
        self._account_lock = None
