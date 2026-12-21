"""Capability-limited original review by the existing Codex workspace wake.

The local host binding explicitly whitelists originals. No capability is
returned to a model; the final answer is an untrusted typed proposal, read by
the host for the exact delivered native turn and applied via Store supervision.
"""
import json

from runtime import TaskError, packed


FIELDS = frozenset(("task_id","item_id","generation","seq","request_id"))
VERDICTS = frozenset(("completed","not_completed"))
FORBIDDEN = frozenset(("workspace","queue","queue_id","project_tag","permission_mode",
                       "authorization","allowed_task_ids","provider_config","sql"))


def review_grants(binding, target):
    config = binding.get('workspace_return_review') if isinstance(binding,dict) else None
    if not isinstance(config,dict) or config.get('enabled') is not True \
            or config.get('target_id') != target:
        return set()
    approved = config.get('allowed_originals')
    if not isinstance(approved,list):
        return set()
    return {(p.get('task_id'),p.get('item_id')) for p in approved
             if isinstance(p,dict) and set(p)=={'task_id','item_id'}
             and all(isinstance(v,str) and v for v in p.values())}


def authorized_members(binding, target, members):
    pairs = review_grants(binding, target)
    return [m for m in members if m.get('request_id') and (m['task_id'],m['item_id']) in pairs]


def valid_wait_condition(wait, human_required=False):
    if not isinstance(wait,dict):
        return False
    nonblank=lambda value:isinstance(value,str) and bool(value.strip())
    if human_required:
        return wait=={'kind':'human_response'}
    if set(wait)=={'item_id','generation','state'}:
        return (nonblank(wait['item_id']) and type(wait['generation']) is int
                and wait['generation']>=0 and nonblank(wait['state'])
                and wait['state'] in {'completed','pending','blocked','superseded'})
    if set(wait)=={'event_id','event_type'}:
        return nonblank(wait['event_id']) and nonblank(wait['event_type'])
    return False


def parse_proposals(text, members):
    if not isinstance(text,str) or len(text.encode('utf-8')) > 64*1024:
        return {}
    try:
        packet=json.loads(text)
    except ValueError:
        return {}
    if (not isinstance(packet,dict) or set(packet)!={'version','reviews'}
            or type(packet.get('version')) is not int or packet['version'] != 1
            or not isinstance(packet.get('reviews'),list)):
        return {}
    seen={}
    for entry in packet['reviews']:
        if not isinstance(entry,dict) or set(entry)!={'original','verdict','note','details','evidence'}:
            continue
        target=entry['original']
        if (not isinstance(target,dict) or set(target)!=FIELDS
                or type(target['generation']) is not int or type(target['seq']) is not int
                or target not in members):
            continue
        k=target['seq']
        if k in seen:
            seen[k]=None
            continue
        if (not isinstance(entry['verdict'],str) or entry['verdict'] not in VERDICTS
                or not isinstance(entry['note'],str) or not entry['note'].strip()
                or not isinstance(entry['details'],dict) or set(entry['details']) & FORBIDDEN
                or not isinstance(entry['evidence'],dict)
                or not any(isinstance(entry['evidence'].get(key),str)
                           and entry['evidence'][key].strip()
                           for key in ('native_tool_item_id','native_result_reference'))):
            seen[k]=None
            continue
        d=entry['details']
        if 'verify_only' in d:
            if (entry['verdict'] != 'not_completed' or d['verify_only'] is not True
                    or set(d) != {'verify_only','previous_request_id','criteria','reason','gap',
                                  'next_action','next_owner','prerequisite'}
                    or d['previous_request_id'] != target['request_id']
                    or not isinstance(d['criteria'],str) or not d['criteria'].strip()
                    or not entry['evidence'].get('native_result_reference')
                    or 'native_tool_item_id' in entry['evidence']):
                continue
        if ('human_answer_pending' in d or 'retry_held' in d or
                ('verification_request_id' in d and (
                    not isinstance(d['verification_request_id'], str) or not d['verification_request_id'].strip()
                    or entry['verdict'] != 'not_completed'
                    or any(k in d for k in ('wait_for', 'ready_to_retry', 'human_action_required'))))):
            seen[k]=None
            continue
        if entry['verdict']=='not_completed':
            if (not all(isinstance(d.get(key),str) and d[key].strip()
                        for key in ('reason','gap','next_action','next_owner','prerequisite'))
                    or not (d.get('verify_only') is True or d.get('ready_to_retry') is True or
                            'verification_request_id' in d or
                            valid_wait_condition(d.get('wait_for'), d.get('human_action_required') is True))):
                seen[k]=None
                continue
            if d.get('ready_to_retry') is True and (d.get('wait_for') or d.get('human_action_required')):
                seen[k]=None
                continue
        seen[k]=entry
    return {k:v for k,v in seen.items() if v}


