# Toolkit synchronization

> These are optional pilot transports. Nothing here is automatically installed by a Hewitt source merge. A new SSH heartbeat service or remote ticket route requires the operator’s authorization.


The [installation and replication guide](README.md#replicate-and-upgrade) covers Git upgrades and explicit data export/import. Updating a checkout distributes code. Live state uses the following paths.

| What travels | Mechanism | What the receiver can establish |
| --- | --- | --- |
| Shared work tickets | Workers claim a ticket through the Oracle shared hub HTTP API. The hub stores the claim, result and evidence in SQLite. | Ticket identity, recorded owner, lease and recorded outcome. |
| DSH browser-tool observations | The [collector](evaluation/dsh_sync.py) persists one pending JSON packet and its proposed cursor in local SQLite. After transfer, Oracle verifies the packet digest and records it in its SQLite ledger. The sender advances the cursor on a matching acknowledgement. | Which observed events arrived. A repeated packet is recognized by digest. A delayed packet retains the original capture time. |
| Telegram work list | [The running-work view](runtime/telegram_running.py) reads the Oracle-side task registries and Telegram bridge on demand. | Registered work, available sources, and the most recently received DSH packet per host. |

In Telegram, open `/running` and select **登记与同步来源**. Compare source capture time with Oracle receipt time to identify late delivery. Both are shown in Bangkok time and originate from the respective machines' clocks. A receipt establishes delivery at that instant. The same view separately queries the existing Tailscale daemon for peer connectivity by host name. It displays unknown when the daemon or matching peer is unavailable. This signal describes the network node. A collector may have stopped while the node remains connected. To check a task claim, open its record for the lease expiry. The worker renews its claim through a heartbeat or checkpoint. Refresh the record to see the current value.

If transfer is interrupted, the next collect reuses the pending packet. If the acknowledgement is lost after ingest, the same packet can be sent again. Keep the sender's collector state and the Oracle ledger across restarts. Sessions with only local activity become visible when their registration or supported observations reach Oracle.

### One-way SSH heartbeat

The Windows host initiates SSH to Oracle using its existing OpenSSH configuration. Choose an alias targeting Oracle's ordinary network address if you want a path independent of the tailnet address. A full-tunnel WireGuard route on Windows can still carry this connection. Oracle records its local SSH destination and receipt time. This identifies the server entry point; it cannot identify the route taken on the client.

A successful DSH ingest over SSH automatically records an `ingest` receipt for the packet's host. For a periodic signal that also runs when the collector stops, run the following once in the Windows account with working SSH access, substituting the existing SSH alias:

```powershell
.\evaluation\install_ssh_heartbeat.ps1 -OracleHost your-oracle-alias
```

This sends one independent heartbeat and then registers a five-minute task in that user's Task Scheduler. The scheduled runs hide the SSH console window. To update an existing task, rerun the installer with the same SSH alias. It calls `python3 ~/.local/share/yonclaw-eval-sync-v1/bin/dsh_sync.py heartbeat --host HOST` on Oracle. The source card shows the most recent SSH sync and independent heartbeat separately for each host, including their ages. A stale receipt leaves current reachability unknown. An independent heartbeat can succeed even if no new tool events are collected.
