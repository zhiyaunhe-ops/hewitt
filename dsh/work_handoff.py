"""Select unaccepted deliveries and give YonCode only the work still due."""
import json
from pathlib import Path
from dispatch import authorized_browser_scope, load_plan, packet_brief, packet_for
from exploration import (
    FAILURE_RECEIPT_FORMAT,
    failure_receipt_next_summary,
    format_frontier_prompt,
    validate_failure_receipt,
)
from sample_identity import IDENTITY
from knowledge_index import format_knowledge_hints
from review_evidence import evidence_hint, related_evidence
from planning import action, latest_review, schema
from runtime import Store, text
from autonomy_policy import DELIVERY_RESPONSIBILITY
from scheduler_pool import item_space_binding
from supervision import execution_template_guidance


SAMPLE_ACCEPTANCE = """
SAMPLE acceptance (applies in any workspace):
- Read the current Ego Lite instance's actual Profile IDs and their configured roles; a display name is not an ID. Use the existing configuration-role profile for changes included in the assignment, and the existing business acceptance-role profile for independent verification. Keep each role's original authority.
- In the actual business environment, use the business acceptance-role profile to follow the user's path and click the real UI control. Confirm that the click triggers the expected business result and capture a screenshot showing the resulting state. A visible control, a save confirmation, a successful API call or a passing script alone is not acceptance.
- For each business result, describe the environment, clicked control and expected and observed results. Cite the reviewer-accessible screenshot in `evidence.source`. If the click, trigger or screenshot is missing, return `partial` or `blocked`, not `observed`.
""".strip()


RECEIPT_GUIDANCE = (
    'Serialize the final receipt as JSON. Use a short error code and a factual summary instead of '
    'pasting quoted logs. Escape embedded quotes and backslashes; never use bare unknown. '
    'Example of a string field only: ' + json.dumps({"error": 'Service returned "not available"'}) + '. '
    'If returning toolkit.failure.v1, each tried entry must explicitly include '
    '"ruled_out": true or "ruled_out": false as a JSON boolean, never a string, number, null, '
    'or omitted field. Use true only when observed evidence rules out that exact hypothesis. '
    'Use false for an attempted check that leaves the hypothesis possible or inconclusive. '
    'Put the explanation and reference in observed and evidence, not in ruled_out. '
    'Do not invent a tried entry; keep untested paths in remaining_hypotheses.'
)


WITHIN_ASSIGNMENT = """
Execution within this assignment:
Refine the delivery plan from observed product behavior using plan.show/set/note and step operations.
Preserve completed work and actual environment, role, permission and acceptance boundaries.
Use existing authorization for reversible prerequisites and independent research within this scope.
Keep one Toolkit claim and one supervising YonCode session for the original. Treat plan steps as
a checklist, never as separate jobs. Work through all feasible checks in this turn. Record progress
and evidence on the original with plan.note; do not require a step lease to proceed. Verify outstanding
effects before new writes. Do not infer acceptance or a real blocker from checklist state alone.
For unresolved questions, give the configured advanced executor for difficult diagnosis or repair
the exact evidence gap and next action. Preserve the parent's configured tool policy and execution budget.
Do not invent a model alias, add approval requirements, or widen authority. Do not sign for members.
Before returning, close only your own idle browser-ai runs with run_finish. Preserve in-flight or uncertain executions and other owners’ runs; record their IDs for safe readback. Keep scratch or throwaway probes out of final deliverables.
""".strip()


