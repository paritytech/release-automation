#!/usr/bin/env bash
#
# Unit tests for ../verify-release-ref.sh. Each case builds a fake polkadot-sdk
# API from fixtures (see fake-gh), runs the guard against it, and checks that it
# passed or halted with the expected error title.
#
# Usage: .github/scripts/guard/tests/test-verify-release-ref.sh
# Requires: bash, jq.

set -uo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
guard="${here}/../verify-release-ref.sh"
repo="repos/paritytech/polkadot-sdk"

readonly COMMIT_SHA="1111111111111111111111111111111111111111"
readonly TAG_OBJECT_SHA="2222222222222222222222222222222222222222"

# The e2e gate verdict (step 6 of the guard): the release App's bot, and
# somebody else who can also post commit statuses on polkadot-sdk.
readonly APP_BOT_ID=187407115
readonly OTHER_ID=4242
readonly GATE_STATUSES="repos/paritytech/polkadot-sdk/commits/${COMMIT_SHA}/statuses?per_page=100"

failures=0
passes=0

# --- fixture builders --------------------------------------------------------

new_case() {
	case_dir=$(mktemp -d)
	mkdir -p "${case_dir}/fixtures" "${case_dir}/bin"
	ln -s "${here}/fake-gh" "${case_dir}/bin/gh"
	: >"${case_dir}/fixtures/calls"
	gate_env=()
}

fixture() { # fixture <api path> <json body>
	mkdir -p "$(dirname "${case_dir}/fixtures/$1")"
	printf '%s\n' "$2" >"${case_dir}/fixtures/$1.json"
}

fixture_error() { # fixture_error <api path> <stderr text>
	mkdir -p "$(dirname "${case_dir}/fixtures/$1")"
	printf '%s\n' "$2" >"${case_dir}/fixtures/$1.error"
}

lightweight_tag() { # lightweight_tag <tag> [object type]
	fixture "${repo}/git/ref/tags/$1" \
		"{\"ref\":\"refs/tags/$1\",\"object\":{\"type\":\"${2:-commit}\",\"sha\":\"${COMMIT_SHA}\"}}"
}

annotated_tag() { # annotated_tag <tag>
	fixture "${repo}/git/ref/tags/$1" \
		"{\"ref\":\"refs/tags/$1\",\"object\":{\"type\":\"tag\",\"sha\":\"${TAG_OBJECT_SHA}\"}}"
	fixture "${repo}/git/tags/${TAG_OBJECT_SHA}" \
		"{\"sha\":\"${TAG_OBJECT_SHA}\",\"object\":{\"type\":\"commit\",\"sha\":\"${COMMIT_SHA}\"}}"
}

commit() { # commit <verified true|false> <reason>
	fixture "${repo}/commits/${COMMIT_SHA}" \
		"{\"sha\":\"${COMMIT_SHA}\",\"commit\":{\"verification\":{\"verified\":$1,\"reason\":\"$2\"}}}"
}

branch() { # branch <name> <protected true|false>
	fixture "${repo}/branches/$1" "{\"name\":\"$1\",\"protected\":$2}"
}

compare() { # compare <branch> <status>
	fixture "${repo}/compare/$1...${COMMIT_SHA}" "{\"status\":\"$2\"}"
}

# A tag that should pass: verified commit, reachable from its protected branch.
valid_release() { # valid_release <tag> <branch>
	lightweight_tag "$1"
	commit true valid
	branch "$2" true
	compare "$2" behind
}

# The caller publishes, so the guard must find a passing e2e gate verdict.
require_gate() { # require_gate [bot id, "unset" to leave the variable out]
	gate_env=("REQUIRE_E2E_GATE=true")
	[[ "${1-}" == "unset" ]] || gate_env+=("RELEASE_AUTOMATION_APP_BOT_ID=${1-$APP_BOT_ID}")
}

skip_gate() { gate_env+=("SKIP_E2E_GATE=true"); }

# The second tag input of a caller that chooses between two (see release-guard.yml).
# It rides in gate_env, which holds whatever a case adds to the guard's environment.
fallback_tag() { gate_env+=("FALLBACK_TAG=$1"); }

# gate_statuses "<status id> <creator id> <state> [context]"...
# The commit's statuses, newest first as the API lists them.
gate_statuses() {
	local json="[]" entry id creator state context
	for entry in "$@"; do
		read -r id creator state context <<<"$entry"
		json=$(jq -c --argjson id "$id" --argjson creator "$creator" --arg state "$state" \
			--arg context "${context:-release/e2e-gate}" \
			'. + [{id: $id, state: $state, context: $context, target_url: "https://example.test/run", creator: {id: $creator}}]' <<<"$json")
	done
	fixture "$GATE_STATUSES" "$json"
}

