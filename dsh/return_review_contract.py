"""Final-response format for a granted verification return, shaped before the native turn.

The ledger still validates the evidence, original identity, wait condition and
business transition. Nothing in a schema grants permission to apply a verdict.
"""


def _object(**fields):
    return {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}


def verification_return_schema(originals):
    """Constrain new verification reviews only. An empty reviews array abstains."""
    if not originals:
        raise ValueError("A scoped review needs at least one original")
    text = {"type": "string"}
    integer = {"type": "integer"}
    fact = {"anyOf": [text, {"type": "number"}, {"type": "boolean"}, {"type": "array", "items": text}]}
    readback = _object(source=text, summary=text, expected=fact, observed=fact)
    witness = {"anyOf": [
        _object(native_tool_item_id=text, **readback["properties"]),
        _object(native_result_reference=text, **readback["properties"]),
    ]}
    keys = ("task_id", "item_id", "generation", "seq", "request_id")
    def pinned(value):
        return {"type": "integer" if type(value) is int else "string", "enum": [value]}
    original = _object(**{k: {"type": pinned(originals[0][k])["type"],
                              "enum": list(dict.fromkeys(o[k] for o in originals))} for k in keys})
    required = dict(reason=text, gap=text, next_action=text, next_owner=text, prerequisite=text)
    retry = _object(ready_to_retry={"type": "boolean", "enum": [True]}, **required,
                    previous_request_id={"type": "string", "enum": list(dict.fromkeys(o["request_id"] for o in originals))},
                    readback={"$ref": "#/$defs/readback"})
    verify = _object(verify_only={"type": "boolean", "enum": [True]}, **required, criteria=text,
                     previous_request_id=retry["properties"]["previous_request_id"])
    wait = _object(wait_for={"anyOf": [
        _object(event_id=text, event_type=text),
        _object(item_id=text, generation=integer, state={"type": "string", "enum": ["completed","pending","blocked","superseded"]}),
    ]}, **required)
    human = _object(human_action_required={"type": "boolean", "enum": [True]}, **required,
                    wait_for=_object(kind=pinned("human_response")), problem=text,
                    attempted_checks={"type":"array", "items":_object(check=text, result=text)},
                    why_agent_cannot_resolve=text, human_action=text, recommendation=text,
                    resume_plan=text, impact=text, options={"type":"array", "items":text})
    def review(verdict, details):
        return _object(verdict=pinned(verdict), original={"$ref": "#/$defs/original"}, note=text,
                       details=details, evidence={"$ref": "#/$defs/evidence"})
    return {**_object(version=pinned(1), reviews={"type": "array", "items": {"anyOf": [
        review("completed", _object()), review("not_completed", {"anyOf": [retry, wait, human, verify]}),
    ]}}), "$defs": {"original": original, "readback": readback, "evidence": witness}}
