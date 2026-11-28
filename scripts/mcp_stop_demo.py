#!/usr/bin/env python3
"""Start a live run through the MCP stdio server, stop it after the first tool call, and print the trace kinds.

Usage: python scripts/mcp_stop_demo.py [repo-root]   (needs LLM_AUTH for the live model)"""
import json, subprocess, sys, time
repo = sys.argv[1] if len(sys.argv) > 1 else "."
p = subprocess.Popen([sys.executable, '-m', 'billguard', 'mcp'], cwd=repo, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
n = 0
def call(method, params=None):
    global n
    n += 1
    p.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': n, 'method': method, 'params': params or {}}) + '\n'); p.stdin.flush()
    return json.loads(p.stdout.readline())
def tool(name, **args):
    r = call('tools/call', {'name': name, 'arguments': args})
    return json.loads(r['result']['content'][0]['text']) if not r['result'].get('isError') else r['result']
print('init', call('initialize')['result']['serverInfo'])
print('tools', [t['name'] for t in call('tools/list')['result']['tools']])
print('escape attempt', tool('start_run', input_path='../../etc/hosts'))
s = tool('start_run', input_path='samples/water-bill.txt'); rid = s['run_id']; print('start', s)
t0 = time.time()
while time.time() - t0 < 60:
    ev = tool('get_trace', run_id=rid)['events']
    if any(e['kind'] == 'tool_call' for e in ev):
        break
    time.sleep(0.2)
print('before stop', [e['kind'] for e in ev][-4:])
print('stop', tool('stop_run', run_id=rid))
while tool('get_status', run_id=rid)['exit_code'] is None and time.time() - t0 < 90:
    time.sleep(0.2)
print('status', tool('get_status', run_id=rid))
ev = tool('get_trace', run_id=rid)['events']
print('kinds', [e['kind'] for e in ev])
print('stop event', [e['data'] for e in ev if e['kind'] == 'stop'])
p.stdin.close(); p.wait(timeout=30)
