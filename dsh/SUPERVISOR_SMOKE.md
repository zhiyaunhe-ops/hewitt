# Real Codex supervisor acceptance

Run this opt-in test from the candidate installation after its isolated regression
suite passes. It creates a fresh Git workspace and SQLite ledger under the chosen
diagnostics directory. It never opens the live business ledger or starts YonCode.

```powershell
$env:RUN_SUPERVISOR_CODEX_SMOKE = '1'
$env:SUPERVISOR_CODEX_PROVIDER_CONFIG = 'D:\work\releases\hewitt\runtime\data\workbench-provider.json'
$env:SUPERVISOR_CODEX_SMOKE_OUTPUT_DIR = 'D:\work\test-receipts\supervisor-pr21'
$env:SUPERVISOR_CODEX_SMOKE_TIMEOUT = '300'
python -m unittest discover -s runtime/tests -p test_supervisor_codex_smoke.py -v
```

The provider must be the installed `type: codex` adapter. The test inherits its
executable, model selection, environment and sandbox policy. Only `cwd` and the
provider artifact directory change to fresh test paths. It does not use an
existing desktop thread or a `queue --resume` acknowledgement.

Two original tasks start in `needs_verification`. The same coordinator must invoke
two actual Codex turns, apply independent file verification, and complete both
originals without user prompting. The test checks request IDs, real process IDs,
Codex session IDs, exact terminal receipts, unchanged original identity and
generation, retained handoff explanations, unchanged fixture bytes and installed
provider config, zero YonCode attempts/slots, and no new run after replaying the
host scan. A failed or repeated turn fails this bounded acceptance run.

The final console line names `supervisor-codex-smoke.json`. That report contains
the test result, original IDs and states, capability-free handoffs, original-task
events and selected process/session receipts. Full provider artifacts stay in the
isolated test folder for local diagnosis; the shareable report excludes raw
configuration, environment, stdout, stderr and claim tokens. Default CI runs skip
this test unless the explicit opt-in variable is set.
