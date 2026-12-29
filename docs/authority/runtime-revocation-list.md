# Runtime revocation list

Custos publishes a signed list of runtime admissions that no longer count. A consumer that
starts a live runner reads the newest list it can get and refuses to start when the list
names the image, its source commit or one of its receipts.

Only what `main` holds is ever signed. The workflow
`.github/workflows/revoke-runtime-admission.yml` signs
[`runtime-admission/revocations.json`](runtime-admission/revocations.json) and takes no
input of its own.

The runner reads the list at every start and again while it runs. What it does then is in
the operator guide, under runtime approval. The workflow is added in a change of its own.
Until then nothing is published, and without a list live stays closed.

## Revoke or restore an admission

Change `entries` in `revocations.json` and merge the change to `main`. Then run the
workflow by hand. Without that run, the daily run picks the change up.

An entry has a `kind` and a `value`:

| `kind` | `value` | Refuses |
|---|---|---|
| `candidate_digest` | `sha256:` and 64 hexadecimal digits | one image |
| `source_revision` | 40 hexadecimal digits | every image built from one commit |
| `receipt_b` | SHA-256 of the file | one acceptance by the runner's repository |
| `receipt_a` | SHA-256 of the file | one deployed acceptance |
| `promotion_receipt` | SHA-256 of the file | one promotion |

To restore an admission, remove its entry the same way. One person can do both. The signed
list records the commit that last changed the entries, its GitHub author, and who started
the run.

If the run fails, start a new one. A repeated run is refused, because it would sign the
entries of its old commit under its old number. A run that cannot read the list that
`current` names publishes nothing. Remove that tag in the registry, then start a new run.

## What is published

The list and its Sigstore bundle form one OCI artifact in
`ghcr.io/the-alephain-guild/custos-runtime-revocations`:

- `runtime-revocations.json`, the list, contract
  `alephain.custos.runtime_admission_revocation_list.v1`;
- `runtime-revocations.sigstore.json`, the bundle over those bytes.

`sequence-<n>` names one list and is written once. `current` moves to the newest list. The
workflow also keeps both files as a run artifact, so a signed list exists even when the
registry refused it.

## Read a list

The tags are only a way to find a list. A consumer decides from the signed bytes:

1. Resolve `current` to a digest and pull by that digest.
2. Verify the bundle over the exact bytes of the list. The certificate must name issuer
   `https://token.actions.githubusercontent.com`, identity
   `https://github.com/the-alephain-guild/custos/.github/workflows/revoke-runtime-admission.yml@refs/heads/main`,
   repository `the-alephain-guild/custos`, ref `refs/heads/main`, a GitHub-hosted machine,
   and a start by hand or by schedule.
3. Refuse a list whose `expires_at` has passed. A list lasts 72 hours.
4. Refuse a list whose `sequence` is lower than the highest one seen before.
5. Refuse the admission when an entry matches.

A list that is missing or unreadable is a refusal, not an empty list.

The runner image does steps 2 to 5 for a host that has fetched a list:
`arx-runner revocation-list check`. `cosign` cannot check the kind of machine in step 2.

## Keep the workflow file where it is

`sequence` is the run number that GitHub gives the workflow. A renamed or newly created
workflow file starts again at 1, and then every consumer refuses every new list. Moving to
another number needs a new contract version first.
