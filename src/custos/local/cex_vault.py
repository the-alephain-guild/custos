"""Seal and read dedicated Demo observer credentials without exposing their values."""

from __future__ import annotations

import getpass
import json
import os
import re
import subprocess
import warnings
from pathlib import Path

from custos.local.production_identity import ProductionIdentity, system_path
from custos.local.production_vault import _age_only_envelope, _read_vault_entry

CONNECTORS = ("okx_perpetual", "binance_perpetual")
_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_PAIR = re.compile(r"[A-Z0-9]{2,12}-USDT")


def validate_cex_alias(value: str) -> str:
    if not _ALIAS.fullmatch(value):
        raise ValueError("invalid CEX observer credential alias")
    return value


def _binding(connector: str, pair: str, region: str) -> dict[str, str]:
    if (
        connector not in CONNECTORS
        or not _PAIR.fullmatch(pair)
        or region not in {"global", "eea", "us"}
        or (connector == "binance_perpetual" and region != "global")
    ):
        raise ValueError("invalid CEX observer scope")
    return {
        "connector": connector,
        "pair": pair,
        "region": region,
        "trading_mode": "testnet",
        "permission_scope": "read_only",
    }


def _credential_names(connector: str) -> tuple[str, ...]:
    names = ("api_key", "api_secret")
    return (*names, "api_passphrase") if connector == "okx_perpetual" else names


def _credential_fields(value: dict, names: tuple[str, ...]) -> dict[str, str]:
    credential = {}
    for name in names:
        field = value.get(name)
        if (
            not isinstance(field, str)
            or not 0 < len(field) <= 1024
            or not field.isprintable()
            or not field.strip()
        ):
            raise ValueError("CEX observer credential has a missing or invalid value")
        credential[name] = field
    return credential


def read_demo_cex_credential(
    profile: ProductionIdentity, alias: str, connector: str, pair: str, region: str
) -> dict[str, str]:
    binding = _binding(connector, pair, region)
    names = _credential_names(connector)
    entry = _read_vault_entry(profile, f"{validate_cex_alias(alias)}.enc")
    if not isinstance(entry, dict) or set(entry) != {alias}:
        raise ValueError("CEX observer vault alias differs")
    value = entry[alias]
    if (
        not isinstance(value, dict)
        or set(value) != set(binding).union(names)
        or any(value[name] != expected for name, expected in binding.items())
    ):
        raise ValueError("CEX observer vault scope differs")
    return _credential_fields(value, names)


def seal_demo_cex_credential(
    *, alias: str, connector: str, pair: str, region: str, recipient: str, sops: Path, output: Path
) -> None:
    validate_cex_alias(alias)
    binding = _binding(connector, pair, region)
    names = _credential_names(connector)
    trusted_sops = system_path(sops)
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        fields = _credential_fields({name: getpass.getpass(f"{name}: ") for name in names}, names)
    payload = json.dumps({alias: {**binding, **fields}}).encode()
    result = subprocess.run(
        [
            str(trusted_sops),
            "--encrypt",
            "--age",
            recipient,
            "--input-type",
            "json",
            "--output-type",
            "json",
            "/dev/stdin",
        ],
        input=payload,
        capture_output=True,
        check=True,
        timeout=15,
        cwd="/",
        env={"PATH": "/usr/bin:/bin"},
    )
    _age_only_envelope(result.stdout)
    recipients = json.loads(result.stdout)["sops"]["age"]
    if len(recipients) != 1 or recipients[0].get("recipient") != recipient:
        raise ValueError("CEX observer vault recipient differs")
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(result.stdout)
        stream.flush()
        os.fsync(stream.fileno())
