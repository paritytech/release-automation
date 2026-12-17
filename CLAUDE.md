# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Release automation for the Polkadot SDK weekly and stable release pipelines. This repo contains the GitHub Actions workflows that orchestrate building, signing and publishing releases for `paritytech/polkadot-sdk`. There is no application code to build or test locally — everything runs as GitHub Actions, and the build logic lives in polkadot-sdk, which every job checks out.

## Repository Structure

- `.github/workflows/` — GitHub Actions workflow files (numbered by stage); `release-*` weekly, `release-stable-*` stable
- `.github/scripts/pipeline-lib.sh` — the helpers specific to this repo (weekly version and tag handling)
- `.github/scripts/guard/` — tag verification for `release-guard.yml`, plus its tests
- `.github/scripts/crates/` — the crates publish record that `release-stable-15` and `release-stable-80` read, and the e2e gate scope report of `release-stable-11`, plus their tests

Everything else — `lib.sh`, `release_lib.sh` and the build scripts — comes from the polkadot-sdk checkout, which
is the source of truth. A CI check fails the build if copies reappear here.

## Workflow Pipeline Architecture

The release is orchestrated as a multi-stage pipeline, triggered weekly (Wednesday 20:00 UTC) or manually:

```
release-01_combined-flow.yml  (orchestrator — calculates inputs, calls all stages)
  ├─ release-10_branchoff-weekly.yml  (create/update weekly branch, bump versions, sign commits)
  ├─ release-11_rc-automation.yml     (compute and push signed RC tags)
  ├─ release-20_build-rc.yml          (build binaries via reusable workflow)
  │     └─ release-reusable-rc-build.yml / release-build-binary.yml
  ├─ release-21_build-runtimes.yml    (deterministic runtime builds via srtool)
  │     └─ release-srtool.yml
  ├─ polkadot-pop-e2e release-gate.yml  (external, advisory: e2e tests on a Westend fork)
  ├─ release-30_publish_release_draft.yml  (GitHub release draft)
  └─ release-50_publish-docker.yml    (Docker image builds and publishing)

release-reusable-s3-upload.yml  (S3 artifact upload, used by build stages)
```

Dependencies flow top-to-bottom: branch creation → RC tagging → builds (binaries + runtimes in parallel) → release draft and publish; Docker images follow the binary build, and the e2e gate runs alongside the draft once both builds are done.

The e2e gate (`e2e-gate` in the combined flow) calls `paritytech/polkadot-pop-e2e`'s `release-gate.yml`, which forks
live Westend, runs it on the `polkadot` and `polkadot-parachain` binaries from this run (bundled by
`bundle-e2e-binaries`), upgrades relay, Asset Hub and People to the runtimes from this run and runs chain tests. It
runs only on full runs (`binary` and `chain` both `all`) and is advisory: nothing waits for it, a red gate does not
block the release, and `release-99_notify-failure.yml` posts its failures to the release Matrix room. The `uses:` ref
is pinned to a commit; the gate still takes its code and network manifests from its own main branch.

The stable pipeline mirrors this as `release-stable-*`, with `release-stable-22` for the combined builds and draft,
`release-stable-70` for promoting to final plus deb, RPM and Docker, and `release-stable-32` to sign the final tag
and publish the draft. The stable flows also release `unstableYYMM` branches; `release-guard.yml` accepts both
`polkadot-stable*` and `polkadot-unstable*` tags. Both pipelines start with `release-guard.yml`.

## Stable Release Order and the E2E Gate

Every step is a manual dispatch. Nothing is published before the e2e gate has passed on the rc:

```
release-stable-10  branch off (new stable line only)
release-stable-15  prepare crates: plan + version bumps + NODE_VERSION/spec_version + prdocs -> PR -> merge
release-stable-11  tag the rc on the stable branch tip = commit C
release-stable-22  build binaries and runtimes at C -> e2e gate -> verdict on C -> release draft
release-stable-80  publish crates from C (no commits, no push) and record that on C
release-stable-70  promote to final on S3, deb/rpm, Docker
release-stable-32  final tag on C, publish the GitHub release
```

The final tag, the tested binaries and the published crate sources are all commit C, so the commit hash that
`polkadot --version` prints is the final tag's. A crates-only release runs 15, 11, 22 with `e2e_gate_only` where
the gate can test it, `release-stable-30` with `crates_only`, 80 and 32: 80 publishes from a tag, so it needs an rc
too.

- **Verdict.** `release-stable-22` records the gate's result as the commit status `release/e2e-gate` on C in
  polkadot-sdk (`pending` when a gated run starts, then `success`, `failure` or `error`). `release-guard.yml`
  requires a `success` posted by the release App (matched by `vars.RELEASE_AUTOMATION_APP_BOT_ID`) in every
  workflow that publishes: 80 (crates.io, not a dry run), 70, 31, 40 and 41 (production package repo), 50
  (release images) and 32. `check-guard-wiring.py` fails the build if a guard call does not state
  `require_e2e_gate`. The verdict belongs to the commit: a rebuild of the same commit that is not gated
  (partial, or with `skip_e2e_gate`) leaves it as it is. Do not start a gated run of 22 for an rc while 70
  runs for it: every stage of 70 reads the verdict again, and a new `pending` stops it halfway. A newer gated
  run takes the verdict over: while its `pending` is the newest status on C, an older run that ends does not
  record its own result on top.
