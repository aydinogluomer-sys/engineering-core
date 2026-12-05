# Optional hybrid runtime

Run the capability probe with a trusted CPython 3.10 or newer and the absolute path to the installed entry point.

```text
<python> -I <absolute-skill-path>/runtime/cli.py capabilities --project-root <absolute-project-path>
```

For automation, use `--request` and supply one UTF-8 JSON document on stdin. For example, `{"schema_version":1,"operation":"capabilities","arguments":{}}` probes the current process without selecting a project. Machine requests print one JSON object with separate operation and verification statuses. A successful probe returns `OK` and `UNVERIFIED`. Git PATH matches are advisory. SQLite discovery exercises an in-memory connection. The host still determines execution authority and specialist tool availability.

| CLI exit code | Meaning |
|---|---|
| 0 | Operation succeeded, or a verification command returned `VERIFIED` |
| 2 | Invalid request |
| 3 | Denied operation or blocked verification |
| 4 | Failed verification |
| 5 | Unavailable or timed-out operation, or incomplete verification |
| 6 | Internal error |

The envelope's `process_exit_code` describes an observed child exit when available. Reserved operations with no installed handler report `UNAVAILABLE`. When Python is unavailable, use the skill's native path and report any missing mandatory evidence in the completion status.

## Local state

Use `state init --project-root <absolute-project-path>` to create a worktree-scoped SQLite store under the platform user's state directory. Use `state show` with the same project root to read its revision and compact state. Reading a missing database reports `UNAVAILABLE` and creates no database. An explicit `--state-root` selects a trusted local directory outside the checkout.

Send a `state update` JSON request with `project_root`, the last observed `expected_revision`, and the replacement `payload`. An outdated revision reports `CONFLICT`. The in-process store also supports writer fencing and versioned state export. Keep transcripts and secrets outside compact state.

## Host-owned execution

An in-process host integration can call `runtime.runner.run` with an allowlist of executable digests and `runtime.approval.ApprovalGate` as its authorization callback. The host provides current classification, enforcement and exact grants. High and critical classifications require human authority. The standalone CLI reports `BLOCKED` for `run` because the request format cannot attest to host authority.

The runner reports observed child exit and bounded diagnostics with best-effort credential redaction. The host still provides process, filesystem and network isolation, including controls over interpreter dependencies. Termination covers the direct process on Windows or when unreaped process-group tracking is unavailable. Other supported POSIX hosts terminate the process group. Commands requiring a confirmed complete descendant boundary are denied.

## Candidate evidence

`runtime.evidence.EvidenceSession` captures pre-run and post-run snapshots using a trusted local Git executable. It covers HEAD, the staged index, tracked and non-ignored untracked worktree bytes, and explicitly bound spec, policy, check configuration and oracle files. It compares the current candidate with both observations and checks the redacted output bytes against the receipt's digest. Evidence that is stale or missing stays ineligible for semantic verification.

The session authenticator detects receipt changes within the host session. SQLite can retain observation metadata and the output digest. Reading it later returns a stored claim that requires fresh reconciliation. The host supplies actor provenance and independent test or review findings. A current exit code leaves those obligations to the verifier.

The local snapshot currently requires a regular Git worktree with a physical `.git` directory. Linked worktrees, submodules and symlink inputs require a host-provided evidence path. Pre/post observations do not prevent modifications that occur and are reverted during the command. The host is responsible for isolation and for dependencies beyond the captured worktree and declared inputs.

## Launchers, handoffs and gates

Set `ENGINEERING_CORE_PYTHON` to a host-trusted absolute Python executable. Run `sh /absolute/package/bin/engineering-core capabilities` on Linux or macOS, or invoke `bin/engineering-core.ps1 capabilities` with PowerShell on Windows. Both launchers pass arguments to isolated Python and preserve its exit code. The direct Python entry point remains available.

`handoff export --project-root /absolute/worktree` returns versioned compact state for review. The recipient must reconcile the worktree, revision and evidence references. Standalone handoff import is unavailable.

Within a trusted integration, `runtime.continuity.reconcile_handoff` validates an exported proposal against the established project identity, current revision, candidate and original specification. Callers supply independent provenance verification. Reconciliation returns an unverified proposal and leaves active state, writer ownership and approval records untouched. The same module records selected context ranges with source hashes and bounded byte/line accounting. It checks normalized Team dependency graphs and declared path overlaps. The host must check filesystem aliases and isolate concurrent writers.

Trusted integrations can evaluate phase and release policy with `runtime.gate.evaluate_gate`. A protected adapter supplies candidates and authenticated semantic results. Release policy also requires coverage, a negative control, integration proof, protected CI, independent QA and a distinct audit. The repository evaluator supports protected test and negative checks. The standalone `gate` and `verify` commands return `BLOCKED` without trusted host policy and proof adapters.

Host integrations can opt in to `runtime.telemetry` on an existing local state store. The sink retains at most 256 rows of fixed operation and status values, duration and observed numeric counters. Aggregate output leaves unknown counters null. Collection is disabled by default and has no effect on phase or release decisions.