SUPERVISOR_HANDOFF = """
When returning work for advanced-model help or verification, add a handoff
object if useful; include the following facts when available. The host retains
the original objective, actual tool events and execution trace:
  goal: the original objective;
  acceptance: the checks still required for business acceptance;
  actions_taken: what you actually tried, with results (an array);
  evidence: exact tool/run/file references and what each proves (an array);
  current_state: the object, environment, saved values/version, and execution state;
  blockers: exact errors, missing facts, or unverified effects (an array);
  why_escalate: why you cannot complete the next step with the current facts/tools;
  questions: concrete questions the receiving model must resolve (an array);
  next_action: the first useful check or action for that model.
When continuing, say in actions_taken what the previous objective settled or
ruled out, or which prerequisite kept it untested. If a check returns unchanged
results, distinguish necessary polling from re-exploration. Change the test or
source before repeating it; do not replay an uncertain effect.
State unknown facts as unknown. Never invent a check, saved value, or source.
Do not include credentials, cookies, authorization headers or claim tokens.
A need_verify result is need_help for the advanced supervisor, not a request for
the user to schedule another run. The host records the handoff on this original
item and arranges takeover; do not start a duplicate execution yourself.
If an abrupt failure prevents a full handoff, the host will preserve the partial
receipt, errors and execution evidence for the supervisor to reconstruct.
""".strip()


def remaining(con, store, cfg, item, *, readonly=False, prepared_plan=None):
    if not readonly:
        schema(con)
    has_reviews = not readonly or con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dsh_member_reviews'").fetchone()
    review = latest_review(con,item["id"]) if has_reviews else None
    if review and review["decision"] == "accept":
        return None, None, []
    payload = item["payload"]
    if not cfg.get("dispatch_plan") or not payload.get("source_task"):
        return None, None, [item]
    plan = prepared_plan if prepared_plan is not None else load_plan(cfg)
    packet = packet_for(plan,cfg,item)
    if not packet:
        return None, None, [item]
    from business_acceptance import open_packet_items
    for key in payload["covers"]:
        if key not in packet["covers"]:
            raise ValueError("The dispatch packet no longer matches its original delivery: "+key)
    open_items = [store.decode(row) for row in open_packet_items(con, payload)]
    return plan, packet, open_items


def claim_work(store, cfg, *, memory_probe=None, exclude_items=()):
    # Compatibility for existing callers: memory telemetry never vetoes a claim.
    resident = cfg.get("_resident_owner")
    def eligible(con,item):
        return item["id"] not in exclude_items and eligible_delivery(con, store, cfg, item, readonly=bool(resident))
    # DSH can be the only live dispatcher. Process durable wake conditions here
    # instead of depending on a separate Workbench/generic daemon to tick them.
    # Normal claim guards still decide whether the woken item can run.
    if not resident:
        store.scheduler_tick()
    from recovery_dispatch import claim_requested
    recovery_claim = (claim_requested(store, cfg, eligible=eligible, snapshot_only=True)
                      if resident else claim_requested(store, cfg, eligible=eligible))
    if recovery_claim is not None:
        return recovery_claim
    queue = cfg["queue"]
    from provider_capacity import can_reserve, mark_managed_prelaunch
    with store.read_snapshot() as con:
        task = store.row(con, 'tasks', queue)
        if task['paused'] or not can_reserve(con):
            return None
        # A pending diagnostic may be excluded by the exact original route.
        # Do not take the global writer lock for an empty poll.
        if not any(item["id"] not in exclude_items and eligible_delivery(con, store, cfg, item, readonly=True)
                   for item in store._claim_candidates(con, queue)):
            return None
    with store.tx() as con:
        store.recover_locked(con)
        from routing import guarded_execution_route
        exact = guarded_execution_route(con, store, cfg)
        def current_eligible(transaction, item):
            if exact is not None and 'supervisor_item_ids' in exact and item['id'] not in exact['supervisor_item_ids']:
                return False
            return eligible(transaction, item)
        claim = store._claim_locked(con, queue, "DSH / YonCode", 300, eligible=current_eligible)
        if claim is not None:
            mark_managed_prelaunch(con, claim, "normal")
        return claim


