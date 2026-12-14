"""Read one sealed Binance mainnet key's restrictions once and print the judgement.

A manual probe for checking the field names the runner judges against a real
key. It sends one signed, read-only request to the live ``/sapi`` host and
nothing else.

Usage, on the machine whose egress address is in the key's IP restriction::

    env -u all_proxy SOPS_AGE_KEY_FILE=<age key file> \\
      uv run --offline python -I scripts/binance_key_restrictions_probe.py \\
      --key-id <vault key id> --tenant-id <tenant id> [--vault-dir ~/.arx/vault]

``CUSTOS_VENUE_PROXY_URL`` is honoured as the runner honours it. Output: the
route taken, every field name Binance returned with its value (booleans and
integers) or its type (anything else), the violations, and the outcome. Exit
status 0 for a key the runner would admit, 1 for a refused judgement, 2 for a
key the venue refused or a reading that could not be taken.

It never prints the key, the secret, the signed URL or the exchange's message
text, and it holds no credential of its own: the key comes from the vault.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from custos.core.per_key_vault import PerKeyVault
from custos.core.venue_proxy import venue_proxy_from_environment
from custos.engines.nautilus.binance_key_restrictions import (
    BinanceKeyRestrictionsError,
    BinanceKeyRestrictionsReader,
    judge_key_restrictions,
)


def _shown(value: object) -> object:
    if type(value) is bool or type(value) is int:
        return value
    return f"<{type(value).__name__}>"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--key-id", required=True)
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--vault-dir", type=Path, default=Path.home() / ".arx" / "vault")
    args = parser.parse_args()

    credential = PerKeyVault(
        vault_dir=args.vault_dir.expanduser(),
        tenant_id=args.tenant_id,
        initiator="binance-key-restrictions-probe",
    ).decrypt(args.key_id)
    proxy = venue_proxy_from_environment(os.environ)
    print(json.dumps({"route": proxy.redacted if proxy is not None else "direct"}))
    try:
        payload = BinanceKeyRestrictionsReader(credential, proxy=proxy).read()
    except BinanceKeyRestrictionsError as error:
        print(
            json.dumps(
                {
                    "outcome": "key_refused" if error.violation else "read_failed",
                    "reason_code": error.reason_code,
                    "http_status": error.http_status,
                    "venue_code": error.venue_code,
                    "error_type": error.error_type,
                    "fields": list(error.fields),
                }
            )
        )
        return 2
    fields = (
        {name: _shown(value) for name, value in sorted(payload.items())}
        if isinstance(payload, dict)
        else f"<{type(payload).__name__}>"
    )
    judgement = judge_key_restrictions(payload)
    print(
        json.dumps(
            {
                "fields": fields,
                "violations": [[item.code.value, item.field] for item in judgement.violations],
                "outcome": "verified" if judgement.accepted else "refused",
            },
            indent=2,
        )
    )
    return 0 if judgement.accepted else 1


if __name__ == "__main__":
    raise SystemExit(main())
