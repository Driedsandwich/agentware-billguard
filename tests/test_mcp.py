import json
import os
from pathlib import Path
from select import select
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest


REPO = Path(__file__).resolve().parents[1]


class MCPTest(unittest.TestCase):
    def test_stdio_run_status_trace_and_stop(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            for directory in ('billguard', 'sandbox/seed', 'samples'):
                shutil.copytree(REPO / directory, root / directory,
                                ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
            (root / 'samples' / 'bad.txt').write_bytes(b'\xff')
            (root / 'outside.txt').touch()
            (root / 'alias.txt').symlink_to('samples/bad.txt')
            (root / 'samples' / 'escape.txt').symlink_to('../outside.txt')

            # Keep one request pending long enough to exercise the real stop lock.
            bootstrap = '''
import runpy
from threading import Event
from unittest.mock import patch

with patch('billguard.llm.LiveModel.complete', side_effect=lambda *args: Event().wait(30)):
    runpy.run_module('billguard', run_name='__main__')
'''
            env = {key: value for key, value in os.environ.items()
                   if not key.startswith('LLM_') and key != 'PYTHONPATH'}
            with subprocess.Popen([sys.executable, '-c', bootstrap, 'mcp'], cwd=root,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True, encoding='utf-8', env=env) as process:
                try:
                    request_id = 0

                    def request(method, params=None, notification=False):
                        nonlocal request_id
                        message = {'jsonrpc': '2.0', 'method': method, 'params': params or {}}
                        if not notification:
                            request_id += 1
                            message['id'] = request_id
                        process.stdin.write(json.dumps(message) + '\n')
                        process.stdin.flush()
                        if notification:
                            return None
                        self.assertTrue(select([process.stdout], [], [], 5)[0], 'No reply from MCP process.')
                        response = json.loads(process.stdout.readline())
                        self.assertEqual(response['id'], request_id)
                        self.assertEqual(response['jsonrpc'], '2.0')
                        return response['result']

                    def tool(name, **arguments):
                        return request('tools/call', {'name': name, 'arguments': arguments})

                    def value(name, **arguments):
                        result = tool(name, **arguments)
                        self.assertFalse(result.get('isError'))
                        return json.loads(result['content'][0]['text'])

                    def wait(run_id, predicate):
                        until = monotonic() + 5
                        while monotonic() < until:
                            status = value('get_status', run_id=run_id)
                            if predicate(status):
                                return status
                            sleep(0.01)
                        self.fail('Timed out waiting for run status.')

                    initialized = request('initialize', {'protocolVersion': '2024-11-05'})
                    self.assertEqual(initialized['serverInfo']['name'], 'billguard')
                    self.assertEqual(initialized['protocolVersion'], '2024-11-05')
                    request('notifications/initialized', notification=True)
                    names = {tool_spec['name'] for tool_spec in request('tools/list')['tools']}
                    self.assertEqual(names, {'start_run', 'get_status', 'get_trace', 'stop_run'})
                    for path in ('outside.txt', 'alias.txt', 'samples/../outside.txt', 'samples/escape.txt', 'samples'):
                        self.assertTrue(tool('start_run', input_path=path)['isError'])
                    self.assertTrue(tool('get_trace', run_id='unknown')['isError'])

                    held = value('start_run', input_path='samples/bad.txt')['run_id']
                    self.assertEqual(wait(held, lambda status: status['exit_code'] is not None)['exit_code'], 2)
                    trace = value('get_trace', run_id=held)
                    self.assertEqual(trace['trace'], f'traces/run-{held}.jsonl')
                    self.assertEqual(trace['events'][0]['data']['path'], 'samples/bad.txt')
                    self.assertEqual(trace['events'][-1]['kind'], 'end')
                    self.assertFalse(value('stop_run', run_id=held)['stop_requested'])

                    running = value('start_run', input_path='samples/water-bill.txt')['run_id']
                    self.assertEqual(value('get_status', run_id=running)['status'], 'running')
                    self.assertTrue(value('stop_run', run_id=running)['stop_requested'])
                    self.assertEqual(wait(running, lambda status: status['exit_code'] is not None)['exit_code'], 3)
                    stop = value('get_trace', run_id=running)['events'][-1]
                    self.assertEqual(stop['kind'], 'stop')
                    self.assertEqual(stop['data']['source'], 'mcp_stop_run')
                    self.assertGreaterEqual(stop['data']['stop_latency_seconds'], 0)
                    process.stdin.close()
                    self.assertEqual(process.wait(timeout=5), 0)
                    self.assertEqual(process.stderr.read(), '')
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.wait(timeout=5)