def eligible_delivery(con, store, cfg, item, *, readonly=False, prepared_plan=None):
    from sample_original import original_id
    if original_id(con,item):
        return False
    if 'supervisor_item_ids' in cfg and item['id'] not in cfg['supervisor_item_ids']:
        return False
    return (not item["checkpoint"].get("reuse_only")
            and bool(remaining(con, store, cfg, item, readonly=readonly, prepared_plan=prepared_plan)[2]))



def _strip_trailing_commas(text_value):
    """Remove trailing commas before '}' or ']' outside JSON string literals."""
    out = []
    in_str = False
    escape = False
    i = 0
    n = len(text_value)
    while i < n:
        ch = text_value[i]
        if in_str:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < n and text_value[j] in " \t\r\n":
                j += 1
            if j < n and text_value[j] in "}]":
                i += 1
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _scan_receipt_objects(raw, assignment_id):
    decoder = json.JSONDecoder()
    matched = None
    any_receipt = None
    pos = 0
    while True:
        idx = raw.find("{", pos)
        if idx == -1:
            break
        try:
            obj, end = decoder.raw_decode(raw, idx)
        except ValueError:
            pos = idx + 1
            continue
        if isinstance(obj, dict) and obj.get("format") in ("toolkit.return.v1", FAILURE_RECEIPT_FORMAT):
            any_receipt = obj
            if obj.get("assignment_id") == assignment_id:
                matched = obj
            pos = end
        else:
            pos = idx + 1
    return matched if matched is not None else any_receipt


def _decode_receipt_object(reply, assignment_id):
    raw = (reply or "").strip()
    if not raw:
        raise ValueError(
            "Worker returned an empty reply with no JSON receipt; "
            "return a toolkit.return.v1 or toolkit.failure.v1 JSON object"
        )
    try:
        return json.loads(raw)
    except ValueError as first_exc:
        found = _scan_receipt_objects(raw, assignment_id)
        if found is not None:
            return found
        repaired = _strip_trailing_commas(raw)
        if repaired != raw:
            found = _scan_receipt_objects(repaired, assignment_id)
            if found is not None:
                return found
        # Surface the real JSON syntax error on a candidate receipt block instead of char-0 prose failure.
        marker = max(raw.rfind('"toolkit.return.v1"'), raw.rfind(f'"{FAILURE_RECEIPT_FORMAT}"'))
        if marker != -1:
            start = raw.rfind("{", 0, marker)
            candidate = raw[start:] if start != -1 else raw[max(0, marker - 40):]
            try:
                json.loads(_strip_trailing_commas(candidate))
            except json.JSONDecodeError as syntax_exc:
                pos = syntax_exc.pos
                snippet = candidate[max(0, pos - 40):pos + 60].replace("\n", " ")
                raise ValueError(
                    f"Malformed receipt JSON ({syntax_exc.msg} at col {syntax_exc.colno}): {snippet!r}"
                ) from syntax_exc
        if "<｜DSML｜" in raw or "<|DSML|" in raw:
            raise ValueError(
                "Model leaked malformed DSML tool-call XML instead of returning a JSON receipt"
            ) from first_exc
        snippet = raw[:120].replace("\n", " ")
        raise ValueError(
            f"Worker reply contained no toolkit.return.v1/toolkit.failure.v1 JSON receipt "
            f"(starts with: {snippet!r})"
        ) from first_exc