# --- runner ------------------------------------------------------------------

# run_guard <tag> [RELEASES_ON value, "unset" to leave it out]
run_guard() {
	local releases_on=${2-true}
	: >"${case_dir}/output" >"${case_dir}/summary"
	local -a env=(
		"PATH=${case_dir}/bin:${PATH}"
		"FAKE_GH_FIXTURES=${case_dir}/fixtures"
		"GITHUB_OUTPUT=${case_dir}/output"
		"GITHUB_STEP_SUMMARY=${case_dir}/summary"
		"RELEASE_TAG=$1"
	)
	[[ "$releases_on" != "unset" ]] && env+=("RELEASES_ON=${releases_on}")
	# Expanded this way so an empty array is not an unbound variable on bash < 4.4.
	env+=(${gate_env[@]+"${gate_env[@]}"})
	env -i HOME="$HOME" "${env[@]}" bash "$guard" >"${case_dir}/stdout" 2>"${case_dir}/stderr"
}

ok() {
	passes=$((passes + 1))
	echo "ok    - $1"
}

not_ok() {
	failures=$((failures + 1))
	echo "FAIL  - $1"
	echo "        $2"
	sed 's/^/        | /' "${case_dir}/stderr"
}

# expect_pass <name> <tag> <expected branch>
expect_pass() {
	local name=$1 tag=$2 want_branch=$3
	if ! run_guard "$tag"; then
		not_ok "$name" "expected the guard to pass, it halted"
	elif ! grep -qx "sha=${COMMIT_SHA}" "${case_dir}/output"; then
		not_ok "$name" "expected sha=${COMMIT_SHA} in GITHUB_OUTPUT, got: $(tr '\n' ' ' <"${case_dir}/output")"
	elif ! grep -qx "stable_branch=${want_branch}" "${case_dir}/output"; then
		not_ok "$name" "expected stable_branch=${want_branch} in GITHUB_OUTPUT, got: $(tr '\n' ' ' <"${case_dir}/output")"
	elif ! grep -qx "release_tag=${tag}" "${case_dir}/output"; then
		not_ok "$name" "expected release_tag=${tag} in GITHUB_OUTPUT, got: $(tr '\n' ' ' <"${case_dir}/output")"
	else
		ok "$name"
	fi
	rm -rf "$case_dir"
}

# expect_halt <name> <tag> <expected ::error title> [RELEASES_ON] [no-api]
expect_halt() {
	local name=$1 tag=$2 title=$3 releases_on=${4-true} no_api=${5-}
	if run_guard "$tag" "$releases_on"; then
		not_ok "$name" "expected the guard to halt with '${title}', it passed"
	elif ! grep -qF "::error title=${title}::" "${case_dir}/stderr"; then
		not_ok "$name" "expected error title '${title}'"
	elif [[ -s "${case_dir}/output" ]]; then
		not_ok "$name" "halted but still wrote outputs: $(tr '\n' ' ' <"${case_dir}/output")"
	elif [[ "$no_api" == "no-api" && -s "${case_dir}/fixtures/calls" ]]; then
		not_ok "$name" "expected to halt before any API call, called: $(tr '\n' ' ' <"${case_dir}/fixtures/calls")"
	else
		ok "$name"
	fi
	rm -rf "$case_dir"
}

# --- cases -------------------------------------------------------------------

new_case
valid_release polkadot-stable2609-rc2 stable2609
expect_pass "valid rc tag on its protected stable branch passes" polkadot-stable2609-rc2 stable2609

new_case
valid_release polkadot-stable2509-3 stable2509
compare stable2509 identical
expect_pass "patch release tag at the branch tip passes" polkadot-stable2509-3 stable2509

new_case
valid_release polkadot-unstable2604-rc5 unstable2604
expect_pass "unstable rc tag on its protected unstable branch passes" polkadot-unstable2604-rc5 unstable2604

new_case
annotated_tag polkadot-stable2609-rc1
commit true valid
branch stable2609 true
compare stable2609 behind
expect_pass "annotated tag is dereferenced to its commit" polkadot-stable2609-rc1 stable2609

new_case
valid_release polkadot-stable2609-rc2 stable2609
expect_halt "RELEASES_ON=false halts" polkadot-stable2609-rc2 "Releases are disabled" false no-api

new_case
valid_release polkadot-stable2609-rc2 stable2609
expect_halt "RELEASES_ON unset halts" polkadot-stable2609-rc2 "Releases are disabled" unset no-api

