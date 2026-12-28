"""Exercise the live urllib client with scripted HTTP responses on loopback."""

from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event, Lock, Thread
import unittest

from billguard.state import STATE_KEYS


REPO = Path(__file__).resolve().parent.parent
WRITES = ('record_entry', 'file_document', 'schedule_due', 'draft_payment')
STAGED = (*WRITES, 'notify_owner')
READS = ('lookup_vendor', 'lookup_history', 'reconcile')
COLLECTIONS = ('ledger', 'documents', 'calendar', 'approvals')
NEXT_BILL = 'inbox/02-bill.txt'
INVALID_RESPONSE = 'Invalid chat completions response.'
INVALID_ARGUMENTS = 'Tool arguments are invalid JSON.'

# The child exercises the CLI and socket transport. Only the timeout case
# shortens the retry backoff so it can test a real timeout twice within 5 s.
CLI = """
import sys
from pathlib import Path

root, port, short_backoff = sys.argv[1:4]
target = ('127.0.0.1', int(port))

def loopback_only(event, args):
    if ((event == 'socket.connect' and args[1] != target)
            or (event == 'socket.getaddrinfo' and args[:2] != target)
            or event in ('socket.gethostbyname', 'socket.gethostbyaddr', 'socket.getnameinfo')):
        raise AssertionError('Unexpected network destination in loopback test')

sys.addaudithook(loopback_only)
from billguard import __main__ as cli, llm

cli.ROOT = Path(root)
if short_backoff == 'True':
    llm.backoff_seconds = lambda retry_after, attempt: 0.02
sys.exit(cli.main(sys.argv[4:]))
"""


@dataclass(frozen=True)
class Response:
    body: bytes
    status: int = 200
    headers: dict | None = None


def completion(*tools, content=None, finish_reason=None):
    message = {'role': 'assistant', 'content': content}
    if tools:
        calls = []
        for tool in tools:
            name, arguments = (tool, '{}') if isinstance(tool, str) else tool
            calls.append({'id': f'{name}-call', 'type': 'function',
                          'function': {'name': name, 'arguments': arguments}})
        message['tool_calls'] = calls
    choice = {'message': message}
    if finish_reason is not None:
        choice['finish_reason'] = finish_reason
    return Response(json.dumps({'choices': [choice]}).encode())