def read_receipt(reply, assignment_id, delivery_keys):
    receipt = _decode_receipt_object(reply, assignment_id)
    if not isinstance(receipt, dict):
        raise ValueError("Expected toolkit.return.v1 or toolkit.failure.v1 for this assignment ID")
    fmt = receipt.get("format")
    if fmt == FAILURE_RECEIPT_FORMAT:
        validated = validate_failure_receipt(receipt, expected_assignment_id=assignment_id)
        dkey = validated.get("delivery_key")
        if dkey is not None and dkey not in delivery_keys:
            raise ValueError("Unknown delivery key in failure receipt: " + dkey)
        if dkey is None and len(delivery_keys) == 1:
            validated["delivery_key"] = delivery_keys[0]
        return validated
    if fmt != "toolkit.return.v1" or receipt.get("assignment_id") != assignment_id:
        raise ValueError("Expected toolkit.return.v1 or toolkit.failure.v1 for this assignment ID")
    results = receipt.get("results")
    if not isinstance(results, list) or not results:
        raise ValueError("Expected results for the assigned deliveries")
    # Validate each known delivery independently. One incomplete result
    # must not erase a different delivery's valid evidence.
    keys = set()
    normalized_results = []
    issues = []
    for result in results:
        if not isinstance(result, dict):
            raise ValueError("Expected a delivery result object")
        key = text(result.get("key"), f"result key (expected one of {delivery_keys})")
        if key not in delivery_keys or key in keys:
            raise ValueError("Unknown or repeated delivery key: " + key)
        keys.add(key)
        outcome = result.get("outcome")
        entry = dict(result)
        entry.pop("reported_evidence", None)
        entry.pop("reported_outcome", None)
        if outcome == "observed":
            try:
                Store.validate_evidence(entry.get("evidence"))
                if entry.get("failure_receipt") is not None:
                    raise ValueError("Observed outcome also reported a failure receipt")
            except ValueError as exc:
                issues.append({"key": key, "error": str(exc)})
                entry["reported_outcome"] = outcome
                entry["reported_evidence"] = entry.pop("evidence", None)
                entry.pop("failure_receipt", None)
                entry["outcome"] = "partial"
                entry["next"] = "Inspect the actual evidence against the original acceptance criteria."
        elif outcome in ("partial", "blocked", "failed"):
            raw_fr = entry.pop("failure_receipt", None)
            if raw_fr is not None:
                try:
                    validated_fr = validate_failure_receipt(raw_fr, expected_delivery_key=key)
                    if outcome == "blocked" and validated_fr["continuable"]:
                        raise ValueError("Autonomous branches remain; blocked is not established")
                    entry["failure_receipt"] = validated_fr
                    if not (isinstance(entry.get("next"), str) and entry["next"].strip()):
                        entry["next"] = failure_receipt_next_summary(validated_fr)
                except ValueError as exc:
                    issues.append({"key": key, "error": str(exc)})
            if "failure_receipt" not in entry:
                # A short return is unfinished work, not a validated
                # failure classification or human-action decision.
                entry["reported_outcome"] = outcome
                entry["outcome"] = "partial"
                if not (isinstance(entry.get("error"), str) and entry["error"].strip()):
                    issues.append({"key": key, "error": "No concrete error supplied; inspect the recorded execution trace."})
                if not (isinstance(entry.get("next"), str) and entry["next"].strip()):
                    entry["next"] = "Inspect the recorded execution trace and remaining acceptance evidence."
            if "evidence" in entry:
                entry["reported_evidence"] = entry.pop("evidence")
        else:
            issues.append({"key": key, "error": "Unknown delivery outcome"})
            entry = {"key": key, "outcome": "partial", "reported_outcome": outcome,
                     "next": "Inspect this delivery's recorded execution trace."}
        normalized_results.append(entry)
    for key in delivery_keys:
        if key not in keys:
            issues.append({"key": key, "error": "Missing delivery result"})
            normalized_results.append({"key": key, "outcome": "partial",
                                       "next": "Inspect the original delivery; no result was returned."})
    normalized = {**receipt, "results": normalized_results}
    normalized.pop("receipt_issues", None)
    if issues:
        normalized["receipt_issues"] = issues
    return normalized