new_case
valid_release polkadot-stable2609-rc2 stable2609
commit false unsigned
expect_halt "commit without a verified signature halts" polkadot-stable2609-rc2 "Unverified commit"

new_case
valid_release polkadot-stable2609-rc1 stable2609
compare stable2609 diverged
expect_halt "tag off its stable branch (diverged, e.g. tagged on master) halts" \
	polkadot-stable2609-rc1 "Ref not on the release branch"

new_case
valid_release polkadot-stable2609-rc2 stable2609
compare stable2609 ahead
expect_halt "tag ahead of its stable branch halts" polkadot-stable2609-rc2 "Ref not on the release branch"

new_case
valid_release polkadot-stable2609-rc2 stable2609
branch stable2609 false
expect_halt "unprotected release branch halts" polkadot-stable2609-rc2 "Release branch not protected"

new_case
lightweight_tag polkadot-stable7777-rc3
commit true valid
expect_halt "missing release branch halts" polkadot-stable7777-rc3 "Release branch not found"

# Only whitespace around the tag is dropped (see below): inside it, alone, or
# around a tag that is malformed without it, it halts like the rest.
for hostile in 'stable2609; rm -rf /' 'master' 'stable2606' 'polkadot-stable2609-rc' \
	'polkadot-stable2609 -rc2' '   ' 'stable2609 ' $'polkadot-stable2609-rc2\nmaster' \
	'refs/tags/polkadot-stable2609-rc2' '../polkadot-stable2609' \
	'unstable2604' 'polkadot-unstable-bulletin-support-v1' 'polkadot-ununstable2604-rc1'; do
	new_case
	expect_halt "malformed tag $(printf '%q' "$hostile") halts before any API call" "$hostile" "Invalid release tag" true no-api
done

# Whitespace around the tag, as left by pasting it into the dispatch form, is
# dropped: the guard verifies the tag without it and hands that back, saying so
# in a notice. The fixtures only know the clean tag, so a pass means the API was
# asked for that. The outputs are compared as a whole: nothing of the whitespace
# may reach GITHUB_OUTPUT, where a line break would start another output.
for padded in 'polkadot-stable2609-rc2 ' ' polkadot-stable2609-rc2' $'polkadot-stable2609-rc2\t' $'\r\n polkadot-stable2609-rc2 \r\n'; do
	name="tag given with whitespace ($(printf '%q' "$padded")) is verified and returned without it"
	new_case
	valid_release polkadot-stable2609-rc2 stable2609
	if ! run_guard "$padded"; then
		not_ok "$name" "expected the guard to pass, it halted"
	elif [[ "$(<"${case_dir}/output")" != "sha=${COMMIT_SHA}"$'\n'"stable_branch=stable2609"$'\n'"release_tag=polkadot-stable2609-rc2" ]]; then
		not_ok "$name" "expected the outputs of the clean tag and nothing else, got: $(tr '\n' ' ' <"${case_dir}/output")"
	elif ! grep -qxF "::notice title=Whitespace removed from the release tag::The tag was given with leading or trailing whitespace. 'polkadot-stable2609-rc2' is used." "${case_dir}/stdout"; then
		not_ok "$name" "expected a notice about the removed whitespace"
	else
		ok "$name"
	fi
	rm -rf "$case_dir"
done

new_case
valid_release polkadot-stable2609-rc2 stable2609
if run_guard polkadot-stable2609-rc2 && ! grep -qF "::notice" "${case_dir}/stdout"; then
	ok "a tag given without whitespace gets no notice"
else
	not_ok "a tag given without whitespace gets no notice" "expected a plain pass with no notice"
fi
rm -rf "$case_dir"

# A caller with an optional tag input passes `inputs.optional || inputs.other`.
# An optional input that holds only whitespace passes for a value there, so the
# guard gets it as the tag, with the other input as the fallback. It verifies
# the fallback then, and only then.
for blank in ' ' $'\t ' $' \r\n'; do
	name="tag holding only whitespace ($(printf '%q' "$blank")) falls back to the caller's other tag"
	new_case
	valid_release polkadot-stable2609-rc2 stable2609
	fallback_tag ' polkadot-stable2609-rc2'
	if ! run_guard "$blank"; then
		not_ok "$name" "expected the guard to pass, it halted"
	elif [[ "$(<"${case_dir}/output")" != "sha=${COMMIT_SHA}"$'\n'"stable_branch=stable2609"$'\n'"release_tag=polkadot-stable2609-rc2" ]]; then
		not_ok "$name" "expected the outputs of the fallback tag and nothing else, got: $(tr '\n' ' ' <"${case_dir}/output")"
	elif ! grep -qxF "::notice title=Tag input with only whitespace ignored::An optional tag input held nothing but whitespace and counts as not given. 'polkadot-stable2609-rc2' is verified." "${case_dir}/stdout"; then
		not_ok "$name" "expected a notice that the fallback tag is verified"
	else
		ok "$name"
	fi
	rm -rf "$case_dir"
