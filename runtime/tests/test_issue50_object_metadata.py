"""Issue 50: business labels are audit metadata, never cross-item reservations."""
import tempfile
import unittest
from pathlib import Path
from runtime import Store

class NoBusinessLocksTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.s = Store(Path(temp.name)/'fixture.sqlite3')
        self.t = self.s.create_task('Test #50', 'original-level safety')['id']

    def test_raw_labels_even_logical_looking_cannot_acquire_another_item(self):
        labels = ['template:T', 'template:T:field:F', 'document:one', 'logical-step:other:spoof']
        first = self.s.add_item(self.t,'a','a',resources=labels)
        second = self.s.add_item(self.t,'b','b',resources=labels)
        a = self.s.claim(self.t,'one',item_key='a')
        self.s.abandon(first['id'],a['claim_token'],'actual external save unknown')
        self.assertIsNone(self.s.claim(self.t,'repeat',item_key='a'))
        self.assertEqual(second['id'], self.s.claim(self.t,'two',item_key='b')['id'])

    def test_same_logical_original_fenced_across_real_plan_revisions_only(self):
        steps = lambda title:[{'key':'save','title':title,'input_keys':[], 'resources':['template:T']}]
        self.s.set_plan(self.t,'first',steps('original'))
        old = self.s.claim(self.t,'old')
        self.s.set_plan(self.t,'second',steps('changed'),expected_plan_revision=1)
        self.s.abandon(old['id'],old['claim_token'],'unknown effect')
        other = self.s.create_task('Another original','different operation')['id']
        self.s.set_plan(other,'first',steps('original'))
        self.assertIsNone(self.s.claim(self.t,'no replay of same original'))
        self.assertIsNotNone(self.s.claim(other,'execute distinct original'))