- **Scope.** Gated: runs of 22 with `binary: all` and either `chain: all` or `no_runtimes`, and runs with
  `e2e_gate_only`. With runtimes the gate only passes while they are ahead of live Westend (it fails on an equal
  or lower `spec_version`), which in practice means the newest stable line after its `spec_version` bump. With
  `no_runtimes` the new binaries run the fork on Westend's current runtimes.
- **What the gate waits for.** It runs `polkadot` and `polkadot-parachain` for linux x86_64. 22 builds those two
  itself (20 leaves them out when 22 calls it), because a job can only wait for a called workflow as a whole: the
  gate starts when they and the runtimes are done, not after the last macOS build. The verdict is recorded when
  the gate ends, whatever the other builds do; the draft still needs every build.
- **Gate-only runs.** With `e2e_gate_only` 22 builds nothing but those two binaries (as a `dry_run` of the
  reusable build: no release environment, signing, attestation or upload) and, unless `no_runtimes`, the three
  runtimes the gate upgrades (`chain: e2e-gate` in 21). It records the verdict and creates no draft. This is the
  gate of a crates-only release. The verdict belongs to the commit like any other, so it also counts for
  binaries of that commit built by another run.
- **Whether to gate a crates-only release.** The gate only tells something when it executes a changed crate.
  11 reports that for every rc (job `e2e-gate-scope`, advisory): the crates named in the prdocs of the release,
  sorted into node side (built into the two binaries), runtime side (built into the three runtimes) and
  neither. Node side: gate with `e2e_gate_only` and `no_runtimes`. Runtime side: gate with runtimes, which needs
  them ahead of live Westend. Neither: `skip_e2e_gate`. The logic is in
  `.github/scripts/crates/e2e-gate-scope.py`; it reads manifests without resolving features, so it can list a
  crate the gate does not reach. Its rules are chosen to err that way rather than leave out one the gate runs.
- **Override.** `skip_e2e_gate`, on 22 and on every publishing workflow, for releases the gate cannot test:
  older stable lines built with runtimes, crates-only releases that change nothing the gate runs, partial
  rebuilds. It cannot be combined with `e2e_gate_only`. 22 reports to the release
  Matrix room every gated run that gets no passing verdict (failed, cancelled, not started, verdict not
  recorded) and every run with `skip_e2e_gate`. The message goes out when the verdict is recorded, without
  waiting for the other builds. When the gate fails only because the release cannot be gated, nothing is built
  again: `release-stable-30` with that run's `build_run_id` creates the draft, and job `list-draft-inputs` puts
  its inputs into the run summary once every build is done.
- **One gated run at a time.** The gate's concurrency group is the calling workflow and ref, so two gated runs
  of 22 cancel each other's gate, also across release lines and also with `e2e_gate_only`.
- **Publish record.** 80 records on C that its crates were published: commit status `release/crates-published`
  (`release/crates-published-staging` for staging.crates.io), `pending` when the publish starts, then `success`
  or `failure`. Like the verdict it only counts when posted by the release App. Dry runs record nothing. A run
  that ends before its `Publish crates` step uploaded nothing and puts the record back as it was; where there
  was none it posts `error`, which reads as no record. It reads the record again for that, and posts nothing
  when another run, publishing the same commit under another tag, wrote to it in the meantime: that entry
  stands. A failed 80 is started again with a new dispatch or
  "Re-run all jobs": its publish job refuses "Re-run failed jobs", which would skip the checks and the record.
  Besides a failed publish, 80 reports to the RelEng Matrix room when its checks refuse the commit and when
  the record could not be closed (job `notify-publish-record`).
  The logic that reads the record is in `.github/scripts/crates/publish-record.sh`.
- **Re-running 15.** After a fix is backported, 15 runs again before the next rc. It plans from the newest
  published `Plan.toml`, so plans that were merged but never published are redone instead of bumped on top. What
  is published comes from the publish record: the newest rc commit of the line recorded as `success`, otherwise
  the last final tag. It stops when a newer rc has a publish that started and did not complete (finish 80 for
  it first), and `baseline_ref` overrides the lookup. A crate that was never on the registry is the exception:
  it is bumped once more per re-run, because its starting version comes from its manifest.
- **spec_version per rc.** Every rc's runtimes go to Westend, so the next rc of the same release needs a higher
  `spec_version` to upgrade them, and the gate refuses runtimes that are not ahead of live Westend. With
  `bump_spec_version: yes`, 15 bumps it once for the release (relative to the last final tag; a new line got it
  at branch-off) and, once the release has an rc, again in the patch part if it still equals the newest rc's,
  also on a new line. So it is `yes` for every run but the first one of a new line. `NODE_VERSION` stays once per
  release.
