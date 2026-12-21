# Replay bill checks without opening the browser

To investigate an apparent pass, start with the original completion and the
observations available to its executor. The same incorrect amount can appear in
a save request and in the reopened bill. An independent target from **before**
the save is what catches that error.

## Run locally

Use a private directory outside the checkout. In `scope.json`, specify one
Recorder installation's exact bill URL prefix and the Hewitt projects to scan:

```json
{
  "bill_api": "https://example.invalid/expense/bill",
  "projects": ["training"]
}
```

From the repository root:

```powershell
python -B -X utf8 evaluation/replay_bills.py ../scope.json --discover > ../cases.json
python -B -X utf8 evaluation/replay_bills.py ../cases.json --summary
python -B -X utf8 evaluation/replay_bills.py ../cases.json > ../results.json
```

The defaults read `db` and `workspace` from `~/.dsh/yonclaw-tasks.json` and
Recorder history from `~/.browser-ai/browser-ai.sqlite`. Use `--config` and
`--recorder` to select the original bindings. Both databases open read-only.
The URL is a local filter. Replay does not start a browser, run stored code,
call a model or change acceptance.

Keep the plan and results local: they include original IDs and monetary values.
Discovery freezes the last Hewitt event number in `through`. Set it in the
input to limit the scan. To replay a known cohort, supply original
`completed` event numbers in `completions`. If omitted, discovery selects
two known bill criteria templates from the item payloads. Use `[]` for
observation discovery alone. Later Recorder state and availability of original
transcripts can affect replay; keep the dated result alongside the plan.

## Read the result

- **Return gaps** describe the latest claim and checkpoint *before* each
  completion, compared with the proof's binding and current assignment
  template. A matching expected/observed pair is a diagnostic count. A gap
  calls for inspecting the original; an empty list only clears this screen.
- **Invoice checks** use successful detail reads in an `observe` execution.
  They require a matched request/response, native call, Recorder observation
  and stable invoice row ID. Net + VAT must equal gross exactly. Zero VAT can
  balance without establishing eligibility for an exemption. `field_gaps` counts
  absent, null and invalid values in the recognized monetary fields. One
  observation can lack multiple fields. An invoice without a stable row ID
  stays in the observation count; a wallet reference is not a row ID.
  `unique_invoice_rows` counts each ID once. Conflicting parent IDs, amounts
  or outcomes for the same row give `MIXED`, even if both readings balance.
- **Expense checks** count header observations, not unique bills. Within the
  same detail, `expense_rows` and `invoice_rows` each report three sums and
  `minus_header` in expense (or invoice net), VAT and gross order. For example,
  `["-7", "7", "0"]` means the two gross amounts agree despite different VAT
  splits. This comparison alone cannot determine how much VAT should be booked.
  Keep zero rows in the count. Without an independent row count,
  `count_confirmed: false` limits a sum to the rows actually observed.
- **Visible expense checks** compare a single line from `api.lines` with the
  three visible VAT columns captured alongside it in `dom.viewport`. Virtual
  grids can move independently of the container scroll position. A column
  missing from that viewport gives `UNKNOWN`, not a claim that the field
  is missing from the form.
- **Persistence** compares the original value, captured POST, fresh detail,
  and a second detail after returning through the list. The save can contain
  only changed lines, so totals use the complete detail collections. A PASS
  covers identity, amounts, currency, attachment count, save acknowledgement
  and the captured readbacks. It does not attest to attachment contents,
  submission or approval. Display checks are separate: a grid can be correct
  while the invoice detail dialog is blank.

`FAIL` means the recorded values contradict the check. `UNKNOWN` means
evidence is missing, ambiguous or unresolved. Neither justifies a repeat write.
The command's exit status describes execution of the report, not business success.

## Add examples from normal work

1. In the original assignment, specify the expected result **before** the
   action. For a restore, the recorded goal must identify the existing bill
   and the restore intent (`保存还原`). Keep the starting version, amount,
   currency and expected attachment count in the initial observation.
2. Retain run and execution references in that attempt's checkpoint. Capture
   typed observations during the authorized operation. Return the bill ID and
   code, original amount keys, stable line IDs and any independent row counts
   together in one detail observation. The reader will not combine a header
   from one execution with an invoice from another. A request shape, toast or
   HTTP 200 alone cannot stand in for the actual body and business result.
3. Rerun discovery on the original scope. It proposes a restore only for one
   isolated save and unambiguous stages. If only `save_bodies` is present,
   review the original execution sequence. For a supported trace, provide
   `restore` on that run using the original sequence numbers for
   `open, before, post, detail, listing, rows, link, reload`. Optional
   `grid` and `modal` observations go between link and reload. Do not borrow
   a stage from another attempt, even for the same bill.
4. For a new result shape, add a narrow projection with a real source field
   mapping and a regression that would have caught a wrong value. Keep
   projection and provenance in [the archive reader](bill_archive.py) or
   [the restore adapter](bill_restore.py). Keep the arithmetic and target
   comparisons in [the verifier](../runtime/bill_verifier.py). Use synthetic
   examples in Git, with the original trace references retained locally.