def queue_bound_safe_review(store,original,binding,target):
    from supervisor_return_ack import original_return_identity
    if original not in authorized_members(binding,target,[original]):
        return "explicit_original_scope_required"
    typed=binding.get("supervisor")
    ids=typed.get("task_ids") if isinstance(typed,dict) else None
    if (not isinstance(typed,dict) or typed.get("enabled") is not True
            or not isinstance(ids,list) or not all(isinstance(i,str) for i in ids)
            or original['task_id'] not in ids):
        return "typed_supervisor_not_bound"
    task_id,item_id,generation=(original[k] for k in ("task_id","item_id","generation"))
    with store.tx() as con:
        if original_return_identity(con,task_id,item_id,generation)!=original:
            return "original_changed"
        task,item=store.row(con,"tasks",task_id),store.row(con,"items",item_id)
        base=store._supervision_view_locked(con,item)
        if (task["paused"] or item["lease_until"] is not None
                or item["state"] not in ("needs_verification","investigating","blocked")
                or not base["independent"] or base["disposition"]!="need_help"):
            return "original_not_eligible_for_supervision"
        prior=con.execute("""SELECT 1 FROM supervisor_handoffs WHERE item_id=? AND generation=? AND
            (state IN ('claimed','unknown','queued','waiting','needs_human') OR
             (state='resolved' AND json_extract(packet,'$.source_return.seq')=?)) LIMIT 1""",
            (item_id,generation,original["seq"])).fetchone()
        if prior:
            return "existing_typed_supervision_owner"
        # The existing coordinator selects its supported provider at claim.
        # This only requests exact supervision and cannot start/retry business.
        store._supervision_enqueue_locked(con,task,item,base["reasons"],"codex")
        return "queued_existing_typed_supervision"


def _result_witness(store, original, turn, ref, continuation):
    """Distinguish a structured Hewitt evidence read from incidental mentions."""
    refs = turn.get("effective_tool_references") or {}
    if not isinstance(refs, dict):
        return None
    candidates = refs.get(ref.lower(), [])
    reads = (turn.get("hewitt_result_references") or {}).get(ref, [])
    if not reads:
        # The answer and the queue read can both mention the same request.
        # Require a unique tool witnessing the pair. The handoff timestamp
        # and queued verify revision are independently checked before claim.
        if len(candidates) > 1 and continuation and ref == continuation["verification"]:
            pair = refs.get(continuation["handoff_id"], [])
            candidates = [tool for tool in candidates if tool in pair]
        return candidates[0] if len(candidates) == 1 else None
    # Repeated reads of one immutable row are equivalent, but only for its
    # own original and session. A UUID in unrelated tool output is not proof.
    if reads[-1] not in candidates:
        return None
    with store.read_snapshot() as con:
        row = con.execute("""SELECT 1 FROM attempt_evidence v JOIN attempts a
            ON a.task_id=v.task_id AND a.item_id=v.item_id AND a.generation=v.attempt
                AND a.provider_session_id=v.session_id
            WHERE v.id=? AND a.task_id=? AND a.item_id=? AND a.generation=? AND a.id=?
                AND v.trace_status='captured' AND v.tool_call_count>0""",
            (ref, original["task_id"], original["item_id"], original["generation"],
             original["request_id"])).fetchone()
    return reads[-1] if row else None


