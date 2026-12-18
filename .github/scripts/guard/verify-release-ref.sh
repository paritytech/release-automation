#!/usr/bin/env bash
#
# Verifies that a stable release tag names a ref we are willing to build.
#
# IMPORTANT: this logic is deliberately owned by release-automation and is never
# sourced from the repository under verification. The guard validates a tag and
# the pipeline then checks that tag out; if the guard sourced its own validation
# from the tree at that tag, whoever could craft a tag could also supply a
# validator that returns success, and the guard would validate itself away.
# `validate_stable_tag` therefore exists both here and in polkadot-sdk's
# lib.sh on purpose, and this copy is stricter (it requires the `polkadot-`
# prefix). Do not "de-duplicate" it.
# See paritytech/release-engineering#310 and #314.
#
# Requires: gh (authenticated via GH_TOKEN), jq.
# Reads:    RELEASES_ON, RELEASE_TAG
#           FALLBACK_TAG (optional: the tag to verify when RELEASE_TAG holds only whitespace)
#           REQUIRE_E2E_GATE, SKIP_E2E_GATE, RELEASE_AUTOMATION_APP_BOT_ID (e2e gate verdict, step 6)
# Writes:   sha, stable_branch, release_tag (the tag without surrounding whitespace)  -> $GITHUB_OUTPUT

set -euo pipefail

readonly UPSTREAM_REPO="paritytech/polkadot-sdk"

# Commit status under which release-stable-22 records the e2e gate's verdict.
readonly E2E_GATE_CONTEXT="release/e2e-gate"

# Release tags are always polkadot-stableYYMM or polkadot-unstableYYMM, with an
# optional patch and rc suffix: polkadot-stable2609, polkadot-stable2509-3,
# polkadot-stable2609-rc2, polkadot-stable2509-10-rc1, polkadot-unstable2604-rc5.
# The bare `stableYYMM` form is rejected: it is never used for tags, and it is
# the name of the release branch itself.
readonly TAG_PATTERN='^polkadot-(un)?stable[0-9]{4}(-[0-9]+)?(-rc[0-9]+)?$'

# Written to stderr so it still reaches the log when called inside $(...).
fail() {
	echo "::error title=${1}::${2}" >&2
	exit 1
}

# api <not-found title> <not-found message> <gh api args...>
#
# Prints the response on success. A 404 fails with the given message; any other
# failure (rate limit, auth, 5xx, timeout) fails with the API's own error rather
# than being mistaken for a missing ref. Callers use plain `var=$(api ...)`
# assignments so `set -e` stops the script when the subshell fails.
api() {
	local title=$1 msg=$2 out err
	shift 2
	err=$(mktemp)
	if out=$(gh api "$@" 2>"$err"); then
		rm -f "$err"
		printf '%s' "$out"
		return 0
	fi
	out=$(<"$err")
	rm -f "$err"
	[[ "$out" == *"HTTP 404"* ]] && fail "$title" "$msg"
	fail "GitHub API error" "gh api $* failed: ${out}"
}

