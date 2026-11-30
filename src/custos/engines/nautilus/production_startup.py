"""Bind production startup to the reconciled observation from the held Native journal."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction

from custos.core.runtime_authority import RuntimeAuthorityError, RuntimeRiskPending
from custos.engines.nautilus.account_observation import NativeAccountObservation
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
    public = await asyncio.to_thread(_public_wallet, manifest.account.wallet_address)
    block = _public_tip(
        public, maximum_age=manifest.data_policy.max_account_age_seconds, now=time.time()
    )
    exit_until = authorization.execution_window.exit_until
    if not session_covers_exit(_sessions(public), session_address, exit_until):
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
