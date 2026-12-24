"""One platform's complete acceptance result, for tests that change it."""

from __future__ import annotations

from typing import Any

from acceptance.runtime import results
from acceptance.runtime.matrix import SCENARIOS

STARTED, FINISHED = "2026-09-28T23:00:00Z", "2026-09-28T23:10:00Z"


def result(
    declaration: dict[str, Any] | None = None, platform: str = "linux/amd64"
) -> dict[str, Any]:
    """A result that agrees with this declaration, or with a made-up one."""
    bound = (declaration or {}).get("candidate", {})
    target = (declaration or {}).get("target_runtime", {})
    digest = bound.get("digest", "sha256:" + "1" * 64)
    revision = bound.get("source_revision", "4" * 40)
    return {
        "schema_version": 1,
        "kind": results.KIND,
        "acceptance_run_id": (declaration or {}).get("acceptance_run_id", "run"),
        "candidate": {
            "index_digest": digest,
            "source_revision": revision,
            "platform": platform,
            "image": f"{bound.get('repository', 'example')}@{digest}",
        },
        "declared": {
            "runtime": {
                "distribution": "oci_image",
                "image_digest": digest,
                "source_revision": revision,
                "engine": target.get("engine", "nautilus"),
                "engine_version": target.get("engine_version", "1"),
            },
            "capability_contract_digest": target.get("capability_contract_digest", "2" * 64),
        },
        "fixture_set": {
            "digest": (declaration or {}).get("fixture_set", {}).get("digest", digest),
            "profile": "published",
        },
        "environment": {"docker": "28", "kernel": "6", "broker_image": "nats"},
        "started_at": STARTED,
        "finished_at": FINISHED,
        "scenarios": [
            {
                "id": scenario,
                "status": results.PASSED,
                "observations": ["seen"],
                "failure": None,
                "started_at": STARTED,
                "finished_at": FINISHED,
            }
            for scenario in SCENARIOS
        ],
    }
