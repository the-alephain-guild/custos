"""Bind production startup to the reconciled observation from the held Native journal."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from typing import cast

from custos.core.runtime_authority import RuntimeAuthorityError, RuntimeRiskPending
from custos.core.runtime_handoff_flat import OPENING_OBSERVATION_MAX_AGE_SECONDS
from custos.engines.nautilus.account_observation import NativeAccountObservation
from custos.engines.nautilus.production_handoff_chain import observe_old_sessions_on_chain
from custos.local.authorization import VerifiedLocalRunAuthorization


@dataclass
class ProductionStartup:
    session_address: str
    exit_until: int
    minimum_block: int
    flat_material_digest: str | None
    admitted: bool = field(default=False, init=False)

    def observe(
        self,
        account: NativeAccountObservation,
        *,
        before_admission: Callable[[NativeAccountObservation], None] | None = None,
    ) -> bool:
        if (
            not account.account_source_healthy
            or not account.reconciliation_complete
            or account.source_block < self.minimum_block
            or account.trading_covered_block < account.source_block
        ):
            return False
        if (
            account.session_key_address != self.session_address
            or account.session_key_expiry_raw is None
            or account.session_key_expiry_raw <= self.exit_until
        ):
            raise RuntimeAuthorityError("production startup Native session differs")
        if self.flat_material_digest is not None and (
            account.account_material_keccak256 != self.flat_material_digest
            or account.positions
            or account.pending_client_order_ids
            or account.venue_operation_intent_ids
            or account.locked_raw
            or account.queued_raw
            or account.consumable_debt_raw
        ):
            raise RuntimeAuthorityError("production startup flat account material differs")
        if before_admission is not None:
            before_admission(account)
        self.admitted = True
        return True

    def require_admitted(self) -> None:
        if not self.admitted:
            raise RuntimeRiskPending("production startup awaits held Native account evidence")


async def prepare_production_startup(
    authorization: VerifiedLocalRunAuthorization,
    session_address: str,
    *,
    recovering: bool,
) -> ProductionStartup:
    from custos.engines.nautilus.production_preflight import (
        _COLLATERAL_SCALE,
        _public_funds,
        _public_tip,
        _public_wallet,
        _raw_uint,
        _sessions,
        flat_public_account_digest,
        session_covers_exit,
    )

    manifest = authorization.manifest
    checkpoint = authorization.checkpoint
    returned = checkpoint.platform_return
    exit_until = authorization.execution_window.exit_until
    chain = None
    old_session = None
    maximum_age = min(
        OPENING_OBSERVATION_MAX_AGE_SECONDS, manifest.data_policy.max_account_age_seconds
    )
    if (
        returned is not None
        and returned.authorization.target.authorization_epoch == checkpoint.authorization_epoch
    ):
        old_session = returned.source.flat.checkpoint.session_address
        chain = await asyncio.to_thread(
            observe_old_sessions_on_chain,
            manifest.account_identity,
            addresses={old_session},
            minimum_block=returned.flat.finalized_block,
            minimum_timestamp=returned.flat.finalized_timestamp,
            maximum_age=maximum_age,
            target_session=session_address,
        )
        if (
            not chain.old_sessions_absent
            or chain.target_session_expiry is None
            or chain.target_session_expiry <= exit_until
        ):
            raise RuntimeAuthorityError(
                "production return requires a revoked platform session and a new exit session"
            )
    public = await asyncio.to_thread(_public_wallet, manifest.account.wallet_address)
    block = _public_tip(
        public, maximum_age=manifest.data_policy.max_account_age_seconds, now=time.time()
    )
    sessions = _sessions(public)
    if chain is not None and (
        old_session in sessions
        or block < chain.finalized_block
        or cast(int, public["indexedThroughTimestamp"]) < chain.finalized_timestamp
        or not 0 <= time.time() - chain.finalized_timestamp <= maximum_age
    ):
        raise RuntimeAuthorityError("production return public account is behind its session fence")
    if not session_covers_exit(sessions, session_address, exit_until):
        raise RuntimeAuthorityError("production startup session does not cover exit")
    digest = None
    if not recovering:
        digest = flat_public_account_digest(public)
        available, reserved, reserved_queue = _public_funds(public)
        if (
            digest is None
            or reserved
            or reserved_queue
            or any(_raw_uint(public.get(field)) for field in ("locked", "queued", "consumableDebt"))
        ):
            raise RuntimeAuthorityError("production startup requires a flat resolved account")
        margin = Fraction(Decimal(manifest.limits.max_order_margin_usd))
        if Fraction(available, _COLLATERAL_SCALE) < margin:
            raise RuntimeAuthorityError("production startup collateral does not cover order margin")
    return ProductionStartup(session_address, exit_until, block, digest)
