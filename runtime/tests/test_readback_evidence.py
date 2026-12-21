"""Independent supervision evidence stays with one tool, request, and item generation."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT/"runtime"),str(ROOT/"dsh")]

from readback_evidence import resolve, readback


class ReadbackTests(unittest.TestCase):
    def setUp(self):
        self.row = dict(id="original",task_id="queue",key="key",attempt=6,request="request",goal=1,plan=2)
        self.call = dict(server_name="yonclaw_tasks",tool_name="task_call",
                         arguments=dict(action="inspect_attempt",arguments=dict(request_id="request")))
        self.value = dict(item_id="original",generation=6,request_id="request",attempt_status="unknown",
                          provider_session_id="separate",certainty="unknown",known=False,execution_terminal=True)
        self.answer = dict(route="escalate",finding="Exit is not an effect",next="Read original record",
                           quote='"attempt_status":"unknown","certainty":"unknown","known":false')

    def check(self, answer, value):
        return resolve(self.row,json.dumps(answer),[("tool",self.call,json.dumps(value))])

    def test_json_selection_is_typed_not_quoted(self):
        _,proof = self.check(self.answer,self.value)
        self.assertNotIn("quote",proof)
        self.assertEqual("inspect_attempt",proof["source"])
        self.assertIs(proof["fields"]["known"],False)
        self.assertEqual("request",proof["request_id"])
        fields = dict(known=False,execution_terminal=True)
        _,proof = self.check(dict(self.answer,fields=fields),self.value)
        self.assertEqual(fields,proof["fields"])

    def test_no_join_across_generations_calls_or_types(self):
        for change in (dict(item_id="other"),dict(generation=5),dict(request_id="old"),
                       dict(known=0),dict(certainty="known")):
            self.assertFalse(self.check(self.answer,dict(self.value,**change))[0])
        for quote in ('"known":false,"known":true','"certainty":"unknown","known":0'):
            self.assertFalse(self.check(dict(self.answer,quote=quote),self.value)[0])
        raw = json.dumps(self.answer)
        calls = [(str(n),self.call,json.dumps(dict(self.value,**d)))
                 for n,d in enumerate((dict(known=True),dict(certainty="known")))]
        self.assertFalse(resolve(self.row,raw,calls)[0])

    def test_empty_evidence_projection_is_not_a_negative_business_finding(self):
        self.call["arguments"]=dict(action="get_attempt_evidence",arguments=dict(item_id="original",attempt=6))
        fields = dict(attempt_filter=6,attempts=[],available=False)
        answer = dict(self.answer,quote=json.dumps(fields))
        value = dict(item_id="original",**fields)
        _,proof = self.check(answer,value)
        self.assertEqual("evidence",proof["source"])
        self.assertEqual(fields,proof["fields"])
        self.assertNotIn("execution_terminal",proof)
        for change in (dict(item_id="other"),dict(attempt_filter=4),dict(available=0),dict(attempts=[{}])):
            self.assertFalse(self.check(answer,dict(value,**change))[0])

    def test_exact_text_on_another_or_stale_handoff_is_not_a_witness(self):
        self.call["arguments"]=dict(action="get_supervisor_handoff",arguments=dict(handoff_id="handoff"))
        answer = dict(self.answer,quote="a literal observation")
        value = dict(id="handoff",item_id="original",task_id="queue",generation=6,state="queued",
                     goal_revision=1,plan_revision=2,note=answer["quote"])
        self.assertTrue(self.check(answer,value)[0])
        for change in (dict(item_id="other"),dict(state="stale"),dict(plan_revision=3)):
            self.assertFalse(self.check(answer,dict(value,**change))[0])

    def test_current_lifecycle_reason_only_explains_an_escalation(self):
        self.row["state"]="blocked"
        self.call["arguments"]=dict(action="get_supervision",arguments=dict(item_id="original"))
        answer = dict(self.answer,quote="No provider run is allowed.")
        value = dict(item_id="original",task_id="queue",original_item_id="original",independent=True,
                     generation=6,goal_revision=1,plan_revision=2,lifecycle_state="blocked",
                     supervisor_state="stale",note="old recommendation",
                     reasons=[dict(code="item_blocked",message=answer["quote"])])
        self.assertEqual("lifecycle",self.check(answer,value)[1]["source"])
        self.assertFalse(self.check(dict(answer,quote=value["note"]),value)[0])
        self.assertFalse(self.check(dict(answer,route="acceptance"),value)[0])
        self.assertFalse(self.check(answer,dict(value,lifecycle_state="running"))[0])

    def test_compression_message_is_not_the_final_response(self):
        session = str(uuid4())
        def event(role, **part):
            return json.dumps(dict(sessionId=session,message=dict(role=role,content=[part])))
        lines = [event("ASSISTANT",type="tool_use",toolUseId="tool",toolName="mcp",input=json.dumps(self.call)),
                 event("USER",type="tool_result",toolUseId="tool",isError=False,output=json.dumps(self.value)),
                 event("ASSISTANT",type="text",text="[ACP] Compressed 15 messages"),
                 event("ASSISTANT",type="text",text=json.dumps(self.answer))]
        from io import StringIO
        for failed in (False,True):
            transcript = "\n".join(lines)
            if failed:
                transcript = transcript.replace('"isError": false','"isError": true')
            with patch.object(Path,"open",return_value=StringIO(transcript)):
                answer,proof = readback(ROOT,session,self.row)
                self.assertEqual(not failed,bool(answer))
                self.assertEqual(not failed,"tool" in proof)
