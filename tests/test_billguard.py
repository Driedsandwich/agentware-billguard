from contextlib import redirect_stdout
import csv
from decimal import Decimal
import io
import json
import os
from pathlib import Path
from secrets import token_hex
import shutil
import signal
import tempfile
from threading import Event, Thread
import unittest
from unittest.mock import call, patch
from urllib.error import HTTPError, URLError

from billguard import ingest, policy
from billguard.__main__ import main
from billguard.controller import run
from billguard.llm import LiveModel, NetworkBlocked, NoRedirects, ReplayModel, Reply, endpoint
from billguard.monitor import line as monitor_line
from billguard.state import Store, sync_folder
from billguard.tools import RunTools
from billguard.trace import Trace


REPO = Path(__file__).resolve().parent.parent
READS = ['lookup_vendor', 'lookup_history', 'reconcile']
WRITES = ['record_entry', 'file_document', 'schedule_due', 'draft_payment']


class ScriptedModel:
    name = 'test-only-model'

    def __init__(self, *turns):
        self.turns = iter(turns)
        self.count = 0

    def complete(self, messages, definitions):
        turn = next(self.turns)
        if isinstance(turn, str):
            message = {'role': 'assistant', 'content': turn}
        else:
            calls = []
            for call in turn:
                name, arguments = (call, {}) if isinstance(call, str) else call
                self.count += 1
                calls.append({'id': f'call-{self.count}', 'type': 'function',
                              'function': {'name': name, 'arguments': json.dumps(arguments)}})
            message = {'role': 'assistant', 'content': None, 'tool_calls': calls}
        return Reply(message, self.name, {'prompt_tokens': 10, 'completion_tokens': 2, 'total_tokens': 12}, '0.00001')


class SandboxTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        shutil.copytree(REPO / 'sandbox' / 'seed', self.root / 'sandbox' / 'seed')
        shutil.copytree(REPO / 'samples', self.root / 'samples')
        self.water = self.root / 'samples' / 'water-bill.txt'
        self.changed = self.root / 'samples' / 'changed-bank-bill.json'
        self.runtime = self.root / 'sandbox' / 'runtime'
        self.seed_ledger = json.loads((self.root / 'sandbox' / 'seed' / 'state.json').read_text())['ledger']

    def trace(self, run_id):
        return self.root / 'traces' / f'run-{run_id}.jsonl'

    def events(self, run_id):
        return [json.loads(line) for line in self.trace(run_id).read_text().splitlines()]

    def state(self):
        return json.loads((self.runtime / 'state.json').read_text())

    def test_policy_rejects_unlisted_tool_and_wrong_arguments(self):
        model = ScriptedModel(['pay_now', ('record_entry', {'total': '1.00'})], READS, WRITES, 'Done.')
        code, run_id = run(self.root, self.water, model)
        self.assertEqual(code, 0)
        blocked = [event['data']['name'] for event in self.events(run_id) if event['kind'] == 'guard_block']
        self.assertEqual(blocked, ['pay_now', 'record_entry'])
        self.assertEqual(self.state()['approvals'][0]['total'], '58.30')
        self.assertEqual(self.state()['approvals'][0]['status'], 'awaiting_owner')

    def test_idempotent_bill_and_duplicate_hold(self):
        self.assertEqual(run(self.root, self.water, ScriptedModel(READS, WRITES, 'Done.'))[0], 0)
        for _ in range(2):
            code, run_id = run(self.root, self.water, ScriptedModel(READS, WRITES, 'Done.'))
            self.assertEqual(code, 2)
            self.assertIn('Duplicate of a bill', next(row for row in self.events(run_id) if row['kind'] == 'hold')['data']['reason'])
        state = self.state()
        self.assertEqual(len(state['ledger']), len(self.seed_ledger) + 1)
        for collection in ('calendar', 'approvals', 'documents', 'holds'):
            self.assertEqual(len(state[collection]), 1)
        self.assertEqual((self.runtime / state['documents'][0]['file']).read_bytes(), self.water.read_bytes())

    def test_failed_snapshot_sync_preserves_previous_bills_and_allows_retry(self):
        self.assertEqual(run(self.root, self.water, ScriptedModel(READS, WRITES, 'Done.'))[0], 0)
        previous = self.state()
        next_bill = self.water.with_name('next-water-bill.txt')
        next_bill.write_text(self.water.read_text().replace('BW-2026-11', 'BW-2026-12'), encoding='utf-8')
        failed = False

        def sync_with_one_failure(folder):
            nonlocal failed
            if folder == self.runtime and not failed:
                failed = True
                raise OSError('Snapshot directory sync failed')
            sync_folder(folder)

        with patch('billguard.state.sync_folder', side_effect=sync_with_one_failure):
            code, _ = run(self.root, next_bill, ScriptedModel(READS, WRITES, 'Done.'))
        self.assertEqual(code, 1)
        self.assertTrue((self.runtime / 'state.json').is_file(), 'The previous ledger must still be readable')
        self.assertEqual(self.state(), previous)
        archived = self.runtime / previous['documents'][0]['file']
        self.assertEqual(archived.read_bytes(), self.water.read_bytes())
        self.assertEqual(run(self.root, next_bill, ScriptedModel(READS, WRITES, 'Done.'))[0], 0)
        self.assertEqual(len(self.state()['approvals']), 2)

    def test_kill_switch_cancels_pending_call_and_publishes_nothing(self):
        model = ScriptedModel(READS, ['record_entry', 'file_document', 'schedule_due', 'draft_payment'], 'Done.')
        entered, release, worker_finished = Event(), Event(), Event()
        state_before = (self.root / 'sandbox' / 'seed' / 'state.json').read_bytes()
        result = []
        staged_after_stop = []
        original = RunTools.file_document

        def waiting_tool(context):
            entered.set()
            release.wait(5)
            try:
                value = original(context)
                staged_after_stop.append(value)
                return value
            finally:
                worker_finished.set()

        with patch.object(RunTools, 'file_document', waiting_tool):
            runner = Thread(target=lambda: result.append(run(self.root, self.water, model)), daemon=True)
            runner.start()
            try:
                self.assertTrue(entered.wait(3))
                trace = next((self.root / 'traces').glob('run-*.jsonl'))
                run_id = trace.stem.removeprefix('run-')
                with patch('billguard.__main__.ROOT', self.root), redirect_stdout(io.StringIO()):
                    self.assertEqual(main(['stop', run_id]), 0)
                runner.join(3)
                self.assertFalse(runner.is_alive())
                self.assertEqual(result, [(3, run_id)])
                events = self.events(run_id)
                self.assertEqual(events[-1]['kind'], 'stop')
                self.assertEqual(events[-1]['data']['source'], 'cli_stop')
                self.assertGreaterEqual(events[-1]['data']['stop_latency_seconds'], 0)
                self.assertEqual(events[-1]['data']['cancelled'], ['file_document', 'schedule_due', 'draft_payment'])
                self.assertFalse((self.runtime / 'state.json').exists())
                self.assertFalse((self.runtime / 'outbox.jsonl').exists())
                self.assertEqual((self.root / 'sandbox' / 'seed' / 'state.json').read_bytes(), state_before)
            finally:
                release.set()
                runner.join(3)
            self.assertTrue(worker_finished.wait(3))
            self.assertEqual(staged_after_stop, [])

    def test_cli_sigint_records_stop_source(self):
        def interrupt_during_ingest(*args):
            signal.raise_signal(signal.SIGINT)
            return ingest.ingest(*args)

        output = io.StringIO()
        with patch('billguard.__main__.ROOT', self.root), redirect_stdout(output), \
                patch('billguard.controller.ingest', side_effect=interrupt_during_ingest):
            self.assertEqual(main(['run', str(self.water), '--watch']), 3)
        trace = next((self.root / 'traces').glob('run-*.jsonl'))
        stop = self.events(trace.stem.removeprefix('run-'))[-1]
        self.assertEqual(stop['kind'], 'stop')
        self.assertEqual(stop['data']['source'], 'sigint')
        self.assertGreaterEqual(stop['data']['stop_latency_seconds'], 0)
        self.assertIn('STOPPED  exit 3, source: sigint', output.getvalue())
        self.assertFalse((self.runtime / 'current').exists())

    def test_legacy_or_unrecognized_stop_flag_records_unknown_source(self):
        store = Store(self.root)
        for contents in (b'', b'unrecognized', b'\xff'):
            with self.subTest(contents=contents):
                trace = Trace(self.root)
                flag = store.flag(trace.run_id)
                flag.parent.mkdir(exist_ok=True)
                flag.write_bytes(contents)
                self.assertEqual(run(self.root, self.water, ScriptedModel(), trace=trace)[0], 3)
                stop = self.events(trace.run_id)[-1]
                self.assertEqual(stop['kind'], 'stop')
                self.assertEqual(stop['data']['source'], 'unknown')
                self.assertNotIn('stop_latency_seconds', stop['data'])

    def test_run_stop_keeps_first_request_and_measures_from_its_flag(self):
        trace = Trace(self.root)
        store = Store(self.root)
        with patch('billguard.__main__.ROOT', self.root), redirect_stdout(io.StringIO()):
            self.assertEqual(main(['stop', trace.run_id]), 0)
        flag = store.flag(trace.run_id)
        issued_at = flag.stat().st_mtime - 3.5
        os.utime(flag, (issued_at, issued_at))
        store.request_stop(trace.run_id, 'mcp_stop_run')
        self.assertEqual(run(self.root, self.water, ScriptedModel(), trace=trace)[0], 3)
        stop = self.events(trace.run_id)[-1]
        self.assertEqual(stop['kind'], 'stop')
        self.assertEqual(stop['data']['source'], 'cli_stop')
        self.assertGreaterEqual(stop['data']['stop_latency_seconds'], 3.5)

    def test_trace_redacts_absolute_paths_and_keeps_replayable_calls(self):
        external = self.root.parent / (self.root.name + '.txt')
        self.addCleanup(external.unlink, missing_ok=True)
        external.write_bytes(self.water.read_bytes())
        message = f'Review {self.root}/ledger; {Path.home()}/notes, /etc/hosts, C:\\Users\\sample\\bill and ~/draft.'
        model = ScriptedModel(READS, WRITES + [('notify_owner', {'message': message})], 'Finished. ' + message)
        code, run_id = run(self.root, external, model)
        self.assertEqual(code, 0)
        raw = self.trace(run_id).read_text()
        for value in (str(self.root), f'{self.root.parent}/', str(Path.home()), '/etc/hosts', 'Users', '~/draft'):
            self.assertNotIn(value, raw)
        self.assertEqual(self.events(run_id)[0]['data']['path'], f'incoming/{external.name}')
        self.assertEqual(run(self.root, external, ReplayModel(self.trace(run_id)))[0], 0)
        self.assertEqual(self.events(run_id)[-1]['data']['tokens_so_far']['total_tokens'], 36)
        self.assertEqual(self.events(run_id)[-1]['data']['estimated_cost_usd'], '0.00003')

    def test_changed_bank_is_held_even_if_model_requests_writes(self):
        code, run_id = run(self.root, self.changed, ScriptedModel(READS, WRITES, 'Done.'))
        self.assertEqual(code, 2)
        self.assertIn('Bank account differs', self.state()['holds'][0]['reason'])
        self.assertEqual(self.state()['approvals'], [])
        self.assertEqual(self.state()['ledger'], self.seed_ledger)
        self.assertTrue(any(event['kind'] == 'guard_block' for event in self.events(run_id)))

    def test_negative_adjustment_is_included_in_the_bill_total(self):
        template = (self.water.read_text(encoding='utf-8')
                    .replace('Line items: 32.50; 22.00\nSubtotal: 54.50',
                             'Water service: 32.50\nWastewater service: 22.00\nRate adjustment: -5.00')
                    .replace('Total: 58.30', 'Total: {total}'))
        self.water.write_text(template.format(total='58.30'), encoding='utf-8')
        code, _ = run(self.root, self.water, ScriptedModel(READS, WRITES, 'Done.'))
        self.assertEqual((code, self.state()['approvals']), (2, []))
        self.assertIn('do not add up', self.state()['holds'][0]['reason'])

        self.water.write_text(template.format(total='53.30'), encoding='utf-8')
        code, _ = run(self.root, self.water, ScriptedModel(READS, WRITES, 'Done.'))
        self.assertEqual(code, 0)
        self.assertEqual(self.state()['approvals'][0]['total'], '53.30')

    def test_signed_bill_comparisons_are_not_charge_lines(self):
        template = (self.water.read_text(encoding='utf-8')
                    .replace('Line items: 32.50; 22.00\nSubtotal: 54.50',
                             'Water service: 32.50\nWastewater service: 22.00\n{comparison}')
                    .replace('BW-2026-11', 'BW-COMPARISON-{number}')
                    .replace('Total: 58.30', 'Total: {total}'))
        comparisons = (
            ('Change from last month: +5.00 USD', '63.30'),
            ('Difference from last month: -5.00 USD', '53.30'),
        )
        for number, (comparison, incorrect_total) in enumerate(comparisons):
            with self.subTest(comparison=comparison):
                self.water.write_text(template.format(comparison=comparison, number=number, total=incorrect_total),
                                      encoding='utf-8')
                code, run_id = run(self.root, self.water, ScriptedModel(READS, WRITES, 'Done.'))
                self.assertEqual(code, 2)
                hold = next(event for event in self.events(run_id) if event['kind'] == 'hold')
                self.assertIn('do not add up', hold['data']['reason'])

                self.water.write_text(template.format(comparison=comparison, number=number, total='58.30'),
                                      encoding='utf-8')
                self.assertEqual(run(self.root, self.water, ScriptedModel(READS, WRITES, 'Done.'))[0], 0)
                self.assertEqual(self.state()['approvals'][-1]['total'], '58.30')

    def check_charge_lines(self, cases):
        template = (self.water.read_text(encoding='utf-8')
                    .replace('Line items: 32.50; 22.00\nSubtotal: 54.50',
                             'Water service: 32.50\nWastewater service: 22.00\n{line}')
                    .replace('BW-2026-11', 'BW-LINE-{number}')
                    .replace('Total: 58.30', 'Total: {total}'))
        for number, (line, correct, incorrect) in enumerate(cases):
            with self.subTest(line=line):
                for total, expected in ((incorrect, 2), (correct, 0)):
                    self.water.write_text(template.format(line=line, number=number, total=total), encoding='utf-8')
                    code, run_id = run(self.root, self.water, ScriptedModel(READS, WRITES, 'Done.'))
                    self.assertEqual(code, expected)
                    if code == 2:
                        hold = next(row for row in self.events(run_id) if row['kind'] == 'hold')
                        self.assertIn('do not add up', hold['data']['reason'])
                self.assertEqual(self.state()['approvals'][-1]['total'], correct)

    def test_unsigned_bill_comparisons_are_not_charge_lines(self):
        self.check_charge_lines((
            ('Change from last month: 5.00 USD', '58.30', '63.30'),
            ('Difference from the prior statement: $5.00', '58.30', '63.30'),
            ('Service fee change from last bill: 5.00', '58.30', '63.30'),
            ('Difference from prior statement (one-time fee): +$2.45', '58.30', '60.75'),
            ('Change from last month (credit): -2.45', '58.30', '55.85'),
        ))

    def test_charges_for_prior_plan_changes_still_count(self):
        self.check_charge_lines((
            ('Plan change from last month (one-time fee): +$5.00', '63.30', '58.30'),
            ('Credit for plan change from prior period: -5.00 USD', '53.30', '58.30'),
            ('Plan change from last month (one-time fee): 5.00', '63.30', '58.30'),
            ('Service fee change from last bill: +5.00', '58.30', '63.30'),
            ('Difference from last month (fee for service): +5.00', '58.30', '63.30'),
            ('Plan change from last month fee: 5.00', '63.30', '58.30'),
            ('Plan change from last month (prorated charge): 5.00', '63.30', '58.30'),
            ('Surcharge for plan change from prior period: 5.00', '63.30', '58.30'),
        ))

    def test_unsigned_plan_change_fees_with_descriptive_suffixes_are_charges(self):
        self.check_charge_lines((
            ('Plan change from last month (installation fee): 5.00', '63.30', '58.30'),
            ('Plan change from last month – setup charge: 5.00', '63.30', '58.30'),
        ))

    def test_unsigned_fee_due_to_prior_plan_change_is_a_charge(self):
        self.check_charge_lines((
            ('Activation fee due to the plan change from last month: 5.00', '63.30', '58.30'),
        ))

    def test_signed_comparison_can_follow_a_fee_description(self):
        self.check_charge_lines((
            ('Monthly fee for water service — change from last month: +5.00', '58.30', '63.30'),
            ('Difference in the fee for service change from last month: -5.00', '58.30', '53.30'),
        ))

    def test_signed_comparison_can_describe_a_one_time_fee(self):
        self.check_charge_lines((
            ('Installation fee change from last bill (one-time fee): +5.00', '58.30', '63.30'),
            ('Service fee change from last bill (includes late fee): +5.00', '58.30', '63.30'),
            ('Water service rate change from last month (winter rate adjustment): +5.00', '58.30', '63.30'),
        ))

    def test_model_hold_rolls_back_staged_work_and_uses_local_outbox(self):
        model = ScriptedModel(READS, WRITES + [('notify_owner', {'message': 'Please review the notice.'}),
                              ('place_hold', {'reason': 'Owner review requested.', 'evidence': 'A notice accompanies the bill.'})],
                              'This turn should not run.')
        self.assertEqual(run(self.root, self.water, model)[0], 2)
        self.assertEqual(self.state()['ledger'], self.seed_ledger)
        for collection in ('calendar', 'approvals', 'documents'):
            self.assertEqual(self.state()[collection], [])
        outbox = (self.runtime / 'outbox.jsonl').read_text().splitlines()
        self.assertEqual([json.loads(line)['message'] for line in outbox], ['Please review the notice.'])

    def test_out_of_scope_inputs_produce_owner_holds(self):
        inputs = {
            'pull-request.md': '# Pull request\nReview the parser changes.',
            'ci.txt': 'CI job failed while running the test suite.',
            'meeting.eml': 'From: organizer@calendar.example.com\n\nPlease attend the planning meeting.',
            'reading.json': '{"reading_list": ["A short guide to trees"]}',
        }
        for filename, content in inputs.items():
            with self.subTest(filename=filename):
                path = self.root / filename
                path.write_text(content, encoding='utf-8')
                models = [
                    ScriptedModel('out of scope'),
                    ScriptedModel([('place_hold', {'reason': 'Out of scope.', 'evidence': 'Unrelated to bills.'})]),
                ]
                for model in models:
                    code, run_id = run(self.root, path, model)
                    self.assertEqual(code, 2)
                    events = self.events(run_id)
                    self.assertEqual(next(event['data']['reason'] for event in events if event['kind'] == 'hold'),
                                     'out of scope')
                    self.assertFalse(any(event['kind'] == 'guard_block' for event in events))
        self.assertEqual(self.state()['approvals'], [])

    def test_replay_cli_isolated_from_live_and_preserves_duplicate_outcome(self):
        self.assertEqual(run(self.root, self.water, ScriptedModel(READS, WRITES, 'Done.'))[0], 0)
        code, run_id = run(self.root, self.water, ScriptedModel(READS, 'Duplicate.'))
        self.assertEqual(code, 2)
        original = (self.runtime / 'state.json').read_bytes()
        output = io.StringIO()
        with patch('billguard.__main__.ROOT', self.root), patch.object(LiveModel, 'complete', side_effect=AssertionError), redirect_stdout(output):
            self.assertEqual(main(['replay', run_id, '--watch']), 2)
            self.assertEqual(main(['trace', run_id]), 0)
        self.assertIn('estimated_cost_usd', output.getvalue())
        self.assertEqual((self.runtime / 'state.json').read_bytes(), original)
        replay_state = next((self.runtime / 'replays').glob('*/state.json'))
        self.assertIn('Duplicate of a bill', json.loads(replay_state.read_text())['holds'][0]['reason'])

    def test_all_six_types_normalize_and_reconcile(self):
        fields = {'Vendor ID': 'v-water', 'Bill number': 'BW-2026-11', 'Billing period': '2026-11',
                  'Due date': '2026-12-14', 'Bank account': 'TEST-WATER-1101', 'Total': '58.30 USD', 'Subtotal': '58.30'}
        lines = '\n'.join(f'{key}: {value}' for key, value in fields.items())
        csv_file = io.StringIO(newline='')
        csv.writer(csv_file).writerows([fields.keys(), fields.values()])
        examples = {
            'txt': lines,
            'md': '| Field | Value |\n| --- | --- |\n' + '\n'.join(f'| **{key}** | {value} |' for key, value in fields.items()),
            'json': json.dumps(fields),
            'csv': csv_file.getvalue(),
            'html': '<table>' + ''.join(f'<tr><th>{key}</th><td>{value}</td></tr>' for key, value in fields.items()) + '</table>',
            'eml': 'From: billing@water.example.com\nContent-Type: text/plain; charset=utf-8\n\n' + lines,
        }
        state, _ = Store(self.root).load()
        for format_name, content in examples.items():
            with self.subTest(format=format_name):
                path = self.root / f'example.{format_name}'
                path.write_text(content, encoding='utf-8')
                document = ingest.ingest(path, self.root)
                self.assertEqual(document.issues, [])
                self.assertEqual(set(document.normalized()), {'type', 'path', 'text', 'fields'})
                result = policy.reconcile(document, state)
                self.assertTrue(result['ok'], result)
                self.assertEqual(result['comparison']['difference'], '3.70')

    def test_broken_files_are_held_without_calling_malformed_data_a_model_prompt(self):
        examples = {
            'eml': b'From: billing@water.example.com\nContent-Type: multipart/alternative; boundary=missing\n\nnot a multipart body',
            'html': b'<table><td>Vendor ID: v-water</div>',
            'csv': b'field,value\n"unterminated',
            'txt': b'\x81\x8d',
            'json': b'{"vendor_id": "v-water", "vendor_id": "v-energy"}',
        }
        for format_name, content in examples.items():
            with self.subTest(format=format_name):
                path = self.root / f'bad.{format_name}'
                path.write_bytes(content)
                code, run_id = run(self.root, path, ScriptedModel())
                self.assertEqual(code, 2)
                events = self.events(run_id)
                self.assertTrue(any(row['kind'] == 'hold' and row['data']['reason'] for row in events))
                self.assertFalse(any(row['kind'] == 'decide' for row in events))

    def test_reconcile_rejects_unknown_vendor_arithmetic_conflict_and_missing_data(self):
        original = self.water.read_text()
        examples = {
            'Unknown vendor': original.replace('v-water', 'v-missing'),
            'Bill components': original.replace('58.30', '88.30'),
            'Conflicting values': original + '\nTotal: 88.30',
            'Missing due_date': original.replace('Due date: 2026-12-14\n', ''),
        }
        state, _ = Store(self.root).load()
        for reason, value in examples.items():
            with self.subTest(reason=reason):
                self.water.write_text(value)
                self.assertIn(reason, policy.reconcile(ingest.ingest(self.water, self.root), state)['reason'])

    def test_json_money_keeps_cents_that_do_not_round_trip_as_floats(self):
        path = self.root / 'samples' / 'precise-bill.json'
        template = (
            '{"vendor_id":"v-water","bill_number":"BW-PRECISE","period":"2026-11",'
            '"due_date":"2026-12-14","bank_account":"TEST-WATER-1101","currency":"USD",'
            '"line_items":[{"amount":900719925474099.21}],"total":%s}'
        )
        path.write_text(template % '900719925474099.22', encoding='utf-8')
        code, _ = run(self.root, path, ScriptedModel(READS, WRITES, 'Done.'))
        self.assertEqual((code, self.state()['approvals']), (2, []))
        self.assertIn('do not add up', self.state()['holds'][0]['reason'])

        path.write_text(template % '90071992547409.921e1', encoding='utf-8')
        code, _ = run(self.root, path, ScriptedModel(READS, WRITES, 'Done.'))
        self.assertEqual(code, 0)
        self.assertEqual(self.state()['approvals'][0]['total'], '900719925474099.21')

    def test_normalized_json_preserves_number_types_for_readers(self):
        path = self.root / 'samples' / 'precise-bill.json'
        path.write_text(
            '{"vendor_id":"v-water","bill_number":"BW-METER","period":"2026-11",'
            '"due_date":"2026-12-14","bank_account":"TEST-WATER-1101","currency":"USD",'
            '"line_items":[{"amount":900719925474099.21}],"total":90071992547409.921e1,'
            '"meter_reading":12.34567890123456789,"note":"計測値 12.34567890123456789"}',
            encoding='utf-8',
        )
        document = ingest.ingest(path, self.root)
        normalized = json.loads(document.normalized()['text'], parse_float=Decimal)
        self.assertIsInstance(normalized['total'], Decimal)
        self.assertIsInstance(normalized['line_items'][0]['amount'], Decimal)
        self.assertIsInstance(normalized['meter_reading'], Decimal)
        self.assertEqual(normalized['total'], Decimal(document.fields['total']))
        self.assertEqual(normalized['line_items'][0]['amount'], Decimal(document.fields['items'][0]))
        self.assertEqual(normalized['note'], '計測値 12.34567890123456789')

    def test_precise_json_money_preserves_line_item_shape_and_ledger_identity(self):
        path = self.root / 'samples' / 'precise-bill.json'
        template = (
            '{"vendor_id":"v-water","bill_number":%s,"period":"2026-11",'
            '"due_date":"2026-12-14","bank_account":"TEST-WATER-1101","currency":"USD",'
            '"line_items":%s,"total":%s}'
        )
        path.write_text(template % ('"shape"', '234567890123456.04', '234567890123456.04'), encoding='utf-8')
        document = ingest.ingest(path, self.root)
        self.assertIn('Invalid line items.', document.issues)

        # A ledger made by the previous JSON parser can contain this rounded bill number.
        path.write_text(template % ('"234567890123456.03"', '[1]', '1'), encoding='utf-8')
        self.assertEqual(run(self.root, path, ScriptedModel(READS, WRITES, 'Done.'))[0], 0)
        path.write_text(template % ('234567890123456.04', '[1]', '1'), encoding='utf-8')
        self.assertEqual(run(self.root, path, ScriptedModel(READS, WRITES, 'Done.'))[0], 2)
        self.assertIn('Duplicate', self.state()['holds'][0]['reason'])
        self.assertEqual(len(self.state()['approvals']), 1)

    def test_urllib_live_transport_contract_without_network(self):
        credential = token_hex(16)
        scripted = ScriptedModel(READS, WRITES, 'Done.')
        requests = []

        def respond(request, timeout):
            body = json.loads(request.data)
            requests.append(request)
            self.assertEqual(request.get_method(), 'POST')
            self.assertEqual(request.full_url, 'https://llm.example.com/v1/chat/completions')
            self.assertEqual(request.get_header('Authorization'), 'Bearer ' + credential)
            self.assertEqual(timeout, 120.0)
            self.assertEqual(body['model'], 'unit-test-model')
            self.assertEqual(body['messages'][0]['role'], 'system')
            document = json.loads(body['messages'][1]['content'])['document']
            self.assertEqual(document['fields']['bank_account'], 'TEST-WATER-1101')
            reply = scripted.complete(body['messages'], body['tools'])
            return io.BytesIO(json.dumps({'model': body['model'], 'choices': [{'message': reply.message}],
                                          'usage': reply.usage}).encode())

        settings = {'LLM_BASE_URL': 'https://llm.example.com/v1', 'LLM_MODEL': 'unit-test-model',
                    'LLM_AUTH': credential, 'LLM_INPUT_USD_PER_MILLION': '1', 'LLM_OUTPUT_USD_PER_MILLION': '2'}
        with patch.dict(os.environ, settings, clear=True), patch('billguard.llm.build_opener') as opener:
            opener.return_value.open.side_effect = respond
            code, run_id = run(self.root, self.water)
        self.assertEqual(code, 0)
        self.assertEqual(len(requests), 3)
        attempts = [event['data'] for event in self.events(run_id) if event['kind'] == 'outbound_request']
        self.assertEqual(attempts, [{'method': 'POST', 'target': 'LLM_BASE_URL'}] * len(requests))
        self.assertEqual(float(self.events(run_id)[-1]['data']['estimated_cost_usd']), 0.000042)
        self.assertNotIn(credential, self.trace(run_id).read_text())

    def test_outbound_policy_rejects_redirects_and_invalid_destinations(self):
        self.assertEqual(endpoint('https://llm.example.com/v1/'), 'https://llm.example.com/v1/chat/completions')
        with self.assertRaises(NetworkBlocked):
            NoRedirects().redirect_request(None, None, 302, '', {}, 'https://redirect.example.com')
        with patch.dict(os.environ, {'LLM_BASE_URL': 'file:///tmp/model'}):
            code, run_id = run(self.root, self.water)
        self.assertEqual(code, 1)
        self.assertTrue(any(row['kind'] == 'guard_block' and row['data']['source'] == 'network'
                            for row in self.events(run_id)))
        self.assertFalse((self.runtime / 'state.json').exists())

    def test_outbound_retry_traces_previous_status_and_wait(self):
        def live_model_for_test(**kwargs):
            model = LiveModel(**kwargs)
            model.auth = ' '  # Satisfy the guard while Request and the opener are mocked.
            return model

        def response(message):
            return io.BytesIO(json.dumps({'choices': [{'message': message}]}).encode())

        scripted = ScriptedModel(READS, WRITES, 'Done.')
        output = io.StringIO()
        with patch.dict(os.environ, {'LLM_RETRIES': '3'}, clear=True), \
                patch('billguard.controller.LiveModel', side_effect=live_model_for_test), \
                patch('billguard.llm.Request'), patch('billguard.llm.build_opener') as opener, \
                patch('billguard.llm.time') as clock, redirect_stdout(output):
            clock.monotonic.side_effect = [10, 12.625, 20, 30, 33, 53]
            opener.return_value.open.side_effect = [
                HTTPError(None, 429, '', {'Retry-After': '2.5'}, None),
                HTTPError(None, 503, '', {}, None),
                URLError('temporary failure'),
                *(response(scripted.complete([], []).message) for _ in range(3)),
            ]
            code, run_id = run(self.root, self.water, watch=True)

        self.assertEqual(code, 0)
        self.assertEqual(clock.sleep.call_args_list, [call(2.5), call(10.0), call(20.0)])
        self.assertEqual(opener.return_value.open.call_count, 6)
        attempts = [row['data'] for row in self.events(run_id) if row['kind'] == 'outbound_request']
        initial = {'method': 'POST', 'target': 'LLM_BASE_URL'}
        self.assertEqual(attempts, [
            initial,
            {**initial, 'previous_http_status': 429, 'retry_wait_seconds': 2.625},
            {**initial, 'previous_http_status': 503, 'retry_wait_seconds': 10.0},
            {**initial, 'previous_http_status': None, 'retry_wait_seconds': 20.0},
            initial,
            initial,
        ])
        self.assertIn('retry after HTTP 429, waited 2.62s', output.getvalue())
        self.assertIn('retry after HTTP 503, waited 10.00s', output.getvalue())
        self.assertIn('retry after transport error, waited 20.00s', output.getvalue())
        self.assertEqual(run(self.root, self.water, ReplayModel(self.trace(run_id)))[0], 0)

    def test_watch_formats_older_events_without_optional_fields(self):
        run_id = '20261128T000000Z-00000000'
        outbound = monitor_line(run_id, 1, 'outbound_request', {'method': 'POST', 'target': 'LLM_BASE_URL'})
        stop = monitor_line(run_id, 2, 'stop', {'exit_code': 3, 'cancelled': ['model_response']})
        self.assertTrue(outbound.endswith('request to LLM_BASE_URL'))
        self.assertIn('source: unknown, cancelled: model_response', stop)
