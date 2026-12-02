"""Prepare a closed Native node for the signed Papertrade target."""

from __future__ import annotations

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
from custos.engines.nautilus.order_evidence import decode_document, journal_identity

_ACCOUNT_ID = "PAPERTRADE-001"
_CLIENT_ID = "PAPERTRADE"


def _build_native_node(account: RuntimeAccountIdentity, journal: Path):
    from nautilus_trader.adapters.papertrade import (
        PapertradeExecutionClientConfig,
        PapertradeExecutionClientFactory,
    )
    from nautilus_trader.common import Environment
    from nautilus_trader.live import LiveNode
    from nautilus_trader.model import AccountId, TraderId

    config = PapertradeExecutionClientConfig(
        AccountId(_ACCOUNT_ID),
        account.wallet_address,
        str(journal),
        "custos-platform-papertrade-opening",
        journal_mode="initialize_new",
        read_only=True,
    )
    return (
        LiveNode.builder("CUSTOS-OPENING", TraderId("CUSTOS-001"), Environment.LIVE)
        .add_exec_client(None, PapertradeExecutionClientFactory(), config)
        .build()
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
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if self._node is not None:
            self._node.dispose()
            self._node = None
        if self._scratch is not None:
            self._scratch.cleanup()
            self._scratch = None
        if self._lease is not None:
            self._lease.close()
            self._lease = None
        elif self._account_lock is not None:
            self._account_lock.close()
        self._account_lock = None
