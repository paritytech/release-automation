#!/usr/bin/env python3
"""Static check that the release guard actually gates every build from a tag.

Every workflow is checked, so a new one is covered by default. Two explicit
allowlists are exempt from the checkout rules: stable workflows that check out
a branch because no tag exists yet (BRANCH_CHECKOUTS), and the weekly pipeline,
which the guard does not cover (WEEKLY_PIPELINE). A third one lists the guard
calls that do not require the e2e gate verdict (E2E_GATE_EXEMPT), a fourth the
places that read a tag input themselves (RAW_TAG_READS).

  1. every checkout of paritytech/polkadot-sdk takes `ref:` from the guard SHA
     (`needs.guard.outputs.sha`, or `inputs.sha` in a reusable workflow),
     never from the tag name; allowlisted branch checkouts must not use a tag;
  2. every such checkout is preceded, in the same job, by the canonical
     "Assert the guard ran" step checking that same SHA, because an empty
     `ref:` makes actions/checkout silently fall back to the default branch.
     That step must not be conditional or allowed to fail;
  3. a job reading an output of the guard (`needs.guard.outputs.*`) lists
     `guard` in `needs:`, and the output is one the guard returns: a misspelt
     one is not an error to GitHub, it is an empty string;
  4. every call to a reusable workflow that takes `sha` passes the guard SHA;
  5. in a workflow with a `dry_run` input, the release environment, signing,
     attestation and S3 upload are all skipped in a dry run, so a pull request
     dry run never reaches them;
  6. every call to the guard states `require_e2e_gate`. It is `true` unless the
     workflow is listed in E2E_GATE_EXEMPT with the exact value it passes
     instead, so a new workflow that publishes cannot leave the gate out. A
     caller that can require the gate also takes `skip_e2e_gate` from its
     operator, on every trigger, and passes it to the guard;
  7. in a workflow that calls the guard, the tag is read from the guard
     (`needs.guard.outputs.release_tag`), which has dropped the whitespace
     around it. The inputs named in the guard call are read nowhere else,
     except where RAW_TAG_READS says so. An expression cannot trim, so a job
     reading the input would see a pasted tag with its trailing space. For the
     same reason a guard call that chooses between two tag inputs
     (`inputs.a || inputs.b`) passes the second as `fallback_tag`: an `a` that
     holds only whitespace passes for a value in the expression.

Usage: python3 .github/scripts/guard/tests/check-guard-wiring.py [workflows dir]
Requires: PyYAML.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

try:
    import yaml
except ImportError:
    sys.exit("PyYAML is required: apt-get install python3-yaml, or pip install pyyaml")

ASSERT_NAME = "Assert the guard ran"
ASSERT_RUN = """'[[ "$GUARD_SHA" =~ ^[0-9a-f]{40}$ ]] || { echo "::error::No verified SHA from the release guard"; exit 1; }'"""
# What the canonical one-liner looks like once YAML has unquoted it.
ASSERT_SCRIPT = yaml.safe_load(f"x: {ASSERT_RUN}")["x"]
GUARD_SHA_EXPRS = ("${{ needs.guard.outputs.sha }}", "${{ inputs.sha }}")
SDK_REPO = "paritytech/polkadot-sdk"
LOCAL_CALL = re.compile(r"\A\./\.github/workflows/(.+\.yml)\Z")

# Stable workflows that run before a release tag exists, so they check out a
# branch and do not call the guard.
BRANCH_CHECKOUTS = {
    "release-stable-10_branchoff.yml",
    "release-stable-11_rc-automation.yml",
    "release-stable-15_prepare-crates.yml",
}

# Rule 6. Guard calls that do not always require the e2e gate verdict, with the
# exact value they pass for `require_e2e_gate`. Everything else passes `true`.
GUARD_CALL = "./.github/workflows/release-guard.yml"
SKIP_E2E_GATE_EXPR = "${{ inputs.skip_e2e_gate }}"
E2E_GATE_EXEMPT = {
    # These build what the gate tests, or run the gate itself.
    "release-stable-20_build-rc.yml": False,
    "release-stable-21_build-runtimes.yml": False,
    "release-stable-22_combined-rc-runtime-builds-release-draft.yml": False,
    # A draft is not a publication; release-stable-22 makes it wait for the gate.
    "release-stable-30_publish_release_draft.yml": False,
    # Adds the legacy tag to a release that is already published.
    "release-stable-60_create-old-release-tag.yml": False,
    # Packages for the staging repo are test artifacts, like the rc binaries on S3.
    # Each expression is the opposite of what sends the package to that repo.
    "release-stable-40_publish-deb-package.yml": "${{ inputs.distribution != 'staging' }}",
    "release-stable-41_publish-rpm-package.yml": "${{ inputs.distribution == 'release' }}",
    # rc images are test artifacts too.
    "release-stable-50_publish-docker.yml": "${{ inputs.image_type == 'release' }}",
    # Staging and dry runs publish nothing to crates.io.
    "release-stable-80_publish-crates.yml": "${{ inputs.registry == 'crates.io' && !inputs.dry_run }}",
}

# Rule 7. Where a tag input is still read outside the guard call, and which one.
# The key is the workflow and the job, or the workflow-level key.
RAW_TAG_READS = {
    # Workflow-level concurrency cannot read job outputs.
    ("release-stable-80_publish-crates.yml", "concurrency"): {"release_tag"},
    # The final tag. With `source_tag` given, the guard verifies that one and
    # never sees this; the job named here, or the workflow it calls, trims and
    # validates it.
    ("release-stable-40_publish-deb-package.yml", "call-publish-workflow"): {"tag"},
    ("release-stable-41_publish-rpm-package.yml", "call-publish-workflow"): {"tag"},
    ("release-stable-50_publish-docker.yml", "validate-inputs"): {"stable_tag"},
}
INPUT_READ = re.compile(r"\binputs\.(\w+)")
GUARD_OUTPUT_READ = re.compile(r"\bneeds\.guard\.outputs\.(\w+)")

# The weekly pipeline is not covered by the guard (see release-guard.yml).
WEEKLY_PIPELINE = {
    "release-10_branchoff-weekly.yml",
    "release-11_rc-automation.yml",
    "release-30_publish_release_draft.yml",
    "release-50_publish-docker.yml",
    "release-build-binary.yml",
    "release-reusable-rc-build.yml",
    "release-reusable-s3-upload.yml",
    "release-srtool.yml",
}

# Dry-run rules (5).
DRY_RUN_STEP_IF = "${{ !inputs.dry_run }}"
DRY_RUN_ENVIRONMENT = "${{ !inputs.dry_run && 'release' || '' }}"


def triggers(wf):
    # `on:` parses as True under YAML 1.1.
    return wf.get("on", wf.get(True)) or {}


def call_inputs(wf):
    t = triggers(wf)
    call = t.get("workflow_call") if isinstance(t, dict) else None
    return (call.get("inputs") or {}) if isinstance(call, dict) else {}


def check_assertion():
    """The assertion must reject what a job wired without the guard would see."""
    errors = []
    cases = {
        "": False,  # guard missing from needs:, or skipped
        "polkadot-stable2609-rc2": False,  # tag name passed instead of the SHA
        "1" * 40: True,  # verified SHA
    }
    for guard_sha, want in cases.items():
        got = subprocess.run(
            ["bash", "-c", ASSERT_SCRIPT],
            env={**os.environ, "GUARD_SHA": guard_sha},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode == 0
        if got != want:
            verb = "rejects" if want else "accepts"
            errors.append(f"'{ASSERT_NAME}' {verb} GUARD_SHA={guard_sha!r}")
    return errors


def check_checkouts(where, job, branch_checkouts):
    """Rules 1 and 2."""
    errors = []
    asserted = set()
    for i, step in enumerate(job.get("steps") or []):
        if step.get("name") == ASSERT_NAME:
            if str(step.get("run", "")).strip() != ASSERT_SCRIPT:
                errors.append(f"{where}: step {i} '{ASSERT_NAME}' does not run the canonical assertion")
            for key in ("if", "continue-on-error"):
                if key in step:
                    errors.append(f"{where}: step {i} '{ASSERT_NAME}' must not set '{key}'")
            asserted.add(str((step.get("env") or {}).get("GUARD_SHA", "")))
            continue

        if not str(step.get("uses", "")).startswith("actions/checkout@"):
            continue
        w = step.get("with") or {}
        if str(w.get("repository", "")) != SDK_REPO:
            continue

        ref = str(w.get("ref", ""))
        if branch_checkouts:
            if "tag" in ref.lower():
                errors.append(f"{where}: step {i} is allowlisted for branch checkouts but checks out {ref!r}")
        elif ref not in GUARD_SHA_EXPRS:
            errors.append(f"{where}: step {i} checks out {SDK_REPO} at {ref!r}, not the guard SHA")
        elif ref not in asserted:
            errors.append(f"{where}: step {i} checks out {SDK_REPO} without a preceding '{ASSERT_NAME}' step on {ref}")
    return errors


def guard_outputs(wf, workflows):
    """The outputs of a workflow's `guard` job: release-guard.yml's, or its own."""
    guard = (wf.get("jobs") or {}).get("guard") or {}
    if str(guard.get("uses", "")) != GUARD_CALL:
        return set(guard.get("outputs") or {})
    t = triggers(workflows.get("release-guard.yml", {}))
    call = t.get("workflow_call") if isinstance(t, dict) else None
    return set((call.get("outputs") or {}) if isinstance(call, dict) else {})


def check_guard_needs(where, job, returned):
    """Rule 3."""
    needs = job.get("needs") or []
    needs = [needs] if isinstance(needs, str) else needs
    read = set(GUARD_OUTPUT_READ.findall(yaml.safe_dump(job)))
    errors = []
    if read and "guard" not in needs:
        errors.append(f"{where}: reads an output of the guard without 'guard' in needs:")
    for output in sorted(read - returned):
        errors.append(f"{where}: reads needs.guard.outputs.{output}, which the guard does not return, so it is empty")
    return errors


def check_sha_calls(where, job, workflows):
    """Rule 4."""
    m = LOCAL_CALL.match(str(job.get("uses", "")))
    if not m or "sha" not in call_inputs(workflows.get(m.group(1), {})):
        return []
    sha = str((job.get("with") or {}).get("sha", ""))
    if sha not in GUARD_SHA_EXPRS:
        return [f"{where}: calls {m.group(1)} with sha={sha!r}, expected the guard SHA"]
    return []


def check_dry_run(where, job):
    """Rule 5."""
    errors = []
    env = job.get("environment")
    if env is not None and env != DRY_RUN_ENVIRONMENT:
        errors.append(f"{where}: environment must be {DRY_RUN_ENVIRONMENT!r} so a dry run gets no environment secrets")

    if "s3-upload" in str(job.get("uses", "")) and not str(job.get("if", "")).startswith("${{ !inputs.dry_run && "):
        errors.append(f"{where}: S3 upload job must be skipped in a dry run (if: ${{{{ !inputs.dry_run && ... }}}})")

    for i, step in enumerate(job.get("steps") or []):
        uses, run = str(step.get("uses", "")), str(step.get("run", ""))
        sensitive = uses.startswith("actions/attest") or "pgpkms" in run or "aws s3" in run
        if sensitive and step.get("if") != DRY_RUN_STEP_IF:
            errors.append(f"{where}: step {i} '{step.get('name', uses)}' signs, attests or uploads; it needs if: {DRY_RUN_STEP_IF}")
    return errors


def check_e2e_gate(name, where, job, wf):
    """Rule 6."""
    if str(job.get("uses", "")) != GUARD_CALL:
        return []
    w = job.get("with") or {}
    if "require_e2e_gate" not in w:
        return [f"{where}: calls the guard without require_e2e_gate"]

    errors = []
    want, got = E2E_GATE_EXEMPT.get(name, True), w["require_e2e_gate"]
    # `True == 1` in Python, so compare the types as well.
    if type(got) is not type(want) or got != want:
        hint = "listed in E2E_GATE_EXEMPT" if name in E2E_GATE_EXEMPT else "add it to E2E_GATE_EXEMPT if it publishes nothing"
        errors.append(f"{where}: passes require_e2e_gate={got!r}, expected {want!r} ({hint})")
    if want is False:
        return errors

    if str(w.get("skip_e2e_gate", "")) != SKIP_E2E_GATE_EXPR:
        errors.append(f"{where}: must pass skip_e2e_gate: {SKIP_E2E_GATE_EXPR} to the guard")
    t = triggers(wf)
    for trigger in ("workflow_dispatch", "workflow_call"):
        if isinstance(t, dict) and trigger in t and "skip_e2e_gate" not in ((t[trigger] or {}).get("inputs") or {}):
            errors.append(f"{where}: {trigger} has no skip_e2e_gate input for the operator's override")
    return errors


def check_tag_source(name, wf):
    """Rule 7."""
    jobs = wf.get("jobs") or {}
    guard_jobs = {j for j, job in jobs.items() if str(job.get("uses", "")) == GUARD_CALL}
    tag_inputs = set()
    errors = []
    for j in sorted(guard_jobs):
        w = jobs[j].get("with") or {}
        chosen = INPUT_READ.findall(str(w.get("release_tag", "")))
        tag_inputs |= set(chosen)
        want = f"${{{{ inputs.{chosen[-1]} }}}}" if len(chosen) > 1 else None
        if want and str(w.get("fallback_tag", "")) != want:
            errors.append(f"{name} :: {j}: chooses between tag inputs, so it must also pass fallback_tag: {want} to the guard")

    # Everything that can hold an expression: the workflow-level keys and the jobs.
    scopes = {str(k): v for k, v in wf.items() if k not in ("jobs", "on", True)}
    scopes.update({j: job for j, job in jobs.items() if j not in guard_jobs})

    for scope, body in scopes.items():
        allowed = RAW_TAG_READS.get((name, scope), set())
        read = set(INPUT_READ.findall(yaml.safe_dump(body))) & tag_inputs
        for tag_input in sorted(read - allowed):
            errors.append(
                f"{name} :: {scope}: reads inputs.{tag_input}; take the tag from "
                "needs.guard.outputs.release_tag, which has no whitespace around it"
            )
        for tag_input in sorted(allowed - read):
            errors.append(f"{name} :: {scope}: listed in RAW_TAG_READS for inputs.{tag_input} but does not read it")
    for listed, scope in sorted(k for k in RAW_TAG_READS if k[0] == name and k[1] not in scopes):
        errors.append(f"{listed} :: {scope}: listed in RAW_TAG_READS but does not exist")
    return errors


def main():
    wf_dir = Path(sys.argv[1] if len(sys.argv) > 1 else ".github/workflows")
    workflows = {p.name: yaml.safe_load(p.read_text()) or {} for p in sorted(wf_dir.glob("*.yml"))}

    errors = check_assertion()
    for name, wf in workflows.items():
        if name == "release-guard.yml":
            continue
        errors += check_tag_source(name, wf)
        has_dry_run = "dry_run" in call_inputs(wf)
        returned = guard_outputs(wf, workflows)
        for job_name, job in (wf.get("jobs") or {}).items():
            where = f"{name} :: {job_name}"
            if name not in WEEKLY_PIPELINE:
                errors += check_checkouts(where, job, name in BRANCH_CHECKOUTS)
            errors += check_guard_needs(where, job, returned)
            errors += check_sha_calls(where, job, workflows)
            errors += check_e2e_gate(name, where, job, wf)
            if has_dry_run:
                errors += check_dry_run(where, job)

    raw_tag_workflows = {workflow for workflow, _ in RAW_TAG_READS}
    for listed in sorted((BRANCH_CHECKOUTS | WEEKLY_PIPELINE | E2E_GATE_EXEMPT.keys() | raw_tag_workflows) - workflows.keys()):
        errors.append(f"{listed} is allowlisted but does not exist; remove it from the allowlist")

    if errors:
        print("Guard wiring problems:")
        for e in errors:
            print(f"  {e}")
        return 1
    print("ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
