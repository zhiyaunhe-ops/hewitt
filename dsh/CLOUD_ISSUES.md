# Run the member issue log without a desktop

Run `cloud_issues.py <config.json>` on the member portal host every five minutes using a system-level timer. The server reads and writes the existing Excel file through its authorized rclone Drive connection. It consumes signed decisions from the portal's existing review outbox and publishes the member board. It requires Python 3 and lxml, not a desktop mount.

The server owns operational status, file intake IDs and human sign-offs. DSH owns execution evidence and step completion. In the DSH member-board configuration, set `cloud.source` and `cloud.feedback` to private absolute paths on the host. The desktop sends its technical projection to the source file and reads back issues and signed decisions. It never writes the live portal board or the workbook in this mode. A systemd path unit may run `cloud_issues.py <config.json> --board-only` on a source replacement to publish fresh execution progress without starting a second workbook sync.

For the DSH overview, pin the same `drive.file_id` as `issue_log.file_id` in the private Windows binding alongside the mounted `issue_log.path`. DSH reads that exact workbook for the business report and joins its hidden Task IDs to the native items. A missing mount or different file ID leaves the business fields unknown; the execution ledger and signed receipts remain available. Do not substitute a downloaded export or copy spreadsheet statuses into claim, evidence or signature fields.

## Link reported issues to their source

For a group-chat excerpt, first match each distinct request to a delivery ID. A historical assignment is not a tracked issue until it has an actionable delivery row. Attach verified source details with `--record-sources <batch.json>`; the next sync writes them to the matched row. Each entry needs a stable `reference`, `item_id`, `reporter`, original `description`, an offset-qualified `raised_at` and a `note` naming the source. The batch's `project` must match the board. Replaying the same receipt does not create another row. Different existing reporter, date or description values stay in place and the source remains pending for reconciliation. An image marker in a chat export is not an attachment.

## Move an existing deployment

1. Bind the exact Drive folder, workbook ID and name. Confirm the existing server account can **update the same file** and read it back. A readable rclone mount alone does not establish this.
2. Configure private paths for the execution `source`, `feedback`, existing `portal_board`, portal `review_cli` and `reviewers` file. Use a private `db`, workbook `cache` and `health` file. `drive` contains the rclone argument prefix, `remote`, `file_id`, `folder_id` and private `recovery` directory. Run both service entry points as the portal-state owner; use the existing authenticated transport without exporting tokens.
3. Preserve the workbook and public snapshot. Stop the old workbook job and old outbox consumer at an idle boundary. Initialize an empty cloud store with `--bootstrap <seed.json>`. The seed contains the existing project, item IDs, current review revisions, workflow states and genuine prior decisions, so a previously rendered form keeps its semantics.
4. Run one server cycle before enabling the timer. Verify the original Drive file ID and grouped rows, sign-off permissions, board counts and progress, and the next scheduled run. Start the DSH technical-feed process; remove the former desktop workbook schedule.

## Check health and recover

The health file records the last completed Drive cycle, host, number of linked issues and any conflicts. A failed Drive write leaves the portal's signed decisions durable. The service keeps the previous and proposed workbooks for recovery, and will not deliberately overwrite an input it finds changed or a same-name replacement with a different ID.

Keep the cloud SQLite database, the portal outbox and the workbook together when recovering. Do not turn the old desktop writer back on while the server timer is active. If returning authority to the desktop, drain signed decisions and mirror new intake IDs and workflow states first. With the desktop offline, the server continues both directions; new work performed exclusively in YonCode appears after the desktop sends its next report.
