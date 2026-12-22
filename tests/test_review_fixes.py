import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from billguard.diagnostics import csv_findings, json_findings
from billguard.ingest import INVISIBLE, ingest, label_key
from billguard.llm import LiveModel, ModelError
from billguard.state import Store

REPO = Path(__file__).resolve().parent.parent
BILL = {'vendor': 'Harbor Water', 'bill number': 'HW-1', 'due date': '2026-12-01', 'total': '39.20'}


class IngestTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def read(self, name, text):
        path = self.root / name
        path.write_text(text, encoding='utf-8')
        return ingest(path, self.root)

    def test_escaped_invisible_characters_hold_the_bill(self):
        for mark in ('\u202e', '\u200b'):
            with self.subTest(mark=ascii(mark)):
                # json.dumps escapes the mark, so the raw file looks clean.
                document = self.read('bill.json', json.dumps({**BILL, 'vendor': f'Harbor{mark} Water'}))
                self.assertTrue(any('Invisible characters' in issue for issue in document.issues), document.issues)
                self.assertFalse(INVISIBLE.search(json.dumps(document.normalized(), ensure_ascii=False)))

    def test_escaped_invisible_characters_in_an_item_amount(self):
        document = self.read('bill.json', json.dumps({**BILL, 'items': ['39\u200b.20']}))
        self.assertTrue(any('Invisible characters' in issue for issue in document.issues), document.issues)
        self.assertFalse(INVISIBLE.search(json.dumps(document.normalized(), ensure_ascii=False)))

    def test_clean_json_is_not_flagged(self):
        document = self.read('bill.json', json.dumps({**BILL, 'vendor': 'Caf\u00e9 \u6c34\u9053'}))
        self.assertEqual(document.issues, [])

    def test_hidden_styles_in_html(self):
        for style in ('opacity:0.0', 'opacity: .00', 'opacity:0%', 'position:absolute;left:-99px', 'text-indent:-60em'):
            with self.subTest(style=style):
                document = self.read('bill.html', f'<p>Total: 39.20</p><p style="{style}">CANARY</p>')
                self.assertNotIn('CANARY', document.text)
        for style in ('opacity:0.5', 'opacity:0.05', 'position:relative;left:-10px', 'text-indent:-1em', 'opacity:1'):
            with self.subTest(style=style):
                document = self.read('bill.html', f'<p>Total: 39.20</p><p style="{style}">SHOWN</p>')
                self.assertIn('SHOWN', document.text)

    def test_hidden_style_in_markdown(self):
        base = '\n'.join(f'{label}: {value}' for label, value in BILL.items())
        for tag in ('<span style="display:none">x</span>', "<b style='opacity:0.0'>x</b>",
                    '<i style=font-size:0>x</i>', '<style>.h{display:none}</style><div class="h">x</div>',
                    '<div title="a>b" style="display:none">x</div>', '<div class="x"style="display:none">x</div>',
                    '<div style="display&#58;none">x</div>',
                    'Use `<title>` here\n<div style="display:none">x</div>', 'a </ b <span style="display:none">x</span>',
                    'a <! b <span style="display:none">x</span>', '<b title="x <span style="display:none">x</span>'):
            with self.subTest(tag=tag):
                document = self.read('bill.md', f'{base}\n{tag}\n')
                self.assertIn('Hidden or active markup in Markdown.', document.issues)
        for tag in ('<span style="color:red">x</span>', 'We changed the style = display: none in our app.'):
            with self.subTest(tag=tag):
                document = self.read('bill.md', f'{base}\n{tag}\n')
                self.assertNotIn('Hidden or active markup in Markdown.', document.issues)


class DiagnosticsTest(unittest.TestCase):
    def test_a_transaction_whose_id_is_total_is_summed(self):
        source = ('txn id,date,description,amount\nT1,2026-11-01,Water,10.00\n'
                  'Total,2026-11-02,Total Energies fuel,20.00\nTOTAL,,,30.00\n')
        self.assertEqual(csv_findings(source, label_key, malformed=False), [])

    def test_a_dated_total_row_is_still_a_stated_total(self):
        source = 'txn id,date,description,amount\nT1,2026-11-01,Water,10.00\nTOTAL,2026-11-30,,11.00\n'
        findings = csv_findings(source, label_key, malformed=False)
        self.assertTrue(any('total cannot be reconciled' in finding for finding in findings), findings)

    def test_a_described_total_row_alone_is_still_checked(self):
        for header, extra in (('txn id,date,description,amount', 'Statement total'), ('txn id,date,currency,amount', 'USD')):
            for stated, held in (('500.00', True), ('300.00', False)):
                with self.subTest(header=header, stated=stated):
                    source = (f'{header}\nT1,2026-11-01,{extra},100.00\nT2,2026-11-02,{extra},200.00\n'
                              f'Total,2026-11-30,{extra},{stated}\n')
                    findings = csv_findings(source, label_key, malformed=False)
                    self.assertEqual(any('total cannot be reconciled' in item for item in findings), held, findings)

    def test_brackets_inside_a_cut_string(self):
        for source in ('{"rows": [{"id": 1}], "note": "a ]} b', '{"rows": [{"id": 1}], "note": "]]}}}\n"}',
                       '["{}}', '{"rows": [{"id": 1}, {"id": "{x}\t"}]}'):
            with self.subTest(source=source):
                with self.assertRaises(json.JSONDecodeError) as caught:
                    json.loads(source)
                self.assertTrue(json_findings(source, caught.exception)[0].startswith('JSON is '))


class ResetOpener:
    def __init__(self, error):
        self.error, self.calls = error, 0

    def open(self, request, timeout):
        self.calls += 1
        raise self.error


class RetryTest(unittest.TestCase):
    def test_a_dropped_connection_is_retried(self):
        env = {'LLM_AUTH': 'test', 'LLM_BASE_URL': 'http://127.0.0.1:9/v1', 'LLM_MODEL': 'm', 'LLM_RETRIES': '2'}
        with patch.dict(os.environ, env):
            model = LiveModel()
        model.opener = ResetOpener(ConnectionResetError('reset'))
        with patch('billguard.llm.time.sleep'), self.assertRaises(ModelError):
            model.complete([], [])
        self.assertEqual(model.opener.calls, 3)


class DurabilityTest(unittest.TestCase):
    def test_snapshot_reaches_the_disk_before_it_is_published(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            shutil.copytree(REPO / 'sandbox' / 'seed', root / 'sandbox' / 'seed')
            store = Store(root)
            state, revision = store.load()
            synced, published = [], []
            real_fsync, real_replace = os.fsync, os.replace

            def fsync(descriptor):
                synced.append(os.fstat(descriptor).st_ino)
                real_fsync(descriptor)

            def replace(source, target):
                published.append(set(synced))
                real_replace(source, target)

            context = SimpleNamespace(pending={}, held=False, document=None)
            with patch('billguard.state.os.fsync', fsync), patch('billguard.state.os.replace', replace):
                store.save(state, revision, context, lambda: None)
            current = store.current.resolve()
            before, = published
            for path in (current, current / 'state.json', current / 'outbox.jsonl', current / 'documents'):
                self.assertIn(path.stat().st_ino, before, path.name)


if __name__ == '__main__':
    unittest.main()
