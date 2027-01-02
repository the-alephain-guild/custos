# Runtime self-acceptance

`acceptance/runtime/` tests one published runner image from the outside. It starts the
image as an operator would, next to a real NATS broker and a small control-plane stub,
and looks at what the runner does, signs and stores. It never imports the runner: wire
formats are restated in `wire.py`, and an import of `custos` stops the program.

## What it covers

`matrix.py` lists every scenario with the sentence it supports, and the checks that this
kind of run cannot make. The program is part of the source it tests, so a candidate is
always tested with the program of its own commit. The receipt is judged by the list on
`main`.

A result file keeps every scenario, also one that failed or did not run. Only a file in
which all of them passed can support a receipt.

The log and the result file of a run are public, and a fixture set may hold a strategy
that is not. The program never quotes the log of a runner that may have loaded the
strategy, and compares everything it prints or records with the strategy's files first
(`disclosure.py`).

## Run it on a local image

```bash
make verify-runtime-acceptance IMAGE=custos-runner:local
```

This makes throwaway fixtures, signed with a key that exists for one run only. They have
no published strategy release, so `live-needs-admission` fails by design and the result
is not acceptable. The target passes when that is the only failure.

## Testing a live refusal

The published fixture set must carry a live command, a live safety policy for the
same runner and a matching private strategy release. The acceptance program
supplies the selected release material through the test control endpoint. It
stages the wheel, release statement and signature bundle by digest in the
isolated cache. Only this scenario receives the release trust policy, public
verification key and trusted root. The runner must still verify the release.

A missing release, an invalid policy or an unrelated failure cannot pass the
live refusal check. Local runs keep their placeholder release and remain
ineligible for a signed acceptance. Do not copy private fixture files into
this repository or attach them to a public run.

## How a receipt is made

1. A reviewed pull request adds the candidate's declaration and the signature bundle of
   the fixture set, `docs/authority/runtime-acceptance/fixture-sets/<digest>.sigstore.json`.
2. Someone starts the workflow `Accept runtime candidate` on `main` with the image digest.
   It checks that the commit is on `main`, that a release tag still selects it, and that
   the release workflow signed the image for exactly that commit. Then it hashes every
   layer and runs all scenarios on both platforms. Each job fetches the fixture set by
   digest and none keeps it as an artifact.
3. The signing job waits for an approval in `v1-team-runtime-self-acceptance`. It repeats
   the source check, writes the receipt from the result files, signs it and reads the
   signature back with the runner's own library.
4. A pull request adds the files of the run's `custos-acceptance` artifact, unchanged, to
   `docs/authority/runtime-acceptance/receipts/<acceptance run id>/`: the receipt, its
   signature bundle, and the observation and result files that the receipt names.

The workflow builds nothing and changes no package. A receipt is valid for 30 days.
