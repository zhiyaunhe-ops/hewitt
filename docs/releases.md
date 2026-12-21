# Release Toolkit directly from Git

The normal source tree is the deployment source of truth. A release must be
reproducible from one full Git commit, without copying an installed release or
applying a laptop overlay. Historical `deployments/` packages remain in Git
history but are excluded from new runtime releases.

## Prepare an independent release

Use a clean checkout whose HEAD is the exact reviewed commit. Keep the current
Python and YonCode SDK environment. Read the existing Toolkit binding and its
ledger path before preparing a release; both paths below must already exist.

```powershell
python scripts/release_from_git.py prepare `
  --source D:\work\repos\toolkit-clean `
  --commit <full-reviewed-commit-sha> `
  --destination D:\work\releases\toolkit-<short-sha> `
  --binding <absolute-existing-toolkit-binding.json> `
  --db <absolute-existing-ledger.sqlite3>
```

The command rejects a different HEAD, local source changes, untracked files,
symlinks, submodules, an existing destination and a ledger different from the
binding. It reads source bytes from committed Git blobs, so checkout line-ending
conversion does not change the release. It does not open the ledger, copy data,
copy ignored configuration, change a service, register an MCP client or start a
provider. A successful result explicitly reports `activated: false`.

`RELEASE-MANIFEST.json` contains the commit and every included source hash.
`RELEASE-LOCAL.json` contains only references to the existing binding and ledger;
it is generated locally and must not be committed. No live configuration is
copied into the source tree. Keep the preparation output's manifest SHA256 with
the deployment receipt. For final handoff, always pass that independently saved
receipt hash to `verify`; do not calculate the expected hash from the candidate's
own manifest immediately before verification. The CLI permits omitting the hash
for a local diagnostic check, but that alone does not establish the release's
trusted identity.

```powershell
python scripts/release_from_git.py verify `
  --release D:\work\releases\toolkit-<short-sha> `
  --commit <full-reviewed-commit-sha> `
  --manifest-sha256 <sha256-from-prepare>
```

Verification rejects missing, added or changed source files and validates the
current binding still names the original ledger. It reads file metadata and
bytes only. Standard `__pycache__/*.pyc` files are ignored only when Python can
map them to an already inventoried `.py` source file. Additional `.py`, `.json`,
standalone or orphan `.pyc` files remain errors. Verification therefore works
both before and after normal Python imports without requiring changes to the
existing service environment. Test ledgers and reports belong outside the release.

## Activate the verified source without changing business state

Preparation and source verification are separate from activation. Do not run
`install.ps1 -All` for this transition: that general installer defaults to
`runtime/data/tasks.sqlite3` below its own directory and also registers clients
and starts unrelated components.

Keep the existing binding, interpreter, SDK launcher, queues, execution policy
and absolute ledger path. Save each queue's current pause value and reach the
existing dispatcher's safe admission boundary. Let its owned provider processes
exit naturally while it continues heartbeats and records terminal receipts.
Direct business sessions remain attached to their existing owners.

When the old dispatcher is idle, use the existing service controls to switch
one DSH owner to the new `dsh/bridge.py <existing-binding> serve`. Preserve the
same ledger and OS lock location; never copy or delete a live lock. Start the
Dashboard with its existing explicit `--db` argument. Restore each saved queue
pause value, including pre-existing pauses.

Keep the active evaluation configuration outside the release and set
`YONCLAW_EVALUATION_CONFIG` to its absolute path in the Dashboard's launch
environment. The Dashboard and `evaluation/eval_runner.py` share selection:
an explicit CLI `--config` (or service `config_path`) takes precedence over
the environment variable, followed by the package's `evaluation/config.json`.
The Dashboard passes its selected absolute configuration path to each CLI job
and reads reports from that same configuration. Relative `profiles`, log roots,
and `output_dir` keep their existing meaning relative to the selected JSON
file; preserve the original profile and report locations when externalizing it.
A missing, empty, malformed, or non-object explicitly selected configuration
raises an error; it does not silently restore packaged defaults. Verify the
selected sources and report location before activation instead of editing the
installed source copy.