# Prints $1 without the whitespace around it.
trim() {
	local s=$1
	s="${s#"${s%%[![:space:]]*}"}"
	printf '%s' "${s%"${s##*[![:space:]]}"}"
}

# 0. The release killswitch (vars.RELEASES_ON) must be on. Checked here rather
#    than inline in the workflow so the tests in tests/ can exercise it.
[[ "${RELEASES_ON:-}" == "true" ]] ||
	fail "Releases are disabled" \
		"vars.RELEASES_ON is '${RELEASES_ON:-unset}', expected 'true'. Set it to 'true' to allow releases."

: "${RELEASE_TAG:?RELEASE_TAG is required}"

# 1. The tag must look like a stable release tag.
#
#    Whitespace around it, as left by pasting the tag into the dispatch form, is
#    dropped first. The tag without it is what every check below sees and what
#    the guard hands back as `release_tag`. Callers take the tag from there and
#    not from their own input, so no later job sees the whitespace either.
#
#    A caller with an optional tag input passes `inputs.optional || inputs.other`,
#    and an expression takes an optional input that holds only whitespace for a
#    value. Nothing is left of it here, so it counts as not given and the caller's
#    other input, FALLBACK_TAG, is verified. Only then: a tag that is malformed
#    halts, whatever the fallback is.
given_tag=$RELEASE_TAG
RELEASE_TAG=$(trim "$RELEASE_TAG")
used_fallback=false
if [[ -z "$RELEASE_TAG" && -n "${FALLBACK_TAG:-}" ]]; then
	given_tag=$FALLBACK_TAG
	RELEASE_TAG=$(trim "$FALLBACK_TAG")
	used_fallback=true
fi

[[ "$RELEASE_TAG" =~ $TAG_PATTERN ]] ||
	fail "Invalid release tag" "'${RELEASE_TAG}' does not match ${TAG_PATTERN}"

# Said only now, so the annotations never carry text that has not been validated.
[[ "$RELEASE_TAG" == "$given_tag" ]] ||
	echo "::notice title=Whitespace removed from the release tag::The tag was given with leading or trailing whitespace. '${RELEASE_TAG}' is used."
[[ "$used_fallback" == "false" ]] ||
	echo "::notice title=Tag input with only whitespace ignored::An optional tag input held nothing but whitespace and counts as not given. '${RELEASE_TAG}' is verified."

# 2. Resolve the tag to a commit.
ref_json=$(api "Tag not found" "'${RELEASE_TAG}' is not a tag in ${UPSTREAM_REPO}" \
	"repos/${UPSTREAM_REPO}/git/ref/tags/${RELEASE_TAG}")

obj_type=$(jq -r '.object.type' <<<"$ref_json")
obj_sha=$(jq -r '.object.sha' <<<"$ref_json")
while [[ "$obj_type" == "tag" ]]; do
	tag_json=$(api "Tag not found" "Tag object ${obj_sha} for '${RELEASE_TAG}' is missing" \
		"repos/${UPSTREAM_REPO}/git/tags/${obj_sha}")
	obj_type=$(jq -r '.object.type' <<<"$tag_json")
	obj_sha=$(jq -r '.object.sha' <<<"$tag_json")
done

[[ "$obj_type" == "commit" ]] ||
	fail "Tag does not point at a commit" "'${RELEASE_TAG}' points at a ${obj_type} (${obj_sha})"

commit_json=$(api "Commit not found" "Commit ${obj_sha} for '${RELEASE_TAG}' is missing" \
	"repos/${UPSTREAM_REPO}/commits/${obj_sha}")

sha=$(jq -r '.sha' <<<"$commit_json")
verified=$(jq -r '.commit.verification.verified' <<<"$commit_json")
reason=$(jq -r '.commit.verification.reason' <<<"$commit_json")

[[ "$sha" =~ ^[0-9a-f]{40}$ ]] ||
	fail "Unexpected commit SHA" "'${RELEASE_TAG}' resolved to '${sha}'"

# 3. The commit must carry a signature GitHub can verify.
[[ "$verified" == "true" ]] ||
	fail "Unverified commit" "Commit ${sha} is not a verified signed commit (reason: ${reason})"

# 4. Derive the release branch this tag belongs to.
stable_branch=$(sed -E 's/^polkadot-((un)?stable[0-9]{4}).*/\1/' <<<"$RELEASE_TAG")

# 5. The commit must be reachable from the release branch, and that branch must
#    be protected. Only the release branch is accepted, every
#    release tag must come from its stable or unstable branch. Accepting master would let
#    anyone able to push a tag name any merged master commit as a release.
#
#    Comparing with the branch as base, a reachable commit reads as 'behind',
#    or 'identical' at the tip; 'ahead' or 'diverged' means it is not on that
#    branch.
protected=$(api "Release branch not found" "Branch '${stable_branch}' does not exist in ${UPSTREAM_REPO}" \
	"repos/${UPSTREAM_REPO}/branches/${stable_branch}" --jq '.protected')
[[ "$protected" == "true" ]] ||
	fail "Release branch not protected" "Branch '${stable_branch}' in ${UPSTREAM_REPO} is not protected"

status=$(api "Compare failed" "Could not compare ${sha} against '${stable_branch}' in ${UPSTREAM_REPO}" \
	"repos/${UPSTREAM_REPO}/compare/${stable_branch}...${sha}" --jq '.status')

case "$status" in
identical | behind) ;;
*)
	fail "Ref not on the release branch" \
		"Commit ${sha} is not reachable from protected branch '${stable_branch}' in ${UPSTREAM_REPO} (status: ${status})"
	;;
