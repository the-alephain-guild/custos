#!/usr/bin/env python3
"""Publish the exact input schemas used by the runtime admission contract."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from custos.contracts.runtime_admission_inputs import declaration_schema, revocation_schema
from custos.contracts.runtime_candidate_receipts import acceptance_schema, promotion_schema

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    for schema in (
        declaration_schema(),
        revocation_schema(),
        acceptance_schema(),
        promotion_schema(),
    ):
        name = schema["$id"].split("/")[-1]
        path = ROOT / "docs/gateway-contract/v1" / name
        expected = (json.dumps(schema, ensure_ascii=False, indent=2) + "\n").encode()
        if args.check:
            if not path.is_file() or path.read_bytes() != expected:
                raise SystemExit(f"regenerate the runtime admission schema: {name}")
        else:
            path.write_bytes(expected)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
