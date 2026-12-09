#!/usr/bin/env python3
"""Tests for ../e2e-gate-scope.py.

Each case writes prdocs for a small made-up workspace and checks which side the
script puts the named crates on. The workspace is described the way
`cargo metadata --no-deps` describes one, with a crate root on disk for every
library, so no cargo is needed.

Usage: python3 .github/scripts/crates/tests/test-e2e-gate-scope.py
Requires: PyYAML (for the script under test).
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "e2e-gate-scope.py"

STD = "pub fn f() {}\n"
NO_STD = '#![cfg_attr(not(feature = "std"), no_std)]\npub fn f() {}\n'
PLAIN_NO_STD = "//! Docs first.\n#![no_std]\n"

# name: (kind of the target, crate root, [(dependency, kind, optional)])
#
#   polkadot ─┬─ node-service ─┬─ client-network
#             │                ├─ shared-primitives          (also in the runtimes)
#             │                ├─ node-build-tool            (build)
#             │                └─ node-test-helper           (dev)
#             └─ westend-runtime                             (not followed from a node)
#   westend-runtime ─┬─ pallet-gated ─┬─ client-rpc ── client-rpc-types   (optional, std only)
#                    │                └─ pallet-test-utils                (dev)
#                    ├─ runtime-macros ─┬─ macro-helper      (proc macro and what it is built from)
#                    │                  └─ macro-codegen ── macro-codegen-internals
#                    ├─ macro-codegen                        (build, and part of the proc macro above)
#                    ├─ pallet-bench                         (optional)
#                    └─ substrate-wasm-builder ── builder-internals       (build: counted, not followed)
#   people-westend-runtime ─┬─ uapi                          (build)
#                           └─ pallet-uapi-user ── uapi ── uapi-types     (the same crate, linked)
#   other-runtime ── pallet-other                            (a runtime the gate does not run)
WORKSPACE = {
    "polkadot": ("bin", STD, [("node-service", None, False), ("westend-runtime", None, True)]),
    "polkadot-parachain-bin": ("bin", STD, [("node-service", None, False), ("asset-hub-westend-runtime", None, False), ("other-runtime", None, False)]),
    "node-service": ("lib", STD, [("client-network", None, False), ("shared-primitives", None, False), ("node-build-tool", "build", False), ("node-test-helper", "dev", False)]),
    "client-network": ("lib", STD, []),
    "node-build-tool": ("lib", STD, []),
    "node-test-helper": ("lib", STD, []),
    "shared-primitives": ("lib", PLAIN_NO_STD, []),
    "westend-runtime": ("lib", NO_STD, [("pallet-gated", None, False), ("shared-primitives", None, False), ("pallet-bench", None, True), ("runtime-macros", None, False), ("macro-codegen", "build", False), ("substrate-wasm-builder", "build", True)]),
    "asset-hub-westend-runtime": ("lib", NO_STD, [("pallet-gated", None, False), ("substrate-wasm-builder", "build", True)]),
    "people-westend-runtime": ("lib", NO_STD, [("shared-primitives", None, False), ("uapi", "build", False), ("pallet-uapi-user", None, False), ("substrate-wasm-builder", "build", True)]),
    "pallet-uapi-user": ("lib", NO_STD, [("uapi", None, False)]),
    "uapi": ("lib", NO_STD, [("uapi-types", None, False)]),
    "uapi-types": ("lib", NO_STD, []),
    "pallet-gated": ("lib", NO_STD, [("client-rpc", None, True), ("pallet-test-utils", "dev", False)]),
    "pallet-bench": ("lib", NO_STD, []),
    "client-rpc": ("lib", STD, [("client-rpc-types", None, False)]),
    "client-rpc-types": ("lib", STD, []),
    "runtime-macros": ("proc-macro", STD, [("macro-helper", None, False), ("macro-codegen", None, False)]),
    "macro-helper": ("lib", STD, []),
    "macro-codegen": ("lib", STD, [("macro-codegen-internals", None, False)]),
    "macro-codegen-internals": ("lib", STD, []),
    "substrate-wasm-builder": ("lib", STD, [("builder-internals", None, False)]),
    "builder-internals": ("lib", STD, []),
    "pallet-test-utils": ("lib", STD, []),
    "other-runtime": ("lib", NO_STD, [("pallet-other", None, False), ("substrate-wasm-builder", "build", True)]),
    "pallet-other": ("lib", NO_STD, []),
}

passes = failures = 0


def metadata(root, workspace=None):
    packages = []
    for name, (kind, source, deps) in (workspace or WORKSPACE).items():
        src = root / "crates" / name / "src" / ("main.rs" if kind == "bin" else "lib.rs")
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_text(source)
        packages.append({
            "name": name,
            "dependencies": [{"name": d, "kind": k, "optional": o} for d, k, o in deps]
            # A crate from the registry, which is not part of the workspace.
            + [{"name": "serde", "kind": None, "optional": False}],
            "targets": [{"kind": [kind], "src_path": str(src)}],
        })
    path = root / "metadata.json"
    path.write_text(json.dumps({"packages": packages}))
    return path


def run(crates, workspace=None, prdocs=1, env=None):
    """Runs the script for a release whose prdocs name `crates`. Returns (exit code, {key: value}, output)."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        folder = root / "prdoc" / "stable2609-1"
        folder.mkdir(parents=True)
        for n in range(prdocs):
            lines = ["title: A change", "doc:", "  - audience: Runtime Dev", "    description: Something.", "crates:"]
            lines += [line for crate in (crates if n == 0 else []) for line in (f"  - name: {crate}", "    bump: none")]
            # Entries with a `name` that are not crates.
            lines += ["host_functions:", "  - name: ext_not_a_crate_version_1", "    description: A host function."]
            (folder / f"pr_{n + 1}.prdoc").write_text("\n".join(lines) + "\n")
        (folder / "notes.txt").write_text("crates:\n  - name: client-network\n")

        run_env = {k: v for k, v in os.environ.items() if k != "GITHUB_STEP_SUMMARY"}
        run_env.update(env(root) if env else {})
        done = subprocess.run(
            [sys.executable, str(SCRIPT), "--metadata", str(metadata(root, workspace)), "--prdocs", str(folder),
             "--release", "stable2609-1", "--commit", "1" * 40],
            capture_output=True, text=True, env=run_env,
        )
        values = dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line and not line.startswith("::"))
        summary = (root / "summary.md").read_text() if (root / "summary.md").exists() else ""
        return done.returncode, values, done.stdout + done.stderr + summary


