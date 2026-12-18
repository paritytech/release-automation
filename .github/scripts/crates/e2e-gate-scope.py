#!/usr/bin/env python3
"""Says whether the e2e gate can execute what a release changes.

The gate (release-stable-22) runs the `polkadot` and `polkadot-parachain`
binaries on a fork of live Westend and, when it is given runtimes, upgrades the
relay chain, Asset Hub and People to them. A crate that none of these is built
from is not executed by the gate, whatever the gate's result.

For a release with binaries that changes nothing: the gate tests the binaries
that ship. A crates-only release ships no binaries, so the gate is worth running
only when it executes a changed crate. This script works that out, so the choice
between `e2e_gate_only` and `skip_e2e_gate` does not have to be a guess.

Changed crates: every crate named in the prdocs of the release (prdoc/<release>),
whatever its bump.

Sides, read from the workspace manifests (`cargo metadata --no-deps`) and from
the crate roots in the checkout the metadata was read in:

  node     What the two node binaries are built from. Runtime crates are not
           followed: a node executes the runtime it finds on the chain, and what
           it links of a runtime crate (chain specs, genesis presets) is not
           what a fork of a live chain runs.
  runtime  What the three runtimes are built from. A runtime is a `no_std`
           build, so a library that does not declare `no_std` cannot be part of
           it and is not followed: that keeps out the client crates a pallet
           names for its tests and tools. Proc macros count with everything
           they are built from, since they write runtime code. A build
           dependency counts but is not followed.

Features are not resolved, so optional dependencies count and dev-dependencies
do not. A crate can therefore be listed on a side although the gate never
reaches it (a pallet the node links for its types, a benchmarking crate). A
crate on neither side is not built into anything the gate runs.

Usage:
  cargo metadata --no-deps --format-version 1 --offline > metadata.json
  e2e-gate-scope.py --metadata metadata.json --prdocs prdoc/<release> --release <release> [--commit <sha>]

Prints `scope=<both|node|runtime|none|no-prdocs>` and a `::notice` for the run
page, and writes the report to $GITHUB_STEP_SUMMARY (to stdout without it).
Requires: PyYAML.
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path

try:
    import yaml
except ImportError:
    sys.exit("PyYAML is required: apt-get install python3-yaml, or pip install pyyaml")

# What the gate runs. Packages, not binaries: `polkadot-parachain` is built from
# the package polkadot-parachain-bin.
NODE_ROOTS = ("polkadot", "polkadot-parachain-bin")
RUNTIME_ROOTS = ("westend-runtime", "asset-hub-westend-runtime", "people-westend-runtime")
# A crate that compiles itself to wasm with this build dependency is a runtime.
WASM_BUILDER = "substrate-wasm-builder"
# `#![no_std]` or `#![cfg_attr(not(feature = "std"), no_std)]` at the crate root.
NO_STD = re.compile(r"^\s*#!\[\s*(?:no_std\b|cfg_attr\([^\]]*\bno_std\b)", re.MULTILINE)
LIBRARY_KINDS = {"lib", "rlib", "dylib", "cdylib", "proc-macro"}

ADVICE = {
    "both": (
        "The gate can execute this change. Run release-stable-22 with `e2e_gate_only`. "
        "Leave `no_runtimes` off where the runtimes of this line are ahead of live Westend "
        "(the newest line, after its spec_version bump): the gate then covers both sides. "
        "With `no_runtimes` it covers the node side only."
    ),
    "node": (
        "The gate can execute this change. Run release-stable-22 with `e2e_gate_only` and `no_runtimes`: "
        "no changed crate is part of a gated runtime, so building the runtimes adds nothing."
    ),
    "runtime": (
        "The gate executes this change only by upgrading its fork to the runtimes of this rc. "
        "Run release-stable-22 with `e2e_gate_only` and without `no_runtimes`. That needs runtimes ahead of "
        "live Westend (the newest line, after its spec_version bump). On a line that cannot do that the gate "
        "cannot test this release: publish with `skip_e2e_gate`."
    ),
    "none": (
        "The gate executes none of the changed crates, so it would pass without testing the change. "
        "Publish with `skip_e2e_gate`."
    ),
    "no-prdocs": "There are no prdocs for this release, so there is nothing to classify.",
}


class Workspace:
    def __init__(self, metadata):
        self.packages = {p["name"]: p for p in metadata["packages"]}
        self._no_std = {}

    def edges(self, name):
        """(dependency, is a build dependency) for every workspace crate `name` is built from."""
        return [
            (d["name"], d["kind"] == "build")
            for d in self.packages[name]["dependencies"]
            if d["kind"] != "dev" and d["name"] in self.packages
        ]

    def is_runtime(self, name):
        return any(d["name"] == WASM_BUILDER and d["kind"] == "build" for d in self.packages[name]["dependencies"])

    def library(self, name):
        for target in self.packages[name].get("targets") or []:
            if LIBRARY_KINDS & set(target.get("kind") or []):
                return target
        return None

    def is_proc_macro(self, name):
        target = self.library(name)
        return bool(target) and "proc-macro" in target["kind"]

    def can_be_no_std(self, name):
        """Whether the crate can be linked into a runtime. A crate root that cannot be read counts."""
        if name not in self._no_std:
            target = self.library(name)
            if target is None:
                self._no_std[name] = False
            else:
                try:
                    self._no_std[name] = bool(NO_STD.search(Path(target["src_path"]).read_text(errors="replace")))
                except OSError:
                    self._no_std[name] = True
        return self._no_std[name]

    def node_side(self):
        seen, todo = set(), list(NODE_ROOTS)
        while todo:
            name = todo.pop()
            if name in seen or self.is_runtime(name):
                continue
            seen.add(name)
            todo.extend(dep for dep, _ in self.edges(name))
        return seen

    def runtime_side(self):
        # linked: followed as part of a runtime. host: followed as part of a proc
        # macro, which covers everything `linked` would follow. counted: build
        # dependencies, on the side without being followed. That set is kept apart
        # from the two that say "already followed": a crate can be a build
        # dependency of one crate and linked by another, and is then followed.
        linked, host, counted = set(), set(), set()
        todo = [(root, False) for root in RUNTIME_ROOTS]
        while todo:
            name, on_host = todo.pop()
            if on_host:
                # Part of a proc macro: runs at build time, std or not.
                if name in host:
                    continue
                host.add(name)
            else:
                if name in linked or name in host:
                    continue
                if not (self.can_be_no_std(name) or self.is_proc_macro(name)):
                    continue
                linked.add(name)
            for dep, build in self.edges(name):
                if build:
                    counted.add(dep)
                else:
                    todo.append((dep, on_host or self.is_proc_macro(name)))
        return linked | host | counted


def changed_crates(prdoc_dir):
    """(number of prdocs, names of the crates they list)."""
    prdocs = sorted(Path(prdoc_dir).glob("pr_*.prdoc")) if Path(prdoc_dir).is_dir() else []
    crates = set()
    for prdoc in prdocs:
        doc = yaml.safe_load(prdoc.read_text()) or {}
        for crate in doc.get("crates") or []:
            if isinstance(crate, dict) and crate.get("name"):
                crates.add(str(crate["name"]))
    return len(prdocs), crates


def classify(metadata, crates):
    workspace = Workspace(metadata)
    missing = [root for root in NODE_ROOTS + RUNTIME_ROOTS if root not in workspace.packages]
    if missing:
        sys.exit(f"The workspace has no crate {', '.join(missing)}: cannot tell what the e2e gate runs on this branch")

    node, runtime = workspace.node_side(), workspace.runtime_side()
    known = crates & workspace.packages.keys()
    return {
        "node": sorted(known & node),
        "runtime": sorted(known & runtime),
        "neither": sorted(known - node - runtime),
        "unknown": sorted(crates - workspace.packages.keys()),
    }


def scope_of(sides):
    if sides["node"] and sides["runtime"]:
        return "both"
    if sides["node"]:
        return "node"
    if sides["runtime"]:
        return "runtime"
    return "none"


def count(n, noun):
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def names(crates):
    return ", ".join(f"`{c}`" for c in crates) if crates else "none"


def report(release, commit, prdocs, crates, sides, scope):
    where = f" on `{commit[:11]}`" if commit else ""
    lines = [f"### E2E gate scope of {release}", ""]
    if scope == "no-prdocs":
        lines += [f"`prdoc/{release}` has no prdocs{where}. {ADVICE[scope]}"]
        return "\n".join(lines) + "\n"

    lines += [
        f"{count(prdocs, 'prdoc')} in `prdoc/{release}`{where} {'names' if prdocs == 1 else 'name'} {count(len(crates), 'crate')}.",
        "",
        "| Side | Crates | Changed in this release |",
        "| --- | --- | --- |",
        f"| Node: built into `polkadot` or `polkadot-parachain` | {len(sides['node'])} | {names(sides['node'])} |",
        f"| Runtime: built into the Westend relay, Asset Hub or People runtime | {len(sides['runtime'])} | {names(sides['runtime'])} |",
        f"| Neither: the gate does not execute them | {len(sides['neither'])} | {names(sides['neither'])} |",
    ]
    if sides["unknown"]:
        lines += [f"| Not in the workspace | {len(sides['unknown'])} | {names(sides['unknown'])} |"]
    lines += [
        "",
        "A crate can be on both sides. Features are not resolved, so a crate can be listed although the gate "
        "does not reach it; a crate under *Neither* is not built into anything the gate runs.",
        "",
        "**Release with binaries:** gated by a normal run of release-stable-22, whatever this says.",
        "",
        f"**Crates-only release:** {ADVICE[scope]}",
    ]
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--metadata", required=True, help="output of `cargo metadata --no-deps --format-version 1`")
    parser.add_argument("--prdocs", required=True, help="the prdoc folder of the release")
    parser.add_argument("--release", required=True, help="release name, e.g. stable2609-1")
    parser.add_argument("--commit", default="", help="commit the tree was read at, for the report")
    args = parser.parse_args()

    prdocs, crates = changed_crates(args.prdocs)
    if prdocs == 0:
        sides, scope = {"node": [], "runtime": [], "neither": [], "unknown": []}, "no-prdocs"
    else:
        sides = classify(json.loads(Path(args.metadata).read_text()), crates)
        scope = scope_of(sides)

    text = report(args.release, args.commit, prdocs, crates, sides, scope)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as out:
            out.write(text)
    else:
        print(text)

    print(f"scope={scope}")
    for side in ("node", "runtime", "neither", "unknown"):
        print(f"{side}={' '.join(sides[side])}")
    # Annotations are plain text: no backticks.
    print(f"::notice title=E2E gate for a crates-only release of {args.release}::{ADVICE[scope].replace('`', '')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