esac

# 6. Where the caller publishes something (REQUIRE_E2E_GATE), the commit must
#    carry a passing e2e gate verdict.
#
#    release-stable-22 records the gate's result as a commit status on the
#    commit it built. Only a status posted by the release App counts: anyone
#    with status write on polkadot-sdk can post under this context, so statuses
#    from other identities are ignored, neither trusted nor allowed to block.
#    The newest one decides, so a gate re-run that is pending or failed
#    overrides an earlier pass.
#
#    SKIP_E2E_GATE is the operator's explicit override, for releases the gate
#    cannot test (see the scope of the gate in CLAUDE.md).
e2e_gate="not required by this workflow"
if [[ "${REQUIRE_E2E_GATE:-false}" == "true" ]]; then
	if [[ "${SKIP_E2E_GATE:-false}" == "true" ]]; then
		e2e_gate="NOT CHECKED: skipped by the operator (skip_e2e_gate)"
		echo "::warning title=E2E gate check skipped::${RELEASE_TAG} (${sha}) proceeds without a passing e2e gate verdict because skip_e2e_gate is set."
	else
		[[ "${RELEASE_AUTOMATION_APP_BOT_ID:-}" =~ ^[0-9]+$ ]] ||
			fail "E2E gate check not configured" \
				"vars.RELEASE_AUTOMATION_APP_BOT_ID must hold the numeric user id of the release App's bot, got '${RELEASE_AUTOMATION_APP_BOT_ID:-unset}'."

		# Newest first; the gate's statuses are among the last ones posted on a
		# release candidate, so the first page is enough.
		statuses=$(api "Commit statuses not found" "Could not list the commit statuses of ${sha} in ${UPSTREAM_REPO}" \
			"repos/${UPSTREAM_REPO}/commits/${sha}/statuses?per_page=100")
		verdict=$(jq -c --arg context "$E2E_GATE_CONTEXT" --argjson bot "$RELEASE_AUTOMATION_APP_BOT_ID" \
			'[.[] | select(.context == $context and .creator.id == $bot)] | max_by(.id)' <<<"$statuses")
		state=$(jq -r '.state // "missing"' <<<"$verdict")
		run_url=$(jq -r '.target_url // "no run recorded"' <<<"$verdict")
		how="Run release-stable-22 for this rc and wait for the gate, or set skip_e2e_gate if this release cannot be gated."

		case "$state" in
		success) ;;
		missing)
			fail "E2E gate has not run" \
				"Commit ${sha} has no '${E2E_GATE_CONTEXT}' verdict from the release App. ${how}"
			;;
		pending)
			fail "E2E gate still running" \
				"The e2e gate for ${sha} has not finished (${run_url}). ${how}"
			;;
		*)
			fail "E2E gate did not pass" \
				"The newest e2e gate verdict for ${sha} is '${state}' (${run_url}). ${how}"
			;;
		esac
		e2e_gate="passed (${run_url})"
	fi
fi

# 7. Publish the pinned SHA. Downstream jobs check this out instead of the tag
#    name, so the ref cannot change under the pipeline mid-run. Where they need
#    the tag name (S3 paths, tags to push, messages), they use `release_tag`.
{
	echo "sha=${sha}"
	echo "stable_branch=${stable_branch}"
	echo "release_tag=${RELEASE_TAG}"
} >>"$GITHUB_OUTPUT"

cat >>"$GITHUB_STEP_SUMMARY" <<EOF
### Release guard passed

| Check | Result |
| --- | --- |
| Tag | \`${RELEASE_TAG}\` |
| Resolved commit | \`${sha}\` |
| Commit signature | verified by GitHub (${reason}) — not a provenance check |
| Reachable from | protected \`${stable_branch}\` |
| E2E gate | ${e2e_gate} |

Downstream jobs must check out \`${sha}\`, not \`${RELEASE_TAG}\`.
EOF

echo "Guard passed: ${RELEASE_TAG} -> ${sha} (reachable from protected ${stable_branch})"