def _queue_verification(store, original, proposal, binding, target, turn, binding_file):
    """One scoped, witnessed readback. A receipt, a wait or a retry is not this decision."""
    from bridge import inherited_execution_scope, supervisor_route_scope
    from recovery_dispatch import enqueue
    from pathlib import Path
    evidence = proposal['evidence']
    ref = evidence.get('native_result_reference')
    if (not binding_file or not isinstance(ref, str) or
            not turn.get('hewitt_result_references', {}).get(ref)):
        return {'status': 'missing_verification_witness'}
    try:
        store.validate_observation(evidence)
        cfg = dict(binding, _binding_file=str(Path(binding_file).resolve()))
        with store.read_snapshot() as con:
            scope = supervisor_route_scope(cfg, store, original['task_id'], snapshot=con)
        if (target != 'workspace:' + str(Path(scope['workspace']).resolve())
                or original['item_id'] not in scope.get('supervisor_item_ids', [original['item_id']])):
            return {'status': 'outside_exact_review_scope'}
        details = proposal['details']
        request = enqueue(store, original['task_id'], original['item_id'], original['generation'],
                          proposal['note'], cfg=inherited_execution_scope(cfg, scope),
                          purpose='verify', objective=details['next_action'], criteria=details['criteria'],
                          expected_request_id=original['request_id'],
                          review_witness=(original, target, ref))
        return {'status': 'verification_queued', 'request_id': request['id']}
    except (TaskError, ValueError) as exc:
        return {'status': 'verification_rejected', 'reason': str(exc)[:300]}