done

name="a tag that is given is verified, and the fallback is not looked at"
new_case
valid_release polkadot-stable2609-rc2 stable2609
fallback_tag polkadot-stable7777-rc3
if ! run_guard polkadot-stable2609-rc2; then
	not_ok "$name" "expected the guard to pass, it halted"
elif ! grep -qx "release_tag=polkadot-stable2609-rc2" "${case_dir}/output"; then
	not_ok "$name" "expected release_tag=polkadot-stable2609-rc2, got: $(tr '\n' ' ' <"${case_dir}/output")"
elif grep -q "stable7777" "${case_dir}/fixtures/calls" || grep -qF "::notice" "${case_dir}/stdout"; then
	not_ok "$name" "the fallback was used although the tag was given"
else
	ok "$name"
fi
rm -rf "$case_dir"

# The fallback is no second chance for a tag that was given and is malformed.
new_case
valid_release polkadot-stable2609-rc2 stable2609
fallback_tag polkadot-stable2609-rc2
expect_halt "a malformed tag halts although the fallback is valid" 'stable2609' "Invalid release tag" true no-api

new_case
fallback_tag 'master'
expect_halt "a malformed fallback halts" ' ' "Invalid release tag" true no-api

new_case
fallback_tag '  '
expect_halt "tag and fallback both holding only whitespace halt" ' ' "Invalid release tag" true no-api

new_case
expect_halt "nonexistent tag halts" polkadot-stable2609-rc9 "Tag not found"

new_case
lightweight_tag polkadot-stable2609-rc2 tree
expect_halt "tag pointing at a tree halts" polkadot-stable2609-rc2 "Tag does not point at a commit"

new_case
fixture_error "${repo}/git/ref/tags/polkadot-stable2609-rc2" "Server Error (HTTP 500)"
expect_halt "5xx is reported as an API error, not a missing tag" polkadot-stable2609-rc2 "GitHub API error"

new_case
valid_release polkadot-stable2609-rc2 stable2609
fixture_error "${repo}/branches/stable2609" "API rate limit exceeded (HTTP 403)"
expect_halt "rate limit is reported as an API error, not a missing branch" polkadot-stable2609-rc2 "GitHub API error"

# --- e2e gate verdict --------------------------------------------------------

new_case
valid_release polkadot-stable2609-rc2 stable2609
if ! run_guard polkadot-stable2609-rc2; then
	not_ok "a caller that does not require the gate passes without a verdict" "expected the guard to pass, it halted"
elif grep -q "statuses" "${case_dir}/fixtures/calls"; then
	not_ok "a caller that does not require the gate passes without a verdict" "the commit statuses were read although the gate is not required"
else
	ok "a caller that does not require the gate passes without a verdict"
fi
rm -rf "$case_dir"

new_case
valid_release polkadot-stable2609-rc2 stable2609
require_gate
gate_statuses "20 ${APP_BOT_ID} success" "10 ${APP_BOT_ID} pending"
expect_pass "passing verdict from the release App passes" polkadot-stable2609-rc2 stable2609

new_case
valid_release polkadot-stable2609-rc2 stable2609
require_gate
gate_statuses
expect_halt "commit without any status halts" polkadot-stable2609-rc2 "E2E gate has not run"

new_case
valid_release polkadot-stable2609-rc2 stable2609
require_gate
gate_statuses "10 ${APP_BOT_ID} pending"
expect_halt "pending verdict halts" polkadot-stable2609-rc2 "E2E gate still running"

new_case
valid_release polkadot-stable2609-rc2 stable2609
require_gate
gate_statuses "20 ${APP_BOT_ID} failure" "10 ${APP_BOT_ID} pending"
expect_halt "failed verdict halts" polkadot-stable2609-rc2 "E2E gate did not pass"

new_case
valid_release polkadot-stable2609-rc2 stable2609
require_gate
gate_statuses "20 ${APP_BOT_ID} error" "10 ${APP_BOT_ID} pending"
expect_halt "error verdict (cancelled or timed out gate) halts" polkadot-stable2609-rc2 "E2E gate did not pass"