- **What 80 checks first.** It refuses a commit that still has prdocs at top level, i.e. one that 15 has not
  prepared since the last backport. It also refuses when a version the plan introduces is already on
  crates.io although this line has not published it: another release line took it between 15 and 80, and
  `parity-publish` would skip that crate silently (it reads crates.io for that, also when it uploads to
  staging). Then 15 has to run again (it plans the next free version), followed by a new rc and 22. A final tag
  on C itself does not count as "published" here: 32 does not wait for 80, so the tag can be there first.
- **Release notes.** The draft is rendered from the prdocs in `prdoc/<release>` on C, which 15 moves there
  (the branch-off does for a new line). 11 warns when there are none, and 22 fails its `check-release-notes`
  job right at the start. Nothing waits for that job, so an early rc can still be built and gated; it gets no
  draft.

Deb and RPM packages for the `release` distribution go to `s3://releases-package-repos` (public, served at
`releases.parity.io/{deb,rpm}`). Staging goes to `s3://staging-package-repos`, so test packages never land in the
production repo.

## Version Scheme

- **Weekly version**: `weeklyYYYYwNN` (e.g., `weekly2025w07`)
- **Node version**: `X.XX.X-weeklyYYYYwNN` (e.g., `1.19.0-weekly2025w7`)
- **RC tags**: `polkadot-weeklyYYYYwNN-rcX` (e.g., `polkadot-weekly2025w7-rc1`)
- **Spec version**: `MAJOR_0MINOR_000PATCH` (e.g., v1.15.0 → `1_015_000`)
- **Weekly branches**: `weeklyYYYYwNN` in `paritytech/polkadot-sdk`
- **Stable/unstable tags**: `polkadot-(un)stableYYMM`, with optional patch `-X` and rc `-rcX` (e.g., `polkadot-stable2509-3-rc1`, `polkadot-unstable2604-rc5`) on branches `(un)stableYYMM`

## Key Patterns

- All commits and tags are GPG-signed using `pgpkms` (KMS-backed signing)
- GitHub App tokens are used for fine-grained permissions (via `vars.RELEASE_AUTOMATION_CLIENT_ID` / `RELEASE_AUTOMATION_APP_PRIVATE_KEY`); the App has contents and pull-requests write on polkadot-sdk, and needs commit statuses write for the e2e gate verdict and the crates publish record. The key is a secret of the `release` environment (`weekly` for the weekly flows)
- The tag name comes from the guard: it drops whitespace around the tag (a pasted tag often ends in a space) and returns it as `release_tag`. Jobs of a stable workflow read `needs.guard.outputs.release_tag`, never the tag input, since an expression cannot trim. `check-guard-wiring.py` fails the build otherwise; the few exceptions are in its `RAW_TAG_READS`
- Workflows run on Parity's custom runners (`parity-default`, `parity-large`)
- Build container images are dynamically resolved from polkadot-sdk's `.github/env`
- Binary builds produce SHA256 checksums and GPG signatures
- The polkadot RPM is built in the rpm v4 format and must carry a v4 header signature: rpm 4.x clients (RHEL 8/9, Amazon Linux 2023, Fedora up to 42) treat a package with only an rpm 6 (v6) signature as unsigned
- Runtime builds use `srtool` for deterministic, reproducible compilation

## Binaries Built

polkadot, polkadot-parachain, polkadot-omni-node, frame-omni-bencher, chain-spec-builder, substrate-node, eth-rpc, subkey (plus polkadot-execute-worker, polkadot-prepare-worker bundled with polkadot).

## Runtimes Built

westend, asset-hub-westend, bridge-hub-westend, bulletin-westend, collectives-westend, coretime-westend, glutton-westend, people-westend.

The list is not kept here: `find_runtimes` in polkadot-sdk's `lib.sh` picks up every `*-runtime` crate that is not in
`excluded_runtimes`. Only the dispatch dropdowns (`chain`, `runtime_dir`) and the `*_DIGEST` variables for the stable
release notes name the runtimes one by one.

## Shell Script Conventions

- Scripts are sourced with `. ./.github/scripts/common/lib.sh`, which resolves into the polkadot-sdk checkout at the workspace root
- Functions use positional arguments (`$1`, `$2`) with comments documenting expected inputs
- GitHub API calls: this repo's scripts (`guard/`, `crates/`) and the workflow steps use `gh` with `GH_TOKEN`. The helpers in polkadot-sdk's `lib.sh` read `$GITHUB_TOKEN`, a few older ones `$GITHUB_RELEASE_TOKEN` or `$GITHUB_PR_TOKEN`
- S3 URLs follow pattern: `https://releases.parity.io/<binary>/<version>/<target>/<artifact>`
