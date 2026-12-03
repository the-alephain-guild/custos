"""Run the protected Host with fixed local artifacts on the test's loopback account."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
from urllib.request import urlopen

RETURNED_SESSION_SECRET = "0x" + "7" * 64


def watch_fixture_supervisor() -> None:
    def monitor() -> None:
        try:
            os.read(sys.stdin.fileno(), 1)
        finally:
            # The supervising fixture keeps this pipe open until we finish.
            # If it is killed, exit even if the Native node is still running.
            os._exit(124)

    threading.Thread(target=monitor, daemon=True).start()


def main(config_path: Path) -> int:
    watch_fixture_supervisor()
    import nautilus_trader
    from nautilus_trader.adapters import papertrade
    from nautilus_trader.model import Bar, BarType, Price, Quantity
    from pydantic import SecretStr

    import custos
    from custos.cli.subcommands import main as custos_main
    from custos.core.runtime_authority import RuntimeAuthorityError
    from custos.engines.nautilus import local_host, production_preflight, production_startup
    from custos.engines.nautilus.production_handoff_chain import FinalizedSessionObservation
    from custos.engines.nautilus.runtime_loader import NautilusRuntimeEntryPointLoaderV1
    from custos.local import production_identity
    from custos.local.production_identity import ProductionIdentity
    from custos.local.production_vault import session_address

    config = json.loads(config_path.read_bytes())
    origin = local_host.LoopbackPapertrade(config["origin"]).origin
    root = Path(config["state_root"])
    materials = Path(config["materials"])
    expected_runtime = Path(config["runtime"])
    packaged = config["packaged"]
    assert Path(sys.prefix).resolve() == expected_runtime
    assert Path(nautilus_trader.__file__).resolve().is_relative_to(expected_runtime)
    assert (
        Path(custos.__file__)
        .resolve()
        .is_relative_to(expected_runtime if packaged else Path(config["source"]))
    )
    identity = json.loads((materials / "runtime-wheel-identity.json").read_bytes())
    for package in ("nautilus", "runner", "toolkit_base", "toolkit_nautilus"):
        identity[package]["path"] = str(materials / "wheels" / Path(identity[package]["path"]).name)
    identity["toolkit_identity"] = str(materials / "toolkit.json")
    profile = ProductionIdentity(
        schema_version=1,
        service_uid=os.geteuid(),
        operator_uid=os.geteuid() + 1,
        operator_id="return-operator-fixture",
        operator_public_key=config["operator_public_key"],
        management_private_key=root / "unused-management-key",
        vault_directory=root,
        age_identity=root / "unused-age-key",
        sops_executable=root / "unused-sops",
        control_registry_id=config["registry_id"],
        **identity,
    )
    execution_config = papertrade.PapertradeExecutionClientConfig
    data_config = papertrade.PapertradeDataClientConfig
    measure = production_preflight.measure_installed_python_wheel
    load = NautilusRuntimeEntryPointLoaderV1.load_local
    run = local_host.run_local_papertrade
    target_session = session_address(RETURNED_SESSION_SECRET)
    strategies = []

    def runtime_wheel(spec, distribution, package):
        if not packaged and distribution == "custos-runner":
            # The current source overlay is used for the runner. Native and
            # both toolkit wheels are measured by the original production code.
            assert spec == profile.runner and package == "custos"
            assert production_preflight._sha256(spec.path) == spec.sha256
            return
        measure(spec, distribution, package)

    def observe_chain(
        account, *, addresses, minimum_block, minimum_timestamp, maximum_age, target_session
    ):
        assert account.wallet_address == config["wallet"]
        assert addresses == {config["retired_session"]}
        assert minimum_block <= config["finalized_block"]
        assert minimum_timestamp <= config["finalized_timestamp"]
        assert maximum_age == 15 and target_session == session_address(RETURNED_SESSION_SECRET)
        return FinalizedSessionObservation(
            config["finalized_block"],
            "0x" + "4" * 64,
            config["finalized_timestamp"],
            True,
            config["session_expires_at"],
        )

    def public_wallet(address):
        assert address == config["wallet"]
        with urlopen(origin + "state/user/live?wallet=" + address, timeout=3) as stream:
            assert stream.readline().startswith(b"event: wallet")
            return json.loads(stream.readline().removeprefix(b"data: "))

    def capture(self, **kwargs):
        activation = load(self, **kwargs)
        strategies.append(activation.strategy)
        return activation

    def feed_daily_signal():
        strategy = strategies[-1]
        day_ns = int(time.time()) // 86400 * 86400 * 1_000_000_000
        bar = Bar(
            BarType.from_str("BTC-USD-PERP.PAPERTRADE-1-DAY-LAST-EXTERNAL"),
            Price.from_str("85000.0"),
            Price.from_str("85010.0"),
            Price.from_str("84990.0"),
            Price.from_str("85000.0"),
            Quantity.from_str("1"),
            day_ns,
            day_ns + 86400 * 1_000_000_000,
        )
        strategy._indicators["BTC-USD-PERP"].handle_bar(bar)
        strategy.on_bar(bar)

    async def drive(**kwargs):
        emit = kwargs["emit"]

        def report(status):
            emit(status)
            if status == "running":
                asyncio.get_running_loop().call_soon(feed_daily_signal)

        try:
            return await run(**(kwargs | {"emit": report}))
        except RuntimeAuthorityError as error:
            print(f"returned local fixture authority check: {error}", file=sys.stderr, flush=True)
            raise

    with ExitStack() as fixture:

        def replace_fixture(target, name, value):
            fixture.enter_context(patch.object(target, name, value))

        replace_fixture(production_identity, "PRODUCTION_STATE_ROOT", root)
        replace_fixture(production_identity, "load_production_identity", lambda: profile)
        replace_fixture(
            production_identity, "system_path", lambda path, **_: path.resolve(strict=True)
        )
        replace_fixture(production_identity, "read_system_file", lambda path: path.read_bytes())
        replace_fixture(production_preflight, "system_path", production_identity.system_path)
        replace_fixture(production_preflight, "measure_installed_python_wheel", runtime_wheel)
        replace_fixture(production_preflight, "_public_wallet", public_wallet)
        replace_fixture(production_startup, "observe_old_sessions_on_chain", observe_chain)
        replace_fixture(
            local_host,
            "read_production_session",
            lambda *_: (SecretStr(RETURNED_SESSION_SECRET), target_session),
        )
        replace_fixture(
            papertrade,
            "PapertradeExecutionClientConfig",
            lambda *args, **kwargs: execution_config(
                *args, origin=origin, rpc_url=origin + "rpc", **kwargs
            ),
        )
        replace_fixture(
            papertrade,
            "PapertradeDataClientConfig",
            lambda: data_config(
                origin=origin, rpc_url=origin + "rpc", reference_info_url=origin + "reference"
            ),
        )
        replace_fixture(NautilusRuntimeEntryPointLoaderV1, "load_local", capture)
        replace_fixture(local_host, "run_local_papertrade", drive)
        return custos_main(
            [
                "local",
                "production-start",
                "--run-manifest",
                config["manifest"],
                "--permit",
                config["permit"],
                "--strategy-wheel",
                str(materials / "strategy.whl"),
                "--strategy-manifest",
                str(materials / "strategy-manifest.json"),
                "--release-bom",
                str(materials / "release-bom.json"),
                "--effective-config",
                str(materials / "effective-config.json"),
            ]
        )


if __name__ == "__main__":
    raise SystemExit(main(Path(sys.argv[1])))
