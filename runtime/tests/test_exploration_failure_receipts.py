"""Harness-enforced two-tier failure receipts, 5-gate goal_failure checks,
'investigating' ("待调查") state, and Harness-triggered reflection cycles."""
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import daemon  # noqa: E402
import providers  # noqa: E402
from exploration import evaluate_goal_failure_gates, validate_failure_receipt  # noqa: E402
from runtime import Store, TaskError  # noqa: E402


def continuable_receipt(hypothesis='Try template refReturn', next_hyp='Inspect entity refRetAttrCode', ruled_out=True):
    return {
        'format': 'toolkit.failure.v1',
        'failure_level': 'path_failure',
        'category': 'unexplored_path',
        'summary': f'Attempted {hypothesis}; did not change runtime display.',
        'raw_error': 'HTTP 400 RULE_SAVE_ERR_4012: expression syntax rejected on field vcurrency',
        'tried': [{
            'hypothesis': hypothesis,
            'action': f'Executed {hypothesis} and reloaded form',
            'observed': 'Runtime value unchanged',
            'raw_error': 'HTTP 400 RULE_SAVE_ERR_4012: expression syntax rejected on field vcurrency',
            'evidence': 'evidence/attempt.png',
            'ruled_out': ruled_out,
        }],
        'consulted_sources': [{
            'source': 'handbook',
            'reference': '6.6 UI template settings',
            'specific_query': 'RULE_SAVE_ERR_4012 vcurrency refReturn expression syntax in UI template',
            'finding': 'Only covers show/hide, not currency display code',
        }],
        'remaining_hypotheses': [{
            'hypothesis': next_hyp,
            'next_action': f'Inspect metadata for {next_hyp}',
            'requires': 'none',
        }],
        'unblock_condition': None,
        'continuable': True,
    }


def execution_stop_receipt(category='permission_limit'):
    return {
        'format': 'toolkit.failure.v1',
        'failure_level': 'execution_stop',
        'category': category,
        'summary': 'Tenant admin role missing for script publish API.',
        'raw_error': 'HTTP 403 B4002: current user lacks metadata_script_publish privilege',
        'tried': [{
            'hypothesis': 'Publish validation script via profile1 admin',
            'action': 'POST /iuap-yonbuilder-designer/script/publish',
            'observed': 'HTTP 403 B4002 permission denied',
            'raw_error': 'HTTP 403 B4002: current user lacks metadata_script_publish privilege',
            'evidence': 'work/publish_403.json',
            'ruled_out': True,
        }],
        'consulted_sources': [{
            'source': 'live_system',
            'reference': 'POST /iuap-yonbuilder-designer/script/publish',
            'specific_query': 'B4002 metadata_script_publish privilege requirement on UAT tenant',
            'finding': 'Requires tenant security administrator authorization',
        }],
        'remaining_hypotheses': [{
            'hypothesis': 'Publish script after role grant',
            'next_action': 'Re-run publish after metadata_script_publish role is granted',
            'requires': 'none',
        }],
        'unblock_condition': 'Tenant admin grants metadata_script_publish privilege to UAT account',
        'continuable': False,
    }