new_case
valid_release polkadot-stable2609-rc2 stable2609
require_gate
gate_statuses "10 ${OTHER_ID} success"
expect_halt "passing verdict from another identity does not count" polkadot-stable2609-rc2 "E2E gate has not run"

new_case
valid_release polkadot-stable2609-rc2 stable2609
require_gate
gate_statuses "10 ${APP_BOT_ID} success some/other-check"
expect_halt "the App's status under another context does not count" polkadot-stable2609-rc2 "E2E gate has not run"

new_case
valid_release polkadot-stable2609-rc2 stable2609
require_gate
gate_statuses "40 ${APP_BOT_ID} failure" "30 ${APP_BOT_ID} pending" "20 ${APP_BOT_ID} success" "10 ${APP_BOT_ID} pending"
expect_halt "a failed re-run overrides an earlier pass" polkadot-stable2609-rc2 "E2E gate did not pass"

new_case
valid_release polkadot-stable2609-rc2 stable2609
require_gate
gate_statuses "30 ${APP_BOT_ID} pending" "20 ${APP_BOT_ID} success" "10 ${APP_BOT_ID} pending"
expect_halt "a running re-run overrides an earlier pass" polkadot-stable2609-rc2 "E2E gate still running"

new_case
valid_release polkadot-stable2609-rc2 stable2609
require_gate
gate_statuses "30 ${OTHER_ID} failure" "20 ${APP_BOT_ID} success" "10 ${APP_BOT_ID} pending"
expect_pass "another identity's failure above the App's pass is ignored" polkadot-stable2609-rc2 stable2609

new_case
valid_release polkadot-stable2609-rc2 stable2609
require_gate
gate_statuses "30 ${OTHER_ID} success" "20 ${APP_BOT_ID} failure"
expect_halt "another identity's pass above the App's failure is ignored" polkadot-stable2609-rc2 "E2E gate did not pass"

new_case
valid_release polkadot-stable2609-rc2 stable2609
require_gate unset
gate_statuses "20 ${APP_BOT_ID} success"
expect_halt "required gate without the bot id variable halts" polkadot-stable2609-rc2 "E2E gate check not configured"

new_case
valid_release polkadot-stable2609-rc2 stable2609
require_gate "ptech-polkadotsdk-release-writer[bot]"
gate_statuses "20 ${APP_BOT_ID} success"
expect_halt "bot id variable holding a login instead of an id halts" polkadot-stable2609-rc2 "E2E gate check not configured"

new_case
valid_release polkadot-stable2609-rc2 stable2609
require_gate
fixture_error "$GATE_STATUSES" "Server Error (HTTP 500)"
expect_halt "5xx while reading the verdict is an API error, not a pass" polkadot-stable2609-rc2 "GitHub API error"

new_case
valid_release polkadot-stable2609-rc2 stable2609
require_gate
skip_gate
gate_statuses "20 ${APP_BOT_ID} failure"
if ! run_guard polkadot-stable2609-rc2; then
	not_ok "skip_e2e_gate passes without reading the verdict" "expected the guard to pass, it halted"
elif grep -q "statuses" "${case_dir}/fixtures/calls"; then
	not_ok "skip_e2e_gate passes without reading the verdict" "the commit statuses were read although the check is skipped"
elif ! grep -qF "::warning title=E2E gate check skipped::" "${case_dir}/stdout"; then
	not_ok "skip_e2e_gate passes without reading the verdict" "expected a warning annotation about the skipped check"
elif ! grep -qF "skipped by the operator" "${case_dir}/summary"; then
	not_ok "skip_e2e_gate passes without reading the verdict" "expected the skip in the step summary"
else
	ok "skip_e2e_gate passes without reading the verdict"
fi
rm -rf "$case_dir"

new_case
valid_release polkadot-stable2609-rc2 stable2609
gate_env=("SKIP_E2E_GATE=true")
if run_guard polkadot-stable2609-rc2 && ! grep -qF "::warning" "${case_dir}/stdout"; then
	ok "skip_e2e_gate without a required gate changes nothing"
else
	not_ok "skip_e2e_gate without a required gate changes nothing" "expected a plain pass with no warning"
fi
rm -rf "$case_dir"

new_case
valid_release polkadot-stable2609-rc2 stable2609
require_gate
gate_statuses "20 ${APP_BOT_ID} success"
compare stable2609 diverged
expect_halt "a passing verdict does not excuse a tag off its branch" polkadot-stable2609-rc2 "Ref not on the release branch"

echo
echo "${passes} passed, ${failures} failed"
((failures == 0))
