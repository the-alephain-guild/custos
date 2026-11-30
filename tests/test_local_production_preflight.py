"""Refusals at the production identity and read-only venue boundaries."""

import os
from copy import deepcopy

import pytest


def test_current_uid_cannot_act_as_both_operator_and_daemon():
    from custos.local.production_identity import require_separate_uids

    with pytest.raises(ValueError, match="distinct"):
        require_separate_uids(os.getuid(), os.getuid())


def test_readable_signer_file_does_not_prove_isolation(tmp_path):
    from custos.local.production_identity import require_inaccessible_signer

    key = tmp_path / "test-key"
    key.write_bytes(b"fixture")
    with pytest.raises(ValueError, match="open management"):
        require_inaccessible_signer(key)


def test_missing_signer_file_does_not_prove_isolation(tmp_path):
    from custos.local.production_identity import require_inaccessible_signer

    with pytest.raises(ValueError, match="denial"):
        require_inaccessible_signer(tmp_path / "missing")


def test_fixture_secp256k1_key_maps_to_public_evm_address():
    from custos.local.production_vault import session_address

    assert session_address("0x" + "0" * 63 + "1") == "0x7e5f4552091a69125d5dfcb7b8c2659029395bdf"
    with pytest.raises(ValueError, match="session key"):
        session_address("0x" + "0" * 64)


def test_session_expiry_requires_strict_room_through_exit_window():
    from custos.engines.nautilus.production_preflight import session_covers_exit

    key = "0x" + "1" * 40
    end = 1_796_030_700
    assert not session_covers_exit({key: end}, key, end)
    assert session_covers_exit({key: end}, key, end - 1)
    assert not session_covers_exit({}, key, end)


@pytest.fixture
def flat_wallet():
    return {
        "address": "0x" + "2" * 40,
        "accountRevision": 1,
        "indexedThroughBlock": 123,
        "indexedThroughTimestamp": 1_796_030_700,
        "walletRevision": 22,
        "queueRevision": "0",
        "sessionKeys": [["0x" + "a" * 40, "1796037900"]],
        "balance": "100",
        "queued": "0",
        "locked": "0",
        "consumableDebt": "0",
        "funds": {
            "reservedBalance": "0",
            "reservedQueued": "0",
            "availableBalance": "100",
            "availableQueued": "0",
        },
        "openPositions": [],
        "operations": [],
        "lifetime": {},
        "paper": {},
        "queueNodeCount": 0,
    }


def test_independent_streams_match_material_while_coverage_counters_can_differ(flat_wallet):
    from custos.engines.nautilus.production_preflight import flat_public_account_digest

    another = {
        **flat_wallet,
        "accountRevision": 45,
        "indexedThroughBlock": 125,
        "indexedThroughTimestamp": 1_796_030_702,
    }
    assert flat_public_account_digest(flat_wallet) == flat_public_account_digest(another)


@pytest.mark.parametrize("difference", ["session", "funds"])
def test_equal_coverage_does_not_join_different_account_contents(flat_wallet, difference):
    from custos.engines.nautilus.production_preflight import flat_public_account_digest

    another = deepcopy(flat_wallet)
    if difference == "session":
        another["sessionKeys"] = []
    else:
        another["funds"].update(reservedBalance="20", availableBalance="80")
    assert flat_public_account_digest(flat_wallet) != flat_public_account_digest(another)


def test_invalid_public_available_amount_is_refused(flat_wallet):
    from custos.engines.nautilus.production_preflight import flat_public_account_digest

    flat_wallet["funds"]["availableBalance"] = "101"
    with pytest.raises(ValueError, match="disagree with reservations"):
        flat_public_account_digest(flat_wallet)


def test_public_pending_operations_cannot_pass_initial_admission(flat_wallet):
    from custos.engines.nautilus.production_preflight import flat_public_account_digest

    flat_wallet["operations"] = [[1]]
    assert flat_public_account_digest(flat_wallet) is None
