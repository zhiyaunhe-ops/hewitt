"""Per-harness operational views; no inferred nested calls or semantic scores."""
import hashlib
import json
import re
from collections import Counter, defaultdict


RECEIPT_KINDS = ('confirmed_ack', 'wait_timeout', 'aborted_before_dispatch', 'unknown', 'transport_failure')


def json_object(raw):
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return None
    return raw


def runtime_workbook_checks(call, event):
    """Only a named runtime verification call can supply independent range evidence."""
    if not (call['name'] == 'mcp__yonclaw_tasks__task_verify_item' or
            (call['namespace'], call['name']) == ('mcp__yonclaw_tasks', 'task_verify_item')):
        return []
    if event.get('is_error') is True:
        return []
    value = json_object(event.get('text'))
    if isinstance(value, list) and len(value) == 1 and isinstance(value[0], dict):
        value = json_object(value[0].get('text'))
    if isinstance(value, dict):
        value = value.get('result', value)
    if isinstance(value, dict) and value.get('isError') is True:
        return []
    if isinstance(value, dict):
        value = value.get('content', value)
    if isinstance(value, list) and len(value) == 1 and isinstance(value[0], dict):
        value = json_object(value[0].get('text'))
    if not isinstance(value, dict) or value.get('configured') is not True:
        return []
    evidence = value.get('evidence')
    if not isinstance(evidence, dict) or evidence.get('source') != 'independent item validators':
        return []
    checks = evidence.get('checks')
    if not isinstance(checks, list):
        return []
    return [{'source': check['source'], 'sheet': check['sheet'], 'range': check['range'],
             'status': check['artifact_status'], 'next_action': check['next_action']}
            for check in checks if isinstance(check, dict) and check.get('type') == 'xlsx_range'
            and all(isinstance(check.get(key), str) for key in ('source', 'sheet', 'range', 'artifact_status', 'next_action'))]


def command_output(event):
    """Read the transport header separately from the subprocess records it returned."""
    raw = event.get('text')
    if isinstance(raw, list):
        blocks = [b['text'] for b in raw if isinstance(b, dict) and isinstance(b.get('text'), str)]
    else:
        blocks = [raw]
    first = blocks[0] if blocks else None
    header = first.partition('\n')[0].rstrip('\r') if isinstance(first, str) else ''
    if header == 'Script completed' or header.startswith(('Script running with cell ID ', 'Script failed')):
        status = ('succeeded' if header == 'Script completed' else
                  'unknown' if header.startswith('Script running') else 'failures')
        body = re.split(r'(?m)^(?:Final output|Output):\s*\n', first, maxsplit=1)
        records = blocks[1:]
        if len(body) == 2 and body[1].strip():
            records = [body[1], *records]
    else:
        record = json_object(first)
        if not isinstance(record, dict) or type(record.get('exit_code')) is not int:
            return None
        status = 'succeeded' if record['exit_code'] == 0 else 'failures'
        records = [record]
    result = {'outer_status': 'failures' if event.get('is_error') is True else status,
              'processes': [], 'artifact_checks': []}
    for raw_record in records:
        decoded = json_object(raw_record)
        for process in decoded if isinstance(decoded, list) else [decoded]:
            if isinstance(process, dict) and process.get('status') == 'fulfilled':
                process = process.get('value')
            if not isinstance(process, dict) or type(process.get('exit_code')) is not int:
                continue
            locator = {'chunk_id': process['chunk_id']} if isinstance(process.get('chunk_id'), str) else {}
            result['processes'].append({'source': 'exec_command', 'exit_code': process['exit_code'], **locator})
            stdout = process.get('output')
            if not isinstance(stdout, str):
                continue
            exported = False
            for line in stdout.splitlines():
                exporter = re.match(r'^Artifact Tool exit code (-?\d+)(?: after export)?[.]', line)
                if exporter:
                    result['processes'].append({'source': 'artifact_tool', 'exit_code': int(exporter[1]), **locator})
                    exported = True
                elif exported and line.startswith('{'):
                    check = json_object(line)
                    if not isinstance(check, dict) or type(check.get('passed')) is not bool:
                        continue
                    if not ('output_sha256' in check or isinstance(check.get('changed_cells_by_sheet'), dict)):
                        continue
                    digest = check.get('output_sha256') or check.get('sha256')
                    if isinstance(digest, str) and re.fullmatch(r'[0-9a-fA-F]{64}', digest):
                        result['artifact_checks'].append({'status': 'reported_passed' if check['passed'] else 'reported_failed',
                                                          'sha256': digest.lower(), **locator})
    return result