def check(name, crates, scope, node="", runtime="", neither="", unknown="", **kwargs):
    global passes, failures
    code, got, output = run(crates, **kwargs)
    want = {"scope": scope, "node": node, "runtime": runtime, "neither": neither, "unknown": unknown}
    wrong = {k: (got.get(k), v) for k, v in want.items() if got.get(k) != v}
    if code != 0 or wrong:
        failures += 1
        print(f"FAIL  - {name}")
        if code != 0:
            print(f"          exit {code}: {output.strip()[-300:]}")
        for key, (g, w) in wrong.items():
            print(f"          {key}: {g!r}, expected {w!r}")
    else:
        passes += 1
        print(f"ok    - {name}")


def expect(name, condition, detail=""):
    global passes, failures
    if condition:
        passes += 1
        print(f"ok    - {name}")
    else:
        failures += 1
        print(f"FAIL  - {name}{': ' + detail if detail else ''}")


# --- which scope ---------------------------------------------------------------

check("a client crate is on the node side", ["client-network"], "node", node="client-network")
check("a pallet of a gated runtime is on the runtime side", ["pallet-gated"], "runtime", runtime="pallet-gated")
check("a crate used by both is on both sides", ["shared-primitives"], "both", node="shared-primitives", runtime="shared-primitives")
check("one crate on each side gives both", ["client-network", "pallet-gated"], "both", node="client-network", runtime="pallet-gated")
check("a pallet of a runtime the gate does not run is on neither", ["pallet-other"], "none", neither="pallet-other")
check("the other runtime itself is on neither", ["other-runtime"], "none", neither="other-runtime")
check("a gated runtime is on the runtime side, not on the node's", ["westend-runtime"], "runtime", runtime="westend-runtime")
check("the node binary's own crate is on the node side", ["polkadot"], "node", node="polkadot")
check("a crate on neither side does not hide one that is", ["pallet-other", "client-network"], "node", node="client-network", neither="pallet-other")

# --- node side -----------------------------------------------------------------

check("a node is not followed into a runtime it links", ["pallet-gated", "pallet-bench"], "runtime", runtime="pallet-bench pallet-gated")
check("a build dependency of the node counts", ["node-build-tool"], "node", node="node-build-tool")
check("a dev-dependency of the node does not count", ["node-test-helper"], "none", neither="node-test-helper")

# --- runtime side --------------------------------------------------------------

