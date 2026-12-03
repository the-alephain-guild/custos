"""Historical evidence for a held platform process retired after a flat STOP."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from uuid import UUID

from custos.core.platform_process_identity import PlatformFenceError, canonical_platform_bytes
from custos.core.runtime_authority import RuntimeAuthorityError
from custos.core.runtime_handoff import SourceSessionWitness, SourceStopWitness


@dataclass(frozen=True)
class PlatformPapertradeStopWitness:
    deployment_instance_id: UUID
    owner_id: UUID
    process_epoch: int
    store_id: UUID
    store_sequence: int
    account_scope: str
    handoff_commit_sha256: str
    stop_fingerprint: str
    stop_generation: int
    stopped_at_unix: int
    flat: SourceStopWitness

    def __post_init__(self) -> None:
        if (
            any(
                not isinstance(value, UUID) or value.int == 0
                for value in (self.deployment_instance_id, self.owner_id, self.store_id)
            )
            or any(
                type(value) is not int or not 0 < value < 2**63
                for value in (
                    self.process_epoch,
                    self.store_sequence,
                    self.stop_generation,
                    self.stopped_at_unix,
                )
            )
            or any(
                type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None
                for value in (self.account_scope, self.handoff_commit_sha256, self.stop_fingerprint)
            )
            or type(self.flat) is not SourceStopWitness
            or self.stopped_at_unix < self.flat.checkpoint.source_timestamp
        ):
            raise PlatformFenceError("platform_storage_binding_differs")

    def canonical_document(self) -> bytes:
        value = asdict(self)
        for key in ("deployment_instance_id", "owner_id", "store_id"):
            value[key] = str(value[key])
        checkpoint = value["flat"]["checkpoint"]
        checkpoint["journal_id"] = str(checkpoint["journal_id"])
        return canonical_platform_bytes(value)

    @classmethod
    def from_retained(cls, raw: bytes, digest: str) -> PlatformPapertradeStopWitness:
        try:
            if (
                type(raw) is not bytes
                or not 0 < len(raw) <= 8192
                or hashlib.sha256(raw).hexdigest() != digest
            ):
                raise ValueError("platform stop witness digest differs")
            value = json.loads(raw)
            for key in ("deployment_instance_id", "owner_id", "store_id"):
                value[key] = UUID(value[key])
            flat = value["flat"]
            checkpoint = flat["checkpoint"]
            checkpoint["journal_id"] = UUID(checkpoint["journal_id"])
            flat["checkpoint"] = SourceSessionWitness(**checkpoint)
            value["flat"] = SourceStopWitness(**flat)
            witness = cls(**value)
            if witness.canonical_document() != raw:
                raise ValueError("platform stop witness is not canonical")
            return witness
        except (ValueError, TypeError, KeyError, AttributeError, RuntimeAuthorityError) as error:
            raise PlatformFenceError("platform_storage_binding_differs") from error