def receipt_output(tool, event):
    """Classify only the dispatcher's output envelope, never an agent's message body."""
    raw = event.get('text')
    if event.get('is_error') is True:
        return 'transport_failure'
    if isinstance(raw, str):
        value = raw.strip()
        if value == 'aborted before dispatch':
            return 'aborted_before_dispatch'
        if raw == '' and tool in ('send_message', 'followup_task') and event.get('output_present', True):
            return 'empty_interaction'
        if re.match(r'^(?:failed to parse function arguments:|agent_name `[^`]+` is reserved$|'
                    r'error:\s+|(?:transport (?:error|failure|closed)|connection (?:error|refused|reset|closed)|'
                    r'ECONNRESET|ECONNREFUSED)\b)', value, re.I):
            return 'transport_failure'
        try:
            raw = json.loads(value)
        except ValueError:
            return 'unknown'
    if not isinstance(raw, dict):
        return 'unknown'
    error = raw.get('error')
    result = raw.get('result')
    if (raw.get('isError') is True or raw.get('is_error') is True or raw.get('ok') is False
            or raw.get('status') in ('error', 'failed') or isinstance(error, str) and error.strip()
            or isinstance(error, dict) and ('code' in error or 'message' in error)
            or isinstance(result, dict) and result.get('isError') is True):
        return 'transport_failure'
    if tool == 'wait_agent' and isinstance(raw.get('timed_out'), bool):
        return 'wait_timeout' if raw['timed_out'] else 'confirmed_ack'
    if tool == 'spawn_agent' and isinstance(raw.get('task_name'), str) and raw['task_name'].strip():
        return 'confirmed_ack'
    if tool == 'interrupt_agent' and isinstance(raw.get('previous_status'), (str, dict)) and raw['previous_status']:
        return 'confirmed_ack'
    if tool == 'list_agents' and isinstance(raw.get('agents'), list) and all(
            isinstance(agent, dict) and isinstance(agent.get('agent_name'), str) and agent['agent_name']
            and agent.get('agent_status') for agent in raw['agents']):
        return 'confirmed_ack'
    return 'unknown'


def interaction_event(row):
    payload = row.get('payload')
    if row.get('type') != 'event_msg' or not isinstance(payload, dict) or payload.get('type') != 'item_completed':
        return None
    item = payload.get('item')
    if (isinstance(item, dict) and item.get('type') == 'SubAgentActivity' and item.get('kind') == 'interacted'
            and isinstance(item.get('id'), str) and (item.get('agent_thread_id') or item.get('agent_path'))):
        return item.get('id')
    return None


def coordination_evidence(call):
    if 'receipt_outputs' not in call:
        return {}
    receipts = {}
    for kind, line in call['receipt_outputs']:
        if kind == 'empty_interaction':
            interaction_line = call.get('interaction_line')
            kind = 'confirmed_ack' if interaction_line else 'unknown'
            line = interaction_line or line
        receipts.setdefault(kind, line)
    if len(receipts) == 1:
        kind, line = next(iter(receipts.items()))
    else:
        kind = 'unknown'
        line = call['receipt_outputs'][-1][1] if receipts else None
    return {'coordination_receipt': kind, 'receipt_line': line}


def tool_identity(call):
    namespace, name = call.get('namespace') or '', call.get('name') or 'unknown'
    return namespace + '::' + name if namespace else name


