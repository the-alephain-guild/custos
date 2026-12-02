# Custos runner contract V1

This directory contains contracts owned and published by Custos. It does not
publish a DeploymentSpec schema: the canonical DeploymentSpec is owned
upstream, along with its exact-byte command schema, its golden and the producer
receipt. Publishing a schema for the runner's local view would invite a
producer to build against that view instead of the signed original.

Custos consumes these signed, runner-scoped command events:

- `DeploymentSpecReadyForRunner.<runner_id>.<deployment_instance_id>`;
- `DeploymentInstanceDesiredStateChanged.<runner_id>.<deployment_instance_id>`
- `PapertradeOpeningObservationStart.<runner_id>.<deployment_instance_id>`

`CrucibleRunnerDeploymentCommandV1` verifies the exact subject, signed event
bytes, canonical digest, tenant, runner, instance, spec and generation. The
canonical payload contains one typed `execution_config`; it contains no source
path, artifact path, `code_hash` or generic `parameters` fallback.

Initial LIVE Papertrade uses `PapertradeOpeningObservationStart`, signed for
generation 1 with the running spec and matching issue time. The verified event
type and payload must survive durable command recovery. The held Host starts
with its Native execution hold engaged while it collects opening observations.

That type name keeps a legacy spelling. It is the symbol in the source and in
the pinned authority assets, so it is reproduced verbatim here — a tidier name
in this file would point at something that does not exist.

Strategy code material is resolved from the authenticated upstream
`StrategyRelease` authority, verified locally against the signed release,
snapshot, artifact and manifest digests, activated atomically, then passed to
the engine as an `ActivatedEngineArtifactV1`. The engine never imports a path
from a command.

The explicit local-development alternative is `DevelopmentSourceRefV1`. Its
`source_sha256` uses the Custos-owned `sha256-canonical-directory-v1` profile:
start SHA-256 with the ASCII domain `CUSTOS-DEVELOPMENT-SOURCE-DIRECTORY-V1\0`,
then, for each non-empty safe POSIX relative path sorted by UTF-8 bytes, append
the 8-byte big-endian path length, path bytes, 8-byte big-endian content length
and exact content bytes. The directory must be
`<configured-root>/sha256/<source_sha256>`, contain only stable regular files and
no symlinks, and is accepted only for sandbox with `promotable=false`.

The reference is returned by the authenticated upstream preview-material
resolver; it is never carried in the signed command and never represented as a
`StrategyRelease`. Development evidence cannot satisfy testnet, live, promotion,
runtime-RC or production-readiness gates.

Runner lifecycle observations use the signed RunnerFact V1 outbox. The outbox
allocates `facts[].seq`; typed fact builders never supply it.

`deployment_instance_id` is the sole runtime primary key. The spec ID, spec
digest and generation are immutable fencing/provenance fields and never create
a second stream.

Readiness is fail closed. Until the authenticated StrategyRelease resolver and
its exact producer receipt are composed, `arx-runner start --reconcile` refuses
to start rather than selecting a legacy or unsigned path.

## The offline lane

`offline_deployment_spec.schema.json` and its two samples describe a second,
separate lane for verifying strategy logic on infrastructure the operator owns
entirely. It carries unsigned desired state and a strategy directory the
operator mounts, and it is bounded to sandbox and testnet only — live is refused
at its boundary, on the mode the spec declares and on the mode the caller passes,
independently.

This lane is not a fallback and never substitutes for the signed one. Nothing it
produces is promotion evidence, it emits no facts and no receipts, and it never
parses or emits the canonical command bytes described above. A producer building
against the signed original should ignore this schema entirely.

When the offline lane is stopped it stops every deployment it runs through the
engine, so each strategy's own stop handling runs, and reports each as
`stopped`. The telemetry it publishes for the operator's own tools is unsigned
and best effort, and is not a fact.