def extract_failure_receipts(receipt, delivery_keys):
    """Return [(delivery_key, failure_receipt), ...] from a validated receipt."""
    if not isinstance(receipt, dict):
        return []
    if receipt.get("format") == FAILURE_RECEIPT_FORMAT:
        dkey = receipt.get("delivery_key") or (delivery_keys[0] if len(delivery_keys) == 1 else "")
        return [(dkey, receipt)]
    if receipt.get("format") == "toolkit.return.v1":
        out = []
        for entry in receipt.get("results", ()):
            if isinstance(entry, dict) and isinstance(entry.get("failure_receipt"), dict):
                out.append((entry.get("key", ""), entry["failure_receipt"]))
        return out
    return []


def knowledge_handoff(store, cfg, item, brief, *, error_text=None):
    """Use the host-configured index for bounded pointers, not a tool grant."""
    payload = item.get("payload") or {}
    lookup = store.knowledge_lookup(
        query=item["title"] + " " + (brief or "")[:160],
        module=payload.get("module"),
        product_version=payload.get("product_version"),
        environment=payload.get("environment"),
        error_text=error_text,
        limit=3,
        manifest_path=cfg.get("knowledge_sources"),
    )
    block = format_knowledge_hints(lookup, max_items=3)
    return ("\n\n" + block +
            "\nThese are starting points, not a restriction on further tool or knowledge discovery."
            if block else "")


def supervisor_followup(con, item):
    """Read only this original. A busy queue's last 100 events can omit its decision."""
    row = con.execute("""SELECT action,data FROM events WHERE task_id=? AND item_id=?
        AND action IN ('resolved','manually_woken') ORDER BY seq DESC LIMIT 1""",
        (item['task_id'], item['id'])).fetchone()
    if not row:
        return ''
    resolved = json.loads(row[1])
    note = resolved.get('note', '')
    handoff = resolved.get('supervisor_handoff_id')
    if not handoff or resolved.get('decision') != 'retry':
        return note
    action = con.execute("""SELECT json_extract(e.data,'$.details.next_action')
        FROM events e JOIN attempts a ON a.id=json_extract(e.data,'$.details.previous_request_id')
          AND a.item_id=e.item_id AND a.task_id=e.task_id
        WHERE e.task_id=? AND e.item_id=? AND e.action='supervisor_decision_applied'
          AND json_extract(e.data,'$.action')='retry' AND json_extract(e.data,'$.handoff_id')=?
          AND a.generation=? ORDER BY e.seq DESC LIMIT 1""",
        (item['task_id'], item['id'], handoff, item['attempt'] - 1)).fetchone()
    if not action or not action[0]:
        return ''
    return note + "\nNext action within original scope: " + action[0]


def workspace_guidance(workspace, project_tag, browser, keys):
    """Select by bound route, never by free-form task or receipt text."""
    if not workspace:
        return ""
    guides = Path(workspace) / "guides"
    notes = []
    if (guides / "yontask.md").is_file():
        notes.append("按 guides/yontask.md 在原项同代记录关键证据、执行 ID、未决效果及下一步。"
                     "不另领、不代验；写入不明先只读核对原执行。")
    if project_tag in ("SAMPLE", "SAMPLE-Private"):
        notes.append("同一业务目标只用原单。诊断、修复、核证和验收沿原项记录，步骤用 plan.note；不得创建诊断子单。")
    if project_tag in ("SAMPLE", "SAMPLE-Private") and (guides / "uat.md").is_file():
        notes.append("SAMPLE 仅限授权 UAT；按 guides/uat.md 执行，私有证据不发成员看板。"
                     "配置先读 guides/sample-config.md，核对本地快照；变更后刷新快照、过范围和契约双门禁、目标角色验收。")
        if browser:
            notes.append(IDENTITY)
            notes.append("页面先读 guides/ego.md，查单或回归先读 guides/regression.md。"
                         "按用户路径实际点击并回读，YonCode 留截图证据；不换号绕权。")
        if any("P06" in key.upper() for key in keys):
            notes.append("先核对 guides/uat.md#p06 的日期口径和禁派项。")
    kit = Path(workspace) / "tools/yonbip-ego-kit.mjs"
    if browser and project_tag in ("SAMPLE", "SAMPLE-Private") and kit.is_file():
        notes.append(
            "For runtime walkthroughs use the native mcp__browser-ai__run_begin tool "
            "(discover via tool_search if deferred). If UAT_ROLE_UNAVAILABLE, report the role "
            "and stop that path without changing profiles. Use browser-ai browser_run with the existing "
            f"{kit.absolute().as_uri()} runSteps. Batch known header/refer/grid "
            "steps with inspectForm. Use saveAndReadback only if authorized. Follow nextAction; "
            "on blocked or uncertain writes do not click again. Read back by exact number, "
            "report the transaction, error and missing prerequisite. Retry a rejected operation "
            "only after a material change. Reuse verified paths for this transaction; never "
            "copy a previous sample's bill number, credentials or write permissions.")
    return "".join("\n" + note for note in notes)