FINAL = completion(content='Done.')
ACKNOWLEDGE = completion(('acknowledge_notice', '{"summary":"Routine notice."}'))
STAGE_WRITES = completion(*WRITES, ('notify_owner', '{"message":"Staged notice."}'))
SERVER_ERROR = Response(b'{}', 500, {'Retry-After': '1'})
BILL = """Vendor ID: fixture
Bill number: {number}
Period: 2026-11
Due date: 2026-12-15
Bank account: FIXTURE-ONLY
Subtotal: 1.00 USD
Total: 1.00 USD
"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def do_POST(self):
        if self.path != '/v1/chat/completions':
            self.send_error(404)
            return
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        messages = body['messages']
        document = json.loads(messages[1]['content'])['document']['path']
        with self.server.request_lock:
            request_number = len(self.server.requests)
            self.server.requests.append((document, messages, self.server.current.is_symlink()))
        if request_number >= len(self.server.responses):
            self.send_error(400, 'Unexpected request')
            return
        response = self.server.responses[request_number]
        if response is None:
            self.server.release.wait()
            return
        self.send_response(response.status)
        headers = response.headers or {}
        if not {'Content-Length', 'Transfer-Encoding'} & headers.keys():
            self.send_header('Content-Length', str(len(response.body)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(response.body)
        self.close_connection = True

    def log_message(self, format, *args):
        pass


@contextmanager
def model_server(responses, current):
    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        server.responses = responses
        server.current = current
        server.requests = []
        server.request_lock = Lock()
        server.release = Event()
        worker = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.release.set()
            server.shutdown()
            worker.join()


class LoopbackModelTest(unittest.TestCase):
    watch_inbox = False

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.runtime = self.root / 'sandbox' / 'runtime'
        self.seed = {key: [] for key in STATE_KEYS}
        self.seed['vendors'] = [{'id': 'fixture', 'name': 'Test Vendor', 'bank_account': 'FIXTURE-ONLY'}]
        seed_path = self.root / 'sandbox' / 'seed' / 'state.json'
        seed_path.parent.mkdir(parents=True)
        seed_path.write_text(json.dumps(self.seed), encoding='utf-8')
        (self.root / 'inbox').mkdir()

    def run_cli(self, server, first, retries, short_backoff):
        port = server.server_port
        env = {name: value for name, value in os.environ.items() if not name.startswith('LLM_')}
        env.update(LLM_BASE_URL=f'http://127.0.0.1:{port}/v1', LLM_MODEL='loopback-model',
                   LLM_AUTH='loopback-test-placeholder', LLM_RETRIES=str(retries),
                   LLM_TIMEOUT_SECONDS='0.2' if short_backoff else '1')
        args = ['watch', '--once'] if self.watch_inbox else ['run', '--watch', str(self.root / first)]
        cmd = [sys.executable, '-E', '-S', '-c', CLI, str(self.root), str(port), str(short_backoff), *args]
        return subprocess.run(cmd, cwd=REPO, env=env, capture_output=True, text=True, timeout=4.6)

    def events(self):
        traces = {}
        for path in (self.root / 'traces').glob('run-*.jsonl'):
            rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
            self.assertEqual(rows[0]['kind'], 'input')
            document = rows[0]['data']['path']
            self.assertNotIn(document, traces)
            traces[document] = rows
        return traces

    def assert_business_state(self, next_bill):
        state_path = self.runtime / 'state.json'
        state = json.loads(state_path.read_text(encoding='utf-8')) if state_path.exists() else self.seed
        outbox = self.runtime / 'outbox.jsonl'
        self.assertFalse(outbox.exists() and outbox.read_bytes())
        self.assertEqual(state['holds'], self.seed['holds'])
        for collection in COLLECTIONS:
            self.assertEqual(len(state[collection]), int(next_bill), collection)
        archived = list((self.runtime / 'documents').iterdir()) if (self.runtime / 'documents').exists() else []
        self.assertEqual(len(archived), int(next_bill))
        if next_bill:
            self.assertEqual(state['ledger'][0]['bill_number'], 'next')
            entry_id = state['ledger'][0]['id']
            for collection in COLLECTIONS[1:]:
                self.assertEqual(state[collection][0]['entry_id'], entry_id)
            self.assertEqual(state['documents'][0]['source'], NEXT_BILL)
            self.assertEqual(archived[0].read_bytes(), (self.root / NEXT_BILL).read_bytes())

    def check_case(self, replies, *, error=None, retries=2, retry_statuses=(), short_backoff=False):
        code = 1 if error else 0
        if error:
            first = 'inbox/01-bill.txt'
            (self.root / first).write_text(BILL.format(number='first'), encoding='utf-8')
            responses = [completion(*READS), STAGE_WRITES, *replies]
        else:
            first = 'inbox/01-notice.txt'
            (self.root / first).write_text('Routine service bulletin. No action needed.\n', encoding='utf-8')
            responses = list(replies)
        first_attempts = len(responses)
        expected_paths = [first] * first_attempts
        if self.watch_inbox:
            (self.root / NEXT_BILL).write_text(BILL.format(number='next'), encoding='utf-8')
            responses.extend((completion(*READS), completion(*WRITES), FINAL))
            expected_paths.extend([NEXT_BILL] * 3)

        current = self.runtime / 'current'
        with model_server(responses, current) as server:
            result = self.run_cli(server, first, retries, short_backoff)
        self.assertEqual(result.stderr, '')
        self.assertEqual(result.returncode, 0 if self.watch_inbox else code, result.stdout)
        self.assertEqual([document for document, _, _ in server.requests], expected_paths)
        self.assertFalse(any(published for _, _, published in server.requests[:first_attempts]))
        traces = self.events()
        self.assertEqual(traces.keys(), {first, NEXT_BILL} if self.watch_inbox else {first})
        events = traces[first]
        terminal = events[-1]
        self.assertEqual(terminal['kind'], 'error' if error else 'end')
        self.assertEqual(terminal['data']['exit_code'], code)
        self.assertIn('ERROR    exit 1' if error else 'DONE     exit 0', result.stdout)
        if error:
            self.assertEqual(terminal['data']['reason'], error)
            self.assertEqual([row['data']['name'] for row in events if row['kind'] == 'tool_result'
                              and row['data']['result'].get('staged')], list(STAGED))
        else:
            self.assertEqual(terminal['data']['status'], 'done')
        outbound = [row['data'] for row in events if row['kind'] == 'outbound_request']
        self.assertEqual(len(outbound), first_attempts)
        retried = [data for data in outbound if 'retry_wait_seconds' in data]
        self.assertEqual([data['previous_http_status'] for data in retried], list(retry_statuses))
        for data in retried:
            self.assertGreaterEqual(data['retry_wait_seconds'], 0.02 if short_backoff else 1.0)
        if self.watch_inbox:
            self.assertEqual(server.requests[-3][2], code == 0)
            following = traces[NEXT_BILL]
            self.assertEqual((following[-1]['kind'], following[-1]['data']['exit_code']), ('end', 0))
            self.assertIn(f'Inbox drained. {"1 done, 1 error" if error else "2 done"}\n', result.stdout)
        else:
            self.assertEqual(current.is_symlink(), code == 0)
        self.assert_business_state(self.watch_inbox)
        return events, server.requests

    def test_a_timeout(self):
        self.check_case([None, None], error='Chat completions request failed (TimeoutError).',
                        retries=1, retry_statuses=(None,), short_backoff=True)

    def test_b_disconnect_chunked(self):
        broken = Response(b'20\r\n{"choices":', headers={'Transfer-Encoding': 'chunked'})
        self.check_case([broken], error='Chat completions request failed (IncompleteRead).')

    def test_b_disconnect_content_length(self):
        # The body is valid JSON, but the connection ends before the declared length.
        broken = Response(FINAL.body, headers={'Content-Length': str(len(FINAL.body) + 10)})
        self.check_case([broken], error='Chat completions request failed (IncompleteRead).')

    def test_c_persistent_500(self):
        self.check_case([SERVER_ERROR] * 3, error='Chat completions returned HTTP 500.', retry_statuses=(500, 500))

    def test_d_recovers_after_500(self):
        self.check_case([SERVER_ERROR, ACKNOWLEDGE], retry_statuses=(500,))

    def test_e_daily_quota(self):
        daily = Response(b'{"error":{"message":"Quota exceeded: GenerateRequestsPerDayPerProjectPerModel"}}',
                         429, {'Retry-After': '1'})
        self.check_case([daily], error='Model daily quota exhausted (HTTP 429). Use another LLM_MODEL or replay mode.')

    def test_f_non_json(self):
        self.check_case([Response(b'not JSON')], error=INVALID_RESPONSE)

    def test_f_missing_choices(self):
        self.check_case([Response(b'{"model":"loopback-model"}')], error=INVALID_RESPONSE)

    def test_f_truncated_completion_discards_staged_bill(self):
        partial = completion(content='The bill was', finish_reason='length')
        self.check_case([partial], error='Model did not finish the reply (length).')

    def test_f_filtered_completion_discards_staged_bill(self):
        filtered = completion(finish_reason='content_filter')
        self.check_case([filtered], error='Model did not finish the reply (content_filter).')

    def test_f_truncated_completion_reports_length_before_parsing_partial_tool_call(self):
        partial = Response(
            b'{"choices":[{"finish_reason":"length","message":{"tool_calls":[{"id":"partial"}]}}]}'
        )
        self.check_case([partial], error='Model did not finish the reply (length).')

    def test_f_filtered_completion_reports_reason_without_a_message(self):
        filtered = Response(b'{"choices":[{"finish_reason":"content_filter"}]}')
        self.check_case([filtered], error='Model did not finish the reply (content_filter).')

    def test_g_recovers_from_bad_tool_arguments(self):
        bad_call = completion(('acknowledge_notice', '{'))
        events, requests = self.check_case([bad_call, ACKNOWLEDGE])
        blocks = [row['data'] for row in events if row['kind'] == 'guard_block']
        self.assertEqual(blocks, [{'name': 'acknowledge_notice', 'id': 'acknowledge_notice-call',
                                   'reason': INVALID_ARGUMENTS}])
        tool_feedback = requests[1][1][-1]
        self.assertEqual(tool_feedback['role'], 'tool')
        self.assertEqual(tool_feedback['tool_call_id'], blocks[0]['id'])
        self.assertEqual(json.loads(tool_feedback['content']), {'blocked': True, 'reason': INVALID_ARGUMENTS})
        results = [row['data']['result'] for row in events if row['kind'] == 'tool_result']
        self.assertEqual(results, [{'acknowledged': True, 'summary': 'Routine notice.'}])


class WatchOnceTest(LoopbackModelTest):
    watch_inbox = True
