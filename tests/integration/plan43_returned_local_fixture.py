"""Exercise the new local owner without restarting or replacing the loopback account."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from custos.local.production_vault import session_address
from tests.integration.plan43_returned_local_worker import RETURNED_SESSION_SECRET

_LOCAL_POSITION = "9002"
_LOCAL_TX = "0x" + "4c" * 32


@dataclass(frozen=True)
class ReturnedLocalCandidate:
    materials: Path
    python: Path

    @classmethod
    def configured(cls) -> ReturnedLocalCandidate | None:
        materials = os.environ.get("PLAN43_RETURN_LOCAL_MATERIALS")
        python = os.environ.get("PLAN43_RETURN_LOCAL_PYTHON")
        if materials is None and python is None:
            return None
        if materials is None or python is None:
            raise ValueError("returned local fixture requires both fixed materials and interpreter")
        candidate = cls(Path(materials).resolve(strict=True), Path(python).absolute())
        if not candidate.materials.is_dir() or not candidate.python.is_file():
            raise ValueError("returned local fixture materials or interpreter are unavailable")
        return candidate


@contextmanager
def _returned_local_venue(scenario):
    with scenario.lock:
        original_posts = scenario.posts
        original_ids = scenario.ids
        original_receipt = scenario.receipt
        original_receipt_ready = scenario.receipt_ready
        prior_history = list(scenario.history)
        opening_balance = int(scenario.wallet["balance"])
        scenario.posts = []
        scenario.ids = {}
        scenario.returned_local_active = True
        scenario.receipt_ready = False

        def local_receipt():
            receipt = original_receipt()
            receipt["transactionHash"] = _LOCAL_TX
            for entry in receipt["logs"]:
                entry["transactionHash"] = _LOCAL_TX
            receipt["logs"][-1]["topics"][1] = "0x" + f"{int(_LOCAL_POSITION):064x}"
            return receipt

        scenario.receipt = local_receipt
    try:
        yield opening_balance, prior_history
    finally:
        with scenario.lock:
            scenario.posts = original_posts
            scenario.ids = original_ids
            scenario.receipt = original_receipt
            scenario.receipt_ready = original_receipt_ready
            scenario.returned_local_active = False


async def _wait_for(predicate, process, *, label: str, timeout: int = 35):
    async with asyncio.timeout(timeout):
        while process.returncode is None:
            value = predicate()
            if value:
                return value
            await asyncio.sleep(0.05)
    raise AssertionError(f"returned local process exited before {label}")


def _read_registration(path: Path, scope: str) -> dict:
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            "SELECT * FROM account_authority WHERE scope=?", (scope,)
        ).fetchone()
        return dict(row)


def _fills(path: Path) -> list[tuple[str, str, str]]:
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as connection:
        return connection.execute(
            "SELECT position_id,filled_exposure,state FROM local_order_reservation"
        ).fetchall()


def _acknowledged_intent(path: Path, index: int) -> str | None:
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as connection:
        row = connection.execute(
            """
            SELECT json_extract(payload,'$.request.intent_id') FROM execution_event
            WHERE result='applied' AND json_extract(payload,'$.operation')='native_send_ack'
            ORDER BY sequence LIMIT 1 OFFSET ?
            """,
            (index,),
        ).fetchone()
    return row[0] if row is not None else None


async def exercise_returned_local_run(
    candidate: ReturnedLocalCandidate,
    *,
    origin,
    scenario,
    handoff,
    receipt,
    manifest: Path,
    permit: Path,
    operator_public_key: str,
):
    account_scope = receipt.authorization.account_scope
    pending = _read_registration(handoff.path, account_scope)
    assert pending["phase"] == "return_pending"
    target = receipt.authorization.target
    target_session = session_address(RETURNED_SESSION_SECRET)
    retired_session = receipt.source.flat.checkpoint.session_address
    assert retired_session != target_session
    log = handoff.root.parent / "returned-local-start.log"
    configuration = handoff.root.parent / "returned-local-fixture.json"
    statuses: set[str] = set()
    deploy_root = Path(__file__).resolve().parents[2]
    runtime = candidate.python.parent.parent.resolve(strict=True)
    packaged = os.environ.get("PLAN43_RETURN_LOCAL_PACKAGED") == "1"
    import_paths = (deploy_root,) if packaged else (deploy_root / "src", deploy_root)
    env = os.environ | {"PYTHONPATH": os.pathsep.join(map(str, import_paths))}
    with _returned_local_venue(scenario) as (opening_balance, prior_history):
        with scenario.lock:
            scenario.advance()
            expires = int(time.time()) + 86400
            scenario.wallet["sessionKeys"] = [[target_session, str(expires)]]
            worker_config = {
                "origin": origin,
                "wallet": scenario.wallet["address"],
                "registry_id": str(handoff.registry_id),
                "state_root": str(handoff.root.parent),
                "retired_session": retired_session,
                "session_expires_at": expires,
                "finalized_block": scenario.wallet["indexedThroughBlock"],
                "finalized_timestamp": scenario.wallet["indexedThroughTimestamp"],
                "manifest": str(manifest),
                "permit": str(permit),
                "operator_public_key": operator_public_key,
                "materials": str(candidate.materials),
                "runtime": str(runtime),
                "source": str(deploy_root / "src"),
                "packaged": packaged,
            }
        configuration.write_text(json.dumps(worker_config))
        process = await asyncio.create_subprocess_exec(
            str(candidate.python),
            "-B",
            "-m",
            "tests.integration.plan43_returned_local_worker",
            str(configuration),
            cwd=deploy_root,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )

        async def read_output():
            with log.open("wb") as stream:
                async for line in process.stdout:
                    stream.write(line)
                    if line.startswith(b'{"status":'):
                        statuses.add(json.loads(line)["status"])

        reader = asyncio.create_task(read_output())
        try:
            async with asyncio.timeout(75):
                await _wait_for(lambda: "running" in statuses, process, label="running")
                active = _read_registration(handoff.path, account_scope)
                assert active["control_source"] == "local" and active["run_id"] == str(
                    target.run_id
                )
                assert active["authorization_epoch"] == target.authorization_epoch
                assert active["process_generation"] == pending["process_generation"] + 1
                assert active["phase"] == "recovery_required" and active["owner_id"]
                stores = json.loads(active["stores"])
                local_state = Path(stores["state"]["path"])
                local_journal = Path(stores["journal"]["path"])
                assert local_state.parent == local_journal.parent
                assert local_state.parent.parent == handoff.root.parent / "returned-runs"
                assert stores["state"]["store_id"] != str(receipt.source.store_id)
                assert stores["journal"]["store_id"] != str(
                    receipt.source.flat.checkpoint.journal_id
                )

                open_intent = await _wait_for(
                    lambda: scenario.posts and _acknowledged_intent(local_state, 0),
                    process,
                    label="new local opening",
                )
                with scenario.lock:
                    opening = scenario.posts[0]
                    assert opening["action"] == "openPosition"
                    assert opening["signed"]["size"] == str(100 * 10**18)
                    assert opening["signed"]["leverage"] == "5"
                    assert scenario.ids.setdefault("openPosition", open_intent) == open_intent
                    scenario.open()
                    scenario.wallet["openPositions"][0][0] = _LOCAL_POSITION
                    scenario.wallet["openPositions"][0][5:7] = [str(100 * 10**18), 5]
                    scenario.wallet["balance"] = str(opening_balance - 100 * 10**18)
                    scenario.wallet["locked"] = str(100 * 10**18)
                    scenario.wallet["funds"]["availableBalance"] = scenario.wallet["balance"]
                await _wait_for(
                    lambda: _fills(local_state) == [(f"PT-{_LOCAL_POSITION}", "500", "filled")],
                    process,
                    label="booked 500 USD local fill",
                )
                process.send_signal(signal.SIGTERM)
                await _wait_for(lambda: "stop_requested" in statuses, process, label="local STOP")
                close_intent = await _wait_for(
                    lambda: len(scenario.posts) == 2 and _acknowledged_intent(local_state, 1),
                    process,
                    label="targeted local close",
                )
                with scenario.lock:
                    assert scenario.posts[-1]["signed"]["positionIds"] == [_LOCAL_POSITION]
                    assert [post["action"] for post in scenario.posts] == [
                        "openPosition",
                        "closePositions",
                    ]
                    assert scenario.ids.setdefault("closePositions", close_intent) == close_intent
                    scenario.close()
                    scenario.history[0].update(
                        positionId=_LOCAL_POSITION,
                        txHash=_LOCAL_TX,
                        marginRaw=str(100 * 10**18),
                        leverage=5,
                    )
                    scenario.history.extend(prior_history)
                    scenario.wallet["balance"] = str(opening_balance + 1825 * 10**16)
                    scenario.wallet["funds"]["availableBalance"] = scenario.wallet["balance"]
                    scenario.receipt_ready = True
                assert await asyncio.wait_for(process.wait(), 25) == 0
                await reader
                assert "stopped" in statuses
                assert not scenario.wallet["openPositions"]
                assert _fills(local_state) == [(f"PT-{_LOCAL_POSITION}", "0", "closed")]
                assert _read_registration(handoff.path, account_scope)["phase"] == "retired"
                with sqlite3.connect(handoff.path.as_uri() + "?mode=ro", uri=True) as connection:
                    (session,) = connection.execute(
                        "SELECT witness FROM runtime_source_sessions WHERE scope=? AND run_id=?",
                        (account_scope, str(target.run_id)),
                    ).fetchone()
                assert json.loads(session)["session_address"] == target_session
                print(
                    "Returned local Host opened 500 USD and closed its own position on the new epoch",
                    flush=True,
                )
        except BaseException:
            if process.returncode is None:
                process.kill()
                await process.wait()
            await reader
            print(log.read_text()[-18000:], flush=True)
            raise
        finally:
            process.stdin.close()
