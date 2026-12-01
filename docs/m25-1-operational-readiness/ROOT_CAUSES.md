# M25.1 — Root causes

- UI-80 stale version/fence: brief prepared before lease acquisition; acquire bumps status_version AND lease_fence; request_input/resume bump status_version; no read tool; heartbeat/submit omitted lease_fence. Fix: `task.get` (own task, live lease, RUNNING/AWAITING_INSTRUCTION only) + fence projection. Not a heartbeat bump (heartbeat does not change status_version; identical heartbeat args are replayed by the shim key).
- UI-83 stale result ref: submit stored free dicts; no ownership/sync/hash checks. Fix: validate file refs (exists in this investigation workspace, path/sha match), first backend capture = provenance anchor, foreign-session revision accepted as `adopted_implicitly`.
- UI-84: frontend rendered only {kind:file,id}. Fix: also revision_id, explicit states, sha mismatch warning.
- UI-77: interrupt() did not cascade to advisor invocations; advisor dispatch skipped the stop check. Fix: refuse new external-effect calls when INTERRUPT_REQUESTED/terminal, RUNNING invocations of dead sessions -> needs_review (claims untouched). Residual window documented (SESSION-RUNNER.md).
- P0 disclosure (L0.3, PARTIAL on HEAD): BridgeInvestigator context carried restricted-sample ids/hashes/strings; consume guard lacked the envelope-ceiling comparison. Fix: shared predicate + final-prompt remediation gate + omission semantics (see ARCHITECTURE_DECISIONS).
- Typst test failures: snap typst reports 0.15.1 but cannot read pytest tmp paths; `--version` check passes. Fix: pinned default in make test-backend, real tmp-dir compile in check-typst.sh.
- Integration regressions caught only by the full suite: context builder raising on unknown policy / missing inventory (breaks tool availability); task submit touching workspace repos for non-file refs.
