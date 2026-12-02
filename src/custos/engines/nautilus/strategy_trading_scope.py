"""Compare the constructed strategy with the venue scope authorized for the run."""

from collections.abc import Callable

from custos.core.engine_protocol import EngineDeploymentRefused


def require_authorized_trading_scope(
    strategy: object,
    spec: dict,
    build_instrument_ids: Callable[[dict], tuple[str, ...]],
) -> None:
    strategy_config = spec.get("strategy_config") or {}
    if isinstance(strategy_config, dict) and "trading" in strategy_config:
        raise EngineDeploymentRefused(
            "signed_strategy_config_overrides_trading",
            "the signed strategy config may not carry a trading section; the "
            "strategy's declared trading scope is the only source",
        )
    config = getattr(strategy, "config", None)
    trading = getattr(config, "trading", None)
    claimed = getattr(config, "external_order_instrument_ids", None)
    if trading is None or claimed is None:
        raise EngineDeploymentRefused(
            "strategy_trading_scope_undeclared",
            "the strategy does not declare the connector, instruments and leverage it trades",
        )
    declared = (
        str(trading.connector),
        tuple(sorted(str(instrument) for instrument in claimed)),
        int(trading.leverage),
    )
    authorized = (
        str(spec["connector"]),
        tuple(sorted(build_instrument_ids(spec))),
        int(spec["leverage"]),
    )
    if declared != authorized:
        raise EngineDeploymentRefused(
            "strategy_trading_scope_mismatch",
            "strategy trades connector={} instruments={} leverage={}; deployment "
            "authorizes connector={} instruments={} leverage={}".format(*declared, *authorized),
        )