check("a std-only crate behind an optional dependency of a pallet is not runtime side",
      ["client-rpc", "client-rpc-types"], "none", neither="client-rpc client-rpc-types")
check("an optional no_std dependency of a runtime counts", ["pallet-bench"], "runtime", runtime="pallet-bench")
check("a proc macro counts, with what it is built from", ["runtime-macros", "macro-helper"], "runtime", runtime="macro-helper runtime-macros")
check("a build dependency of a runtime counts but is not followed",
      ["substrate-wasm-builder", "builder-internals"], "runtime", runtime="substrate-wasm-builder", neither="builder-internals")
check("a build dependency that a pallet also links is followed",
      ["uapi", "uapi-types"], "runtime", runtime="uapi uapi-types")
check("a build dependency that is also part of a proc macro is followed",
      ["macro-codegen", "macro-codegen-internals"], "runtime", runtime="macro-codegen macro-codegen-internals")
check("a dev-dependency of a pallet does not count", ["pallet-test-utils"], "none", neither="pallet-test-utils")

with tempfile.TemporaryDirectory() as tmp:
    # The crate root of pallet-gated is gone: it still counts.
    root = Path(tmp)
    folder = root / "prdoc" / "stable2609-1"
    folder.mkdir(parents=True)
    (folder / "pr_1.prdoc").write_text("title: t\ncrates:\n  - name: pallet-gated\n    bump: patch\n")
    meta = metadata(root)
    (root / "crates" / "pallet-gated" / "src" / "lib.rs").unlink()
    done = subprocess.run([sys.executable, str(SCRIPT), "--metadata", str(meta), "--prdocs", str(folder), "--release", "stable2609-1"],
                          capture_output=True, text=True, env={k: v for k, v in os.environ.items() if k != "GITHUB_STEP_SUMMARY"})
    expect("a crate whose root cannot be read still counts", "scope=runtime" in done.stdout.splitlines(), done.stdout[-200:] + done.stderr[-200:])

# --- prdocs --------------------------------------------------------------------

check("a crate that is not in the workspace is reported, not classified",
      ["no-such-crate", "client-network"], "node", node="client-network", unknown="no-such-crate")
check("only crates that are not in the workspace: nothing the gate executes", ["no-such-crate"], "none", unknown="no-such-crate")
check("prdocs that name no crate: nothing the gate executes", [], "none")
check("no prdocs: nothing to classify", [], "no-prdocs", prdocs=0)
check("host functions and other files in the folder are not read as crates", ["pallet-other"], "none", neither="pallet-other", prdocs=3)

with tempfile.TemporaryDirectory() as tmp:
    done = subprocess.run([sys.executable, str(SCRIPT), "--metadata", str(metadata(Path(tmp))), "--prdocs", str(Path(tmp) / "nowhere"),
                           "--release", "stable2609-1"], capture_output=True, text=True,
                          env={k: v for k, v in os.environ.items() if k != "GITHUB_STEP_SUMMARY"})
    expect("a missing prdoc folder: nothing to classify", done.returncode == 0 and "scope=no-prdocs" in done.stdout.splitlines(), done.stderr[-200:])

# --- output --------------------------------------------------------------------

code, got, output = run(["client-network"])
expect("the advice for the node side names both inputs", "::notice title=E2E gate for a crates-only release of stable2609-1::" in output
       and "e2e_gate_only and no_runtimes" in output, output[-300:])
code, got, output = run(["pallet-other"])
expect("the advice for neither side is skip_e2e_gate", "Publish with skip_e2e_gate" in output, output[-300:])
code, got, output = run(["pallet-gated"])
expect("the advice for the runtime side says when it cannot be gated", "without no_runtimes" in output and "skip_e2e_gate" in output, output[-300:])
code, got, output = run(["pallet-gated", "client-network", "pallet-other"], env=lambda root: {"GITHUB_STEP_SUMMARY": str(root / "summary.md")})
expect("the report goes to the step summary", "### E2E gate scope of stable2609-1" in output and "on `11111111111`" in output
       and "| Neither: the gate does not execute them | 1 | `pallet-other` |" in output, output[-400:])

# --- a branch the roots are missing from -----------------------------------------

without_people = {k: v for k, v in WORKSPACE.items() if k != "people-westend-runtime"}
code, got, output = run(["client-network"], workspace=without_people)
expect("a workspace without one of the gated crates fails and says which", code != 0 and "people-westend-runtime" in output, f"exit {code}: {output[-200:]}")

print()
print(f"{passes} passed, {failures} failed")
sys.exit(1 if failures else 0)
