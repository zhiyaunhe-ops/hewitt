# YonCode execution capacity

## Memory-based admission (explicit per-ledger opt-in)

The effective policy comes from `capacity_external.py LEDGER status`, not
the legacy integer in `provider_limits`, a HUD list length or a worker count.
A new or unconverted installation remains in fixed mode. To switch a Windows
installation, back up the existing ledger and binding, prepare and verify the
new release, drain the dispatcher at its supported maintenance boundary and
keep unrelated work and unknown claims intact. Only when its worker lock is
free, run the **new** operator command against the same absolute ledger and
binding. Supply the existing numeric limit actually read from that ledger:

    python runtime/capacity_external.py LEDGER policy memory --binding CONFIG --expect-limit 10
    python runtime/capacity_external.py LEDGER status

The transaction installs the memory-aware count guards and policy marker
without deleting identities, claims, leases, history or the old numeric limit.
A mismatched ledger, queue, count, unfamiliar guard, live dispatcher or writer
fence refuses the conversion. Do not work around an active writer fence.
Start one verified dispatcher and reconnect clients to the reviewed release.
Do not mix old and new readers: legacy clients can still report the old limit.

In memory mode `limit=null` and `available=null` mean **no fixed count**.
A closed gate reports `available=0`, a reason and `can_start=false`.
Unknown and external executions remain accounted for; a count is not implied
permission to repeat an original. The 3072 MiB available-physical threshold is
inclusive at launch and recovery. Windows also requires 16384 MiB of remaining
commit capacity (GlobalMemoryStatusEx). These are admission floors, not reservations
or limits on growth of active processes. A missing sample fails closed. The native
SDK callback samples again per invocation, including recovery, under the
owner's spawn guard. The provider SDK's own commit, OS, service and OOM
protections are independent: point the binding at a compatible SDK. Direct and review
admissions also sample available memory at claim time instead of applying
supervisor.max_parallel. Fixed mode restores both count limits. Browser
spaces and provider authorization remain independent.
Existing bounded retries are restricted to proved safe prelaunch deferrals.

To restore the preserved integer before rolling back code, repeat the same
drain and lock check and run `policy fixed` with the same binding and expected
integer. Existing attempts above that limit finish naturally; no business
operation is replayed or rolled back by either command.

## Legacy fixed budget
The shared managed limit defaults to 10, persisted in `provider_limits`, and
supports explicit values 1–15. The ceiling migration is transactional and
leaves the stored limit, existing slots, unknown executors and business state
unchanged. It never adds capacity automatically.

For an approved cutover, stop new launches from all routes while preserving
active attempts. Back up the ledger using SQLite backup, then verify on that
copy before replacing code. Use one dispatcher. Open the ledger with the new
Store and call `provider_capacity.set_limit(con, managed_limit)` in a
`Store.tx()` transaction. Determine managed_limit from the approved global
budget minus independently confirmed external live or unresolved sessions.
For example, 15 total minus one external execution gives 14 managed slots.
Count unresolved external lifetimes conservatively. If all 15 seats are
external, leave managed dispatch paused: zero is not a valid configured
managed limit. Do not allow uncontrolled new external starts while the same
budget is in effect. Once an external exit is confirmed, reassess then update
the shared managed limit. Read back the capacity and verify the actual process
count to avoid double counting managed processes.

On rollback, fence and drain new launches first. Reduce the managed limit to
10 or below before rolling back old code, keeping enough room for external
execution. Do not roll back the ledger, delete its lock file, or re-run
business tasks. The widened SQL constraint is compatible with old readers;
its old settings helper cannot raise the value above 10.