def component_identity(call):
    namespace, name = call.get('namespace') or '', call.get('name') or ''
    if namespace.startswith('mcp__'):
        return namespace, 'mcp_service'
    if name.startswith('mcp__') and '__' in name[5:]:
        return 'mcp__' + name[5:].rsplit('__', 1)[0], 'mcp_service'
    return namespace or 'native', 'native_tools'


def metrics(calls, call_metrics):
    # call_metrics groups arguments within one tool; provide its full identity
    # and a stable session prefix so namespaces/sessions never form false repeats.
    scoped = [{**c, 'name': tool_identity(c), 'args_hash': c['session_key'] + ':' + c['args_hash']} for c in calls]
    return call_metrics(scoped)


def evidence(calls):
    ordered = sorted(calls, key=lambda c: ({'failures': 0, 'unknown': 1, 'succeeded': 2}.get(c['status'], 3), c['start']))
    fields = ('file', 'line', 'call_id', 'status', 'error_type', 'duration_ms', 'name', 'namespace')
    return [{**{k: call.get(k) for k in fields},
             **{k: call[k] for k in ('coordination_receipt', 'receipt_line', 'command_results') if k in call}}
            for call in ordered[:20]]


def build_operational(sessions, skills, call_metrics):
    by_harness, ledger = defaultdict(list), []
    for session in sessions:
        harness = session['source_id'].removesuffix('-archived')
        key = hashlib.sha256((harness + ':' + session['session_id']).encode()).hexdigest()
        calls = [{**c, 'harness': harness, 'role': session['role'], 'session_id': session['session_id'],
                  'session_key': key} for c in session['tool_calls']]
        ledger.extend(calls)
        by_harness[harness].append((session, calls))
    result = []
    for harness, entries in sorted(by_harness.items()):
        calls = [c for _, values in entries for c in values]
        def row(name, selected, used, kind):
            return {'name': name, 'kind': kind, **metrics(selected, call_metrics),
                    'invoked_sessions': used, 'usage_share': used / len(entries) if entries else None,
                    'observation_status': 'observed' if used else 'no-sample', 'evidence': evidence(selected)}
        skill_rows = []
        for skill in skills:
            selected = [c for c in calls if skill['name'] in c['skills']]
            used = sum(skill['name'] in s['skills'] for s, _ in entries)
            skill_rows.append({**row(skill['name'], selected, used, 'skill'), 'repository': skill['repository']})
        repositories = []
        for repository in sorted({s['repository'] for s in skills}):
            names = {s['name'] for s in skills if s['repository'] == repository}
            selected = [c for c in calls if names.intersection(c['skills'])]
            used = sum(bool(names.intersection(s['skills'])) for s, _ in entries)
            repositories.append(row(repository, selected, used, 'repository'))
        groups, tools = defaultdict(list), defaultdict(list)
        kinds = {}
        for call in calls:
            identity, kind = component_identity(call)
            groups[identity].append(call)
            kinds[identity] = kind
            tools[tool_identity(call)].append(call)
        group_rows = [row(name, values, len({c['session_key'] for c in values}), kinds[name]) for name, values in groups.items()]
        tool_rows = [row(name, values, len({c['session_key'] for c in values}), 'tool') for name, values in tools.items()]
        receipts = Counter(c['coordination_receipt'] for c in calls if 'coordination_receipt' in c)
        result.append({'id': harness, 'role': entries[0][0]['role'], 'active_sessions': len(entries),
                       'coordination_receipts': {'calls': sum(receipts.values()), **{k: receipts[k] for k in RECEIPT_KINDS}},
                       'metrics': metrics(calls, call_metrics), 'skills': skill_rows, 'repositories': repositories,
                       'components': sorted(group_rows, key=lambda r: (-r['failures'], -r['calls'], r['name'])),
                       'tools': sorted(tool_rows, key=lambda r: (-r['failures'], -r['calls'], r['name']))})
    return {'coordination_receipt_version': 1, 'harnesses': result, 'observed_tool_calls': ledger}