def instructions(store, cfg, item, *, retry_initial_read=None):
    def load_context():
        read_only = bool(cfg.get("_resident_owner"))
        with (store.read_snapshot() if read_only else store.tx()) as con:
            plan, packet, open_items = remaining(con, store, cfg, item, readonly=read_only)
            original_goal = store.row(con, "tasks", item["task_id"])["goal"]
            project_tag = store._classification(con, item["task_id"])["project_tag"] if open_items else None
            route_note = None
            if item['id'] in cfg.get('supervisor_item_ids', []):
                decision = con.execute("""SELECT json_extract(data,'$.note') FROM events
                    WHERE item_id=? AND action='supervisor_decision_applied'
                    AND json_extract(data,'$.action')='route'
                    AND json_extract(data,'$.result.admission.generation')=?
                    ORDER BY seq DESC LIMIT 1""", (item['id'], item['attempt'] - 1)).fetchone()
                if decision:
                    route_note = decision[0]
            shared = evidence_hint(related_evidence(con, item['id'])) if open_items else ''
            return packet, open_items, plan, original_goal, project_tag, route_note, shared
    # Only this single transaction is retried, never later context preparation.
    packet, open_items, plan, original_goal, project_tag, route_note, shared = (
        retry_initial_read(load_context) if retry_initial_read else load_context()
    )
    if not open_items:
        return None
    if packet:
        brief,criteria = packet_brief(plan,packet,open_items)
    else:
        brief, criteria = original_instructions(item, original_goal)
    if route_note:
        brief += "\nOriginal supervisor handoff: " + route_note
    message = brief + "\nAcceptance: " + criteria + shared
    browser = (project_tag in ("SAMPLE", "SAMPLE-Private") and item['payload'].get('browser_required') is not False
               and (not item['payload'].get('source_task') or authorized_browser_scope(cfg, item)))
    message += workspace_guidance(cfg.get("workspace"), project_tag, browser, [row["key"] for row in open_items])
    if project_tag == "SAMPLE" and browser:
        message += "\n\n" + SAMPLE_ACCEPTANCE
    if cfg.get("issue_log"):
        from business_sheet_sync import issue_view
        view = issue_view(store,cfg)
        targets = {r["id"] for r in open_items}
        facts = [r for r in view["items"] if r["item_id"] in targets]
        if facts or view["source"]["status"] != "read":
            message += "\nBusiness status comes from the bound Issue log; test results require execution evidence; only a signed member receipt is sign-off. Report source gaps rather than inferring a status.\n"
            message += json.dumps({"source":view["source"],"items":facts},ensure_ascii=False)
    for row in open_items:
        context = action(store,cfg,"plan",{"item_id":row["id"],"operation":"show"})
        for handoff in reversed(context["handoffs"][:3]):
            message += "\nPrior work for " + row["key"] + ": " + handoff["note"]
        if context["member_review"] and context["member_review"]["decision"] == "changes":
            message += "\nMember requested changes: " + context["member_review"]["note"]
        work = context["plan"]
        if not work or not work["steps"]:
            continue
        states = {m["logical_key"]:m["state"] for m in work["members"]}
        steps = []
        for step in work["steps"]:
            if step["payload"].get("member_basis"):
                message += "\nAcceptance basis for " + row["key"] + ": " + step["payload"]["member_basis"]
            key = step["key"]
            if states[key] == "completed":
                continue
            line = f"{key} [{states[key]}]: {step['title']}"
            prerequisites = [d for d in step["depends_on"] if states[d] != "completed"]
            if prerequisites:
                line += " — check prerequisites: " + ", ".join(prerequisites)
            if step["payload"].get("criteria"):
                line += " — " + str(step["payload"]["criteria"])
            steps.append(line)
        lines = "\n".join(steps) if steps else "Verify the original acceptance criteria; do not redo accepted work."
        message += "\nOriginal checklist for " + row["key"] + ":\n" + lines
    keys = [r["key"] for r in open_items]
    payload = item.get("payload") or {}
    frontier = store.exploration_frontier(item["id"])
    guidance = (item.get("checkpoint") or {}).get("investigation_guidance")
    template_block = execution_template_guidance(
        mode=payload.get("execution_mode"),
        roles=payload.get("roles"),
        has_failure=bool(frontier["attempts_recorded"]),
    )
    if template_block:
        message += "\n\n" + template_block
    binding = item_space_binding(item)
    if payload.get("space_id") or payload.get("profile") or payload.get("role") or payload.get("environment") or binding["business_objects"]:
        bind_bits = []
        if payload.get("environment"):
            bind_bits.append(f"environment={payload['environment']}")
        if payload.get("space_id"):
            bind_bits.append(f"prior_space_reference={payload['space_id']}")
        if payload.get("profile"):
            bind_bits.append(f"profile_hint={payload['profile']}")
        if payload.get("role"):
            bind_bits.append(f"role_hint={payload['role']}")
        if binding["business_objects"]:
            bind_bits.append("business_scope=" + ",".join(binding["business_objects"]))
        message += "\nTask context (Profile hints are not observed login state; use the role needed for each action): " + ", ".join(bind_bits)
    # Inject bounded, high-signal knowledge pointers (verified paths + relevant source entrypoints)
    # without dumping full knowledge bases into worker context.
    latest_err = None
    if frontier.get("dead_ends"):
        latest_err = frontier["dead_ends"][-1].get("raw_error") or frontier["dead_ends"][-1].get("observed")
    message += knowledge_handoff(store, cfg, item, payload.get("brief"), error_text=latest_err)
    frontier_block = format_frontier_prompt(frontier, guidance=guidance)
    if frontier_block:
        message += "\n\n" + frontier_block
    prior_receipt_error = item.get("checkpoint", {}).get("receipt_error")
    if prior_receipt_error:
        message += (
            "\n\nPrevious turn receipt was REJECTED by the harness: " + str(prior_receipt_error) +
            ". Return the exact assignment and delivery keys; unfinished work only needs a concrete error and next action."
        )
    message += "\n\n" + DELIVERY_RESPONSIBILITY
    message += "\n\n" + WITHIN_ASSIGNMENT
    message += "\n\n" + SUPERVISOR_HANDOFF
    message += verification_instructions(item["payload"])
    receipt = {"format":"toolkit.return.v1", "assignment_id":item["id"], "results":[{"key":key} for key in keys]}
    message += ('\nReturn only the completed JSON object below, without Markdown. Keep results as an array '
                'and keep each key inside its array entry. Add outcome to each entry. For outcome="observed", '
                'include evidence={source,summary,expected,observed} with a concrete reference and matching typed values. '
                'Observed means the underlying acceptance check matched, not that your investigation finished. '
                'Before returning, compare each expected and observed value recursively, including JSON types. '
                'Negative example: expected={"eligible_loans":1}, observed={"eligible_loans":0}. '
                'Return outcome="partial", keep both original values in evidence, add next with the next legal check, '
                'and never copy one value into the other or substitute counts of checks performed. '
                'For unfinished work return outcome="partial", error (the actual blocker), next (the next useful action), '
                'and any available evidence references. A detailed toolkit.failure.v1 report is optional; '
                'use it only when you have concrete facts to support its classification. The host retains '
                'the actual request, session, trace, and raw return. Never invent a check or call an unfinished result observed.\n'
                + RECEIPT_GUIDANCE + '\n' + json.dumps(receipt,ensure_ascii=False))
    return message, keys