def submit_bound_proposal(store, original, proposal, binding, target, native_turn, *, continuation=None,
                          binding_file=None):
    """The caller is the watcher that read the exact approved native turn."""
    if (original not in authorized_members(binding,target,[original]) or proposal.get('original')!=original
            or original["item_id"] in ((binding.get("sample_return_wake") or {}).get("external_item_ids") or [])):
        return {"status":"outside_exact_review_scope"}
    if (not isinstance(native_turn,dict) or native_turn.get('status')!='completed'
            or not native_turn.get('thread_id') or not native_turn.get('turn_id')):
        return {"status":"native_turn_not_proven"}
    # A completed turn's answer alone does not prove a performed check.
    observed_tools=native_turn.get('effective_tool_items')
    if not isinstance(observed_tools,list) or not observed_tools:
        return {"status":"native_turn_has_no_tool_witness"}
    evidence=proposal.get('evidence')
    if not isinstance(evidence,dict):
        return {"status":"native_evidence_not_from_this_turn"}
    ident=evidence.get('native_tool_item_id')
    if ident is None and isinstance(evidence.get('native_result_reference'),str):
        ident = _result_witness(store, original, native_turn, evidence['native_result_reference'], continuation)
    if not isinstance(ident,str) or ident not in observed_tools:
        return {"status":"native_evidence_not_from_this_turn"}
    if 'verify_only' in proposal['details']:
        if continuation or proposal['details']['verify_only'] is not True:
            return {'status': 'invalid_verification_transition'}
        return _queue_verification(store, original, proposal, binding, target, native_turn, binding_file)
    public_evidence={k:v for k,v in evidence.items() if k!='native_result_reference'}
    proposal={**proposal,'evidence':{**public_evidence,'native_tool_item_id':ident}}
    details = proposal["details"]
    # The workspace proposal is untrusted. Reject incomplete escalations
    # before taking a claim that could strand an otherwise runnable original,
    # and downgrade non-major/technical escalations to autonomous agent help.
    if details.get("human_action_required") is True:
        from human_decision_gate import classify_escalation
        payload = {**details, "evidence": proposal["evidence"]}
        required = ("problem", "attempted_checks", "evidence", "why_agent_cannot_resolve",
                    "human_action", "options", "recommendation", "resume_plan", "impact")
        def _nonempty(v):
            return isinstance(v, (str, list, dict)) and bool(v) and (not isinstance(v, str) or bool(v.strip()))
        if any(not _nonempty(payload.get(k)) for k in required):
            return {"status": "incomplete_human_escalation"}
        gate = classify_escalation(payload)
        if not gate["allowed"]:
            details = {**details, "human_action_required": False,
                       "human_escalation_rejected_reason": gate["reason"],
                       "human_escalation_decision_class": gate["decision_class"]}
            proposal = {**proposal, "details": details}
        else:
            try:
                store._validate_human_escalation(payload)
            except TaskError:
                return {"status": "incomplete_human_escalation"}
    verification = details.get("verification_request_id")
    if continuation:
        # A response UUID in free text is insufficient. Match both current
        # versions against successful Hewitt tool reads from this exact turn.
        if native_turn.get("hewitt_handoff_reads", {}).get(continuation["handoff_id"]) != continuation["updated"]:
            return {"status":"missing_handoff_readback"}
        try:
            store.validate_observation(proposal["evidence"])
        except TaskError:
            return {"status":"missing_handoff_evidence"}
    if verification or (continuation and continuation["verification"]):
        if (not continuation or not verification or verification != continuation["verification"]
                or native_turn.get("hewitt_verification_reads", {}).get(verification) != continuation["revision"]):
            return {"status":"verification_request_not_confirmed"}
    verdict=proposal['verdict']
    details={**proposal['details'],'workspace_verdict':verdict}
    action=('verified' if verdict=='completed' else
            'retry' if details.get('ready_to_retry') is True else
            'need_human_action' if details.get('human_action_required') is True else 'need_help')
    job=store._claim_exact_return_review(original,"Codex workspace return reviewer",
                                        continuation=continuation, settle_only=action != 'retry')
    if not job:
        return {"status":"original_changed_or_already_owned"}
    if job.get("deferred") == "supervisor_slot_busy":
        return {"status":"supervisor_slot_busy"}
    token=job['claim_token']; ident=job['id']
    try:
        if action == 'retry':
            store.validate_observation(proposal['evidence'])
            readback = store.validate_observation(details.get('readback'))
            if packed(readback['expected']) != packed(readback['observed']):
                # The negative verdict is supported, but the proposed full retry is not.
                # Keep the evidence and the narrower next action on the same waiting original.
                action = 'need_help'
                details.update(ready_to_retry=False, retry_held='prior_effect_readback_mismatch')
        if action in ('verified','retry'):
            # No model-supplied route. Retry remains subject to the existing
            # exact termination, readback, validator and resource safeguards.
            store.apply_supervision_decision(ident,token,
                {'version':1,'handoff_id':ident,'action':action,'note':proposal['note'],
                 'details':details,'evidence':proposal['evidence']},
                allowed_task_ids=[original['task_id']])
        else:
            details={**details,'evidence':proposal['evidence']}
            store.finish_supervision(ident,token,action,proposal['note'],details=details)
        return {"status":"typed_decision_committed"}
    except (TaskError, ValueError) as exc:
        # This is a synchronous host-only claim: no advanced provider was
        # launched under it. Finish safely via the existing nondecisive help
        # channel. The observer must NOT count this fallback as a decision.
        try:
            store.finish_supervision(ident,token,'need_help','Exact return review rejected by host',
                {'next_action':'Inspect the rejected typed contract before safe review',
                 'evidence':{'source':'supervisor_host','reason':str(exc)[:1200]}})
        except (TaskError, ValueError):
            # A concurrent state change fences even the safe help receipt.
            # The normal supervisor lifecycle owns its lease recovery.
            pass
        return {"status":"typed_decision_rejected","reason":str(exc)[:300]}