def full_goal_failure_receipt():
    return {
        'format': 'toolkit.failure.v1',
        'failure_level': 'goal_failure',
        'goal_achievability': 'impossible',
        'category': 'platform_limit',
        'summary': 'Cross-tenant real-time rule save cannot access external ERP ledger without vendor API enablement.',
        'raw_error': 'ERR_RULE_ENGINE_5021: sandbox rule expression prohibits outbound HTTP call to external host',
        'tried': [{
            'hypothesis': 'Invoke external FX endpoint inside rule formula',
            'action': 'Save rule expression calling external REST URL in YonBuilder rule editor',
            'observed': 'Save rejected with sandbox restriction error ERR_RULE_ENGINE_5021',
            'raw_error': 'ERR_RULE_ENGINE_5021: sandbox rule expression prohibits outbound HTTP call to external host',
            'evidence': 'evidence/rule_save_5021.json',
            'ruled_out': True,
        }],
        'root_cause_hypotheses': [{
            'hypothesis': 'YonBuilder rule sandbox blocks outbound network calls by architectural design',
            'supporting_evidence': 'evidence/rule_save_5021.json + Handbook R6_2505_1 p.412 rule sandbox policy',
            'status': 'confirmed',
        }],
        'consulted_sources': [
            {
                'source': 'handbook',
                'reference': 'R6_2505_1 Rule Engine p.412',
                'specific_query': 'ERR_RULE_ENGINE_5021 sandbox outbound HTTP restriction in rule formula',
                'finding': 'Rule expressions execute in an isolated sandbox without network sockets.',
            },
            {
                'source': 'youzone_coach',
                'reference': 'coach-session-20261204#msg-14',
                'specific_query': 'YonBIP R6 ERR_RULE_ENGINE_5021 rule formula vs OpenAPI webhook alternative for FX sync',
                'finding': 'Confirmed rule formulas cannot make outbound calls; scheduled integration task requires tenant OpenAPI license.',
            },
        ],
        'alternatives_evaluated': [{
            'approach': 'Use scheduled YonLinker/OpenAPI sync job writing bd_currrate',
            'status': 'ruled_out',
            'reason': 'Tenant license lacks YonLinker scheduled connector module (error LIC_404_CONNECTOR)',
            'evidence': 'evidence/yonlinker_license_check.png',
            'new_information': 'Confirmed YonLinker connector module is unlicensed in this tenant; only vendor entitlement or manual import works.',
        }],
        'human_intervention': {
            'why_human_only': 'Only the project owner can approve purchasing/enabling the YonLinker license or switch to daily manual rate upload.',
            'required_inputs': [
                'Decision: procure/enable YonLinker OpenAPI connector or approve daily Excel rate import workflow',
                'If procuring: vendor entitlement ticket ID for UAT tenant',
            ],
        },
        'remaining_hypotheses': [{
            'hypothesis': 'Enable YonLinker connector after commercial approval',
            'next_action': 'Configure YonLinker FX job once tenant entitlement is active',
            'requires': 'human_decision',
        }],
        'unblock_condition': 'Owner decides between YonLinker entitlement or daily manual import fallback',
        'continuable': False,
    }


def valid_reflection(plan_adjustment='Switch from UI rule editor to entity metadata inspection'):
    return {
        'evidence_analysis': 'Rule save returned RULE_SAVE_ERR_4012 on UI template expression; this is a path failure, not proof of goal impossibility.',
        'root_cause_assessment': 'Template refReturn only overrides UI visibility, whereas entity metadata owns display attribute mapping.',
        'knowledge_plan_or_findings': 'Handbook 6.6 confirmed template scope; next verify CommonExpenseBillVO entity metadata.',
        'plan_adjustment': plan_adjustment,
    }


class ScriptedProvider:
    name = 'scripted'

    def __init__(self, *responses):
        self.responses = list(responses)
        self.contexts = []

    def run(self, context, request_id, timeout=1800, on_tick=None, on_event=None):
        self.contexts.append(context)
        return self.responses.pop(0)


class FailureReceiptContractTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / 'tasks.sqlite3')
        self.task = self.store.create_task('exploration fixture', 'prove two-tier failure and reflection')
        self.store.configure_task(self.task['id'], enabled=True, max_turns=10, max_seconds=600)

    def tearDown(self):
        self.temp.cleanup()

    def test_two_tier_failure_and_permission_budget_isolation(self):
        path_r = validate_failure_receipt(continuable_receipt())
        self.assertEqual(('path_failure', 'unproven'), (path_r['failure_level'], path_r['goal_achievability']))

        perm_r = validate_failure_receipt(execution_stop_receipt('permission_limit'))
        self.assertEqual(('execution_stop', 'unproven'), (perm_r['failure_level'], perm_r['goal_achievability']))

        budget_r = validate_failure_receipt({
            **execution_stop_receipt('budget_exhausted'),
            'consulted_sources': [],
            'unblock_condition': 'Turn/time budget increased by supervisor',
        })
        self.assertEqual(('execution_stop', 'unproven'), (budget_r['failure_level'], budget_r['goal_achievability']))

        # Permission limits and budget exhaustion MUST NEVER be interpreted as goal_failure
        for stop_cat in ('permission_limit', 'budget_exhausted'):
            with self.subTest(category=stop_cat):
                bad = {**full_goal_failure_receipt(), 'category': stop_cat}
                with self.assertRaisesRegex(TaskError, 'cannot be interpreted as business goal impossibility'):
                    validate_failure_receipt(bad)

        # path_failure can never claim goal_achievability=impossible
        with self.assertRaisesRegex(TaskError, 'cannot claim goal_achievability=impossible'):
            validate_failure_receipt({**continuable_receipt(), 'goal_achievability': 'impossible'})

    def test_five_mandatory_gates_for_goal_failure(self):
        ok = validate_failure_receipt(full_goal_failure_receipt())
        self.assertEqual(('goal_failure', 'impossible'), (ok['failure_level'], ok['goal_achievability']))
        self.assertTrue(evaluate_goal_failure_gates(ok)['passed'])

        # Gate 1: locatable_failure — vague summary "保存失败" rejected
        g1 = full_goal_failure_receipt()
        g1['raw_error'] = '保存失败'
        g1['tried'][0]['raw_error'] = '失败'
        with self.assertRaisesRegex(TaskError, 'locatable_failure'):
            validate_failure_receipt(g1)

        # Gate 2: explainable_failure — unknown cause must keep diagnosing, not declare goal_failure
        g2 = full_goal_failure_receipt()
        g2['root_cause_hypotheses'] = [{
            'hypothesis': '原因未知',
            'supporting_evidence': 'evidence/rule_save_5021.json',
            'status': 'unknown',
        }]
        with self.assertRaisesRegex(TaskError, 'explainable_failure'):
            validate_failure_receipt(g2)

        # Gate 3: knowledge_investigated — generic "这个功能能不能实现" rejected
        g3 = full_goal_failure_receipt()
        g3['consulted_sources'] = [{
            'source': 'youzone_coach',
            'reference': 'coach-1',
            'specific_query': '这个功能能不能实现？',
            'finding': 'Probably not supported.',
        }]
        with self.assertRaisesRegex(TaskError, 'knowledge_investigated'):
            validate_failure_receipt(g3)

        # Gate 4: alternatives_evaluated — repeating same initial path or mechanical retry rejected
        g4_same = full_goal_failure_receipt()
        g4_same['alternatives_evaluated'] = [{
            'approach': g4_same['tried'][0]['hypothesis'],
            'status': 'tried',
            'reason': 'Tried the exact same rule expression three times',
            'evidence': 'evidence/rule_save_5021.json',
            'new_information': 'Still returned the same error on retry 3',
        }]
        with self.assertRaisesRegex(TaskError, 'alternatives_evaluated'):
            validate_failure_receipt(g4_same)

        g4_filler = full_goal_failure_receipt()
        g4_filler['alternatives_evaluated'][0]['new_information'] = '重试'
        with self.assertRaisesRegex(TaskError, 'alternatives_evaluated'):
            validate_failure_receipt(g4_filler)

        # Gate 5: human_intervention_justified — missing human_intervention rejected
        g5 = full_goal_failure_receipt()
        g5['human_intervention'] = None
        with self.assertRaisesRegex(TaskError, 'human_intervention_justified'):
            validate_failure_receipt(g5)

    def test_provider_normalizer_enforces_investigating_and_two_tier_rules(self):
        context = {'item': {'checkpoint': {}}}
        for reported in (
            {'decision': 'blocked', 'note': 'stuck'},
            {'decision': 'investigating', 'note': 'path failed'},
            {'decision': 'blocked', 'note': 'still have ideas', 'failure_receipt': continuable_receipt()},
        ):
            with self.subTest(reported=reported['note']):
                partial = providers.normalize_result({**reported, 'checkpoint': {'actual': 7}}, context)
                self.assertTrue(partial['receipt_issue'])
                self.assertIsNone(partial['failure_receipt'])
                self.assertEqual({'actual': 7}, partial['checkpoint'])
                self.assertEqual(reported['note'], partial['note'])
                with self.assertRaises(providers.ProviderError):
                    providers.normalize_result(reported, {**context, 'supervision': {}})

        # decision=investigating accepts path_failure receipts cleanly
        inv = providers.normalize_result({
            'decision': 'investigating',
            'note': 'rule save path failed; needs reflection',
            'failure_receipt': continuable_receipt(),
        }, context)
        self.assertEqual(('investigating', 'path_failure'), (inv['decision'], inv['failure_receipt']['failure_level']))

        # decision=blocked accepts honest execution_stop (permission_limit)
        stop = providers.normalize_result({
            'decision': 'blocked',
            'note': 'permission gate',
            'failure_receipt': execution_stop_receipt('permission_limit'),
        }, context)
        self.assertEqual('execution_stop', stop['failure_receipt']['failure_level'])

    def test_stall_enters_investigating_and_harness_enforces_reflection_before_exit(self):
        item = self.store.add_item(self.task['id'], 'fx-explore', 'Investigate exchange rate sync')
        provider = ScriptedProvider(
            {'decision': 'continue', 'checkpoint': {'step': 1}, 'note': 'ruled out A',
             'failure_receipt': continuable_receipt('Check daily bd_currrate', 'Check monthly bd_adjustrate')},
            {'decision': 'continue', 'checkpoint': {'step': 2}, 'note': 'retried A',
             'failure_receipt': continuable_receipt('Check daily bd_currrate', 'Check monthly bd_adjustrate')},
            {'decision': 'continue', 'checkpoint': {'step': 3}, 'note': 'retried A again',
             'failure_receipt': continuable_receipt('Check daily bd_currrate', 'Check monthly bd_adjustrate')},
            {'decision': 'done', 'checkpoint': {'step': 4}, 'note': 'verified monthly rate table',
             'evidence': {'source': 'work/monthly.png', 'summary': 'Verified', 'expected': 1, 'observed': 1}},
        )
        self.assertEqual(('continue', 'pending'), (daemon.run_once(self.store, provider)['decision'],
                                                   self.store.get_task(self.task['id'])['items'][0]['state']))
        self.assertEqual('pending', daemon.run_once(self.store, provider)['state'])

        # Turn 3 hits stall -> Harness transitions to 'investigating' ("待调查") instead of directly 'blocked'!
        r3 = daemon.run_once(self.store, provider)
        self.assertEqual(('investigating', 'investigating'), (r3['decision'], r3['state']))

        # Store.state() surfaces investigating separately and points next -> resolve_investigation
        digest = self.store.state()
        self.assertEqual(1, digest['investigating'])
        self.assertEqual(['fx-explore'], digest['tasks'][0]['investigating'])
        self.assertEqual('resolve_investigation', digest['next']['action'])

        # Harness-triggered reflection packet is persisted with 5-gate audit
        inv = self.store.get_investigation(item['id'])
        self.assertIsNotNone(inv['open'])
        self.assertEqual('toolkit.reflection.v1', inv['open']['reflection_packet']['protocol'])
        self.assertFalse(inv['open']['reflection_packet']['goal_failure_gate_audit']['passed'])

        # Worker cannot claim an investigating item, and wake_item cannot bypass reflection!
        self.assertIsNone(daemon.run_once(self.store, provider))
        with self.assertRaisesRegex(TaskError, 'resolve_investigation'):
            self.store.wake_item(item['id'], 'blind wake')

        with self.assertRaisesRegex(TaskError, 'guarded supervisor recovery'):
            self.store.resolve_investigation(
                item['id'], 'redispatch', valid_reflection(),
                next_hypothesis='Check monthly bd_adjustrate', adjusted_plan='Inspect monthly table')

        # The host supervisor supplies this private gate only after verifying
        # the exact prior executor and effects. Isolate the reflection rules
        # below; supervisor-actions tests exercise that external evidence gate.
        def resolve_guarded(decision, reflection, **kwargs):
            with self.store.tx() as con:
                return self.store._resolve_investigation_locked(
                    con, item['id'], decision, reflection,
                    guarded_provider_recovery=True, **kwargs)

        # Attempting goal_failure with an unexplored_path receipt OR an incomplete 5-gate receipt is REJECTED
        with self.assertRaisesRegex(TaskError, 'unexplored_path'):
            resolve_guarded('goal_failure', valid_reflection())
        with self.assertRaisesRegex(TaskError, '5-gate'):
            resolve_guarded(
                'goal_failure', valid_reflection(),
                failure_receipt={**full_goal_failure_receipt(), 'alternatives_evaluated': []},
            )
        self.assertEqual('investigating', self.store.get_task(self.task['id'])['items'][0]['state'])

        # Attempting redispatch with an already ruled-out dead end is REJECTED (anti-mechanical-retry)
        with self.assertRaisesRegex(TaskError, 'ruled-out dead end'):
            resolve_guarded(
                'redispatch', valid_reflection(),
                next_hypothesis='Check daily bd_currrate',
                adjusted_plan='Retry daily table again',
            )

        # Valid reflection + novel next_hypothesis moves investigating -> pending and injects guidance!
        resolved = resolve_guarded(
            'redispatch', valid_reflection('Inspect monthly bd_adjustrate sync'),
            next_hypothesis='Check monthly bd_adjustrate',
            adjusted_plan='Query monthly bd_adjustrate table and verify UI mapping',
        )
        self.assertEqual('pending', resolved['state'])
        self.assertEqual('redispatch', resolved['investigation']['decision'])

        # Turn 4 runs with injected investigation_guidance and completes!
        r4 = daemon.run_once(self.store, provider)
        self.assertEqual('completed', r4['state'])
        guidance_seen = provider.contexts[3].get('investigation_guidance')
        self.assertIsNotNone(guidance_seen)
        self.assertEqual('Check monthly bd_adjustrate', guidance_seen['next_hypothesis'])

    def test_resolve_investigation_supports_execution_stop_and_five_gate_goal_failure(self):
        # Case A: permission_limit -> execution_stop (honest stop, goal_achievability=unproven)
        i_perm = self.store.add_item(self.task['id'], 'perm-item', 'Permission-gated script publish')
        c1 = self.store.claim(self.task['id'], 'worker-1', item_key='perm-item')
        self.store.defer(
            i_perm['id'], c1['claim_token'], {'step': 1}, 'subagent hit 403',
            investigating=True, failure_receipt=execution_stop_receipt('permission_limit'),
        )
        # Cannot declare goal_failure on permission_limit
        with self.assertRaisesRegex(TaskError, 'execution_stop'):
            self.store.resolve_investigation(i_perm['id'], 'goal_failure', valid_reflection())
        stopped = self.store.resolve_investigation(i_perm['id'], 'execution_stop', valid_reflection('Wait for tenant admin role'))
        self.assertEqual('blocked', stopped['state'])
        self.assertEqual('unproven', stopped['checkpoint']['terminal_adjudication']['goal_achievability'])

        # Case B: verified 5-gate goal_failure -> allowed to terminate as goal_failure
        i_goal = self.store.add_item(self.task['id'], 'goal-item', 'Outbound HTTP in sandbox rule')
        c2 = self.store.claim(self.task['id'], 'worker-2', item_key='goal-item')
        self.store.defer(
            i_goal['id'], c2['claim_token'], {'step': 1}, 'rule save failed',
            investigating=True, failure_receipt=continuable_receipt('Direct outbound HTTP in rule', 'Check YonLinker'),
        )
        ended = self.store.resolve_investigation(
            i_goal['id'],
            'goal_failure',
            valid_reflection('All 5 gates verified; escalate to owner for YonLinker entitlement or manual fallback'),
            failure_receipt=full_goal_failure_receipt(),
        )
        self.assertEqual('blocked', ended['state'])
        self.assertEqual('goal_failure', ended['checkpoint']['terminal_adjudication']['decision'])
        self.assertTrue(ended['checkpoint']['terminal_adjudication']['goal_failure_gate_audit']['passed'])


if __name__ == '__main__':
    unittest.main()