Update each existing Toolkit client registration to the new source path while
preserving its arguments and environment. `workspace_tool.py` resolves its
bridge relative to its own directory, and a running plugin may cache its tool
schema. Reconnect at each client's supported idle boundary. Verify the actual
new connection's tool list and a read-only status response against the original
ledger; a new DSH PID alone does not prove client activation.

Record the commit, manifest hash, actual process entry paths/PIDs, original
binding and ledger, sole dispatcher ownership, actual tools/list contract and
current managed/external execution count. Source convergence is complete only
when the running entry points resolve to the verified release. Business result
acceptance remains tied to each original task's own evidence.

If activation fails, return idle services to their recorded prior source entry
points. Keep the current ledger and its additive migrations. Do not restore an
old ledger snapshot or discard newer task evidence.

### Optional historical dependency review

The existing SAMPLE return watcher leaves historical reconciliation off unless its
existing `sample_return_wake` binding contains `dependency_catchup.enabled: true`
and narrowly grants each parent using `task_id`, `item_id` and `generation` in
`dependency_catchup.allowed_parents`. Verify the current wait, completed child's
receipt, scope and exclusions before adding a grant. Use the existing
`external_item_ids` exclusion for withdrawn items, and never include them in the
grant. Keep pauses and existing supervisor ownership in effect.

This path uses the existing watcher and a durable witness journal, not a second
dispatcher. It can only wake a read-only advisory on the exact proven wait.
It never resumes YonCode, settles any original or moves the normal receipt
cursor. Before an advisory starts, the native ephemeral thread must prove
read-only sandboxing, no approval, and a read-only Hewitt tool catalog including
both task and attempt evidence reads. A writable, absent, or unresolved catalog
fails closed. The original owner can then decide the next normal action from
the evidence. To revoke a pilot, remove its grant; do not clear the journal.

## Optional Windows compact MCP relay

For clients that spend long periods waiting for other tools, build the relay from
the same checkout as the Python worker. Install it in a normal user program
directory, then test that copy before changing the client registration:

~~~powershell
cargo build --locked --release --manifest-path native/Cargo.toml
if ($LASTEXITCODE) { throw 'Build failed' }
$dir = Join-Path $env:LOCALAPPDATA 'Programs/Hewitt/stdio-v1'
New-Item -ItemType Directory -Force $dir | Out-Null
Copy-Item native/target/release/hewitt-stdio.exe $dir
$env:HEWITT_TEST_STDIO = Join-Path $dir 'hewitt-stdio.exe'
python -X utf8 -m unittest discover -s runtime/tests -p test_native_stdio.py
~~~

Set the MCP command to the installed executable and prepend the original
absolute Python executable to the existing arguments:
~~~text
python.exe -X utf8 app.py --db LEDGER mcp --profile compact
~~~
Use absolute paths for the interpreter, app and ledger. Keep the original
working directory, binding and environment. To roll back, restore Python as
the command and remove that first argument. Full and owner IPC profiles keep
their original Python commands.

One connection uses at most one request worker at a time. Ten seconds after
its last completed response, the relay releases Python and keeps stdio open.
The next request pays Python startup cost. Python still owns all MCP actions;
the relay does not cache responses, open SQLite or retry interrupted requests.
Check the original operation before retrying an unknown outcome. The relay
watches the harness for orphaned pipes and retains the exit-note behavior.

## Optional Windows HUD source scanner

Build with `cargo build --release --locked --manifest-path native/Cargo.toml --bin hewitt-sources`.
Install `hewitt-sources.exe` from the release output in
`%LOCALAPPDATA%/Programs/Yoncode/Hewitt/sources-v1/`. Run
`python -X utf8 -m unittest discover -s runtime/tests -p test_token_sources.py`
and verify the native traversal test runs rather than skips. The scanner lists
candidate paths using four threads. Python still verifies file signatures,
classifies stores and calculates usage. Remove the executable from that location
to use the portable directory walk on the next discovery pass.

The HUD list projection keeps all event coordinates but copies only the latest
supervisor flow payload per item. Detail reads still use the original ledger.
