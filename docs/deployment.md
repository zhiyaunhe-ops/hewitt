# Deployment settings

For a first look, use a fresh checkout and run the standalone board. To test
dispatch, follow the [workspace guide](../dsh/README.md) with a separate
database and one dispatcher. Do not reuse a live worker binding for a trial.

| Integration | Settings to provide |
|---|---|
| Managed tasks | Set YONCLAW_TOOLKIT_CONFIG to an absolute local binding. Use a stable workspace path, project tag and assignment key. |
| Project-specific workflows | SAMPLE and SAMPLE-Private select the example business rules. Use a different project tag for general work. The example routes expect their documented external tools. |
| Review and archive | Optionally set HEWITT_HISTORY_TASK to the legacy task ID and HEWITT_EXPENSE_REVIEW_IDS to a comma-separated list of historical review IDs. |
| Inventory and project links | Set HEWITT_INVENTORY_EMAIL to the worker mailbox and HEWITT_PM_PORTAL to your portal. Adapt the sample WORKER-PC hostname and inventory path before deployment. |
| Evaluation | Replace sample IDs, folder and transcript locations in local copies of the evaluation configuration. Keep triage, logs and evidence out of source control. |

The GitHub dashboard and review executor use an explicit owner allowlist.
For a fork, review the owner and repository names in runtime/hud_insights.py,
runtime/telegram_review_executor.py and evaluation/config.json before use.
The optional GitHub router has its own [configuration](../runtime/SERVICE.md).
