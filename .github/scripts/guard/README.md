# Guard helpers

`verify-release-ref.sh` keeps its own tag validation instead of using polkadot-sdk's
`lib.sh` (`validate_stable_tag`), and it is the stricter one: it requires the
`polkadot-` prefix and also accepts `polkadot-unstable*` tags. That duplication is deliberate: the guard validates a
tag before the pipeline checks it out, so if it sourced its validation from the
tree at that tag, anyone able to craft a tag could also supply the
`validate_stable_tag` that clears it.

Nothing in here may `source` the checked-out polkadot-sdk tree, and this
directory is exempt from the de-duplication in
paritytech/release-engineering#314.

The guard drops whitespace around the tag before it validates it, because a tag
pasted into the dispatch form often ends in a space, and returns the result as
its `release_tag` output next to `sha`. An expression cannot trim, so a job that
needs the tag name reads `needs.guard.outputs.release_tag` and never the
workflow's own tag input. Whitespace inside a tag is still refused.

A caller that chooses between two tag inputs (`inputs.source_tag || inputs.tag`)
also passes the second as `fallback_tag`. The expression takes a `source_tag`
that holds only a space for a value; the guard verifies the fallback then, and
only then: a tag that is given and malformed halts.

`tests/` holds the guard's tests, run by `.github/workflows/test-guard.yml`:
`test-verify-release-ref.sh` runs the script against a stubbed GitHub API, and
`check-guard-wiring.py` checks that every guarded workflow checks out
polkadot-sdk at the guard's SHA and asserts it first, and that it takes the tag
from the guard (the few places that read a tag input themselves are listed in
its `RAW_TAG_READS`).