def verification_instructions(payload):
    from business_acceptance import BILL_GUIDE, requires_vat_bill
    guide = "\n" + BILL_GUIDE if requires_vat_bill(payload.get("criteria")) else ""
    if "config_target" in payload:
        guide += ("\nRead back the persisted template after the change. Return evidence.observed.config_readback "
                  "with template_id, version and fields. Compare it against this original target: "
                  + json.dumps(payload["config_target"], ensure_ascii=False))
    return guide


def original_instructions(item, original_goal):
    """Read an existing original without requiring a fabricated DSH packet."""
    payload = item["payload"]
    brief = payload.get("brief")
    if not isinstance(brief, str) or not brief.strip():
        brief = "Original goal: " + original_goal + "\nOriginal item: " + item["title"]
    criteria = payload.get("criteria") or payload.get("acceptance")
    if not criteria:
        criteria = ("Verify the requested result against the original goal and saved sources. "
                    "No separate acceptance criterion was recorded. Establish the concrete check "
                    "from those sources, retain observed evidence, and explain any unresolved "
                    "criterion in the supervisor handoff without inventing success.")
    elif not isinstance(criteria, str):
        criteria = json.dumps(criteria, ensure_ascii=False)
    return brief, criteria


def one_shot_instructions(item, intent):
    """Workbench goal items have no DSH brief or batch; honor only explicit scope."""
    envelope = {"format":"toolkit.return.v1","assignment_id":item["id"],
                "results":[{"key":item["key"]}]}
    brief = ("One explicitly authorized execution for the original item. Complete the stated objective "
             "within its existing workspace and task scope, retaining the original evidence and checkpoints.\n"
             "Objective: " + intent["objective"] + "\nAcceptance: " + intent["criteria"]
             + "\nReturn a JSON object using these exact IDs: "
             + json.dumps(envelope,ensure_ascii=False)
             + "\nFor outcome observed include evidence {source,summary,expected,observed} with matching typed values. "
               "For unfinished work return outcome partial, error (actual blocker), next (next useful action), "
               "and available evidence references. A detailed toolkit.failure.v1 is optional when supported by facts. "
               "Provider output is not business completion. "
               "Return this execution's evidence to the host; the host retains continuation ownership.")
    brief += "\n" + RECEIPT_GUIDANCE
    brief += verification_instructions(item["payload"])
    browser = item['payload'].get('browser_required') is not False
    brief += workspace_guidance(intent.get("workspace"), intent.get("project_tag"), browser, [item["key"]])
    if intent.get("project_tag") == "SAMPLE" and browser:
        brief += "\n\n" + SAMPLE_ACCEPTANCE
    binding = item_space_binding(item)
    payload = item.get("payload") or {}
    scoped = {key:payload[key] for key in ("space_id","profile","role","environment","roles")
              if payload.get(key)}
    if binding["business_objects"]:
        scoped["business_objects"] = binding["business_objects"]
    if scoped:
        brief += "\nTask context (prior browser references and intended roles, not observed login state): " + json.dumps(scoped,ensure_ascii=False)
    return brief + "\n\n" + DELIVERY_RESPONSIBILITY + "\n\n" + SUPERVISOR_HANDOFF,[item["key"]]
