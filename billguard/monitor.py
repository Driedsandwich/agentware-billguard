"""Readable one-line descriptions of trace events for --watch and the inbox watcher.

The full JSON event stays in the trace file; `python -m billguard trace <run>` prints it.
"""

import json


def _short(text, limit=110):
    text = ' '.join(str(text).split())
    return text if len(text) <= limit else text[:limit - 3] + '...'


def describe(kind, data):
    """Return (tag, text) for one trace event, or None to skip it."""
    if kind == 'input':
        return 'input', f"{data.get('path')} ({data.get('type')}, {data.get('mode')}, model {data.get('model')})"
    if kind == 'observe':
        issues = data.get('issues') or []
        if issues:
            return 'FINDING', _short('; '.join(issues))
        return 'read', _short('fields: ' + ', '.join(data.get('field_names') or []))
    if kind == 'guard_block':
        where = data.get('name') or data.get('source') or 'guard'
        action = f" -> {data['action']}" if data.get('action') else ''
        return 'GUARD', _short(f"{where}: {data.get('reason')}{action}")
    if kind == 'outbound_request':
        request = f"request to {data.get('target')}"
        wait = data.get('retry_wait_seconds')
        if wait is not None:
            status = data.get('previous_http_status')
            reason = f'HTTP {status}' if status is not None else 'transport error'
            request += f' (retry after {reason}, waited {wait:.2f}s)'
        return 'model', request
    if kind == 'decide':
        message = data.get('message') or {}
        calls = [call['function']['name'] for call in message.get('tool_calls') or []]
        tokens = (data.get('tokens_so_far') or {}).get('total_tokens')
        cost = f" (tokens so far {tokens})" if tokens is not None else ''
        if calls:
            return 'decide', 'model chose ' + ', '.join(calls) + cost
        return 'decide', _short('model said: ' + (message.get('content') or '')) + cost
    if kind == 'tool_call':
        return None
    if kind == 'tool_result':
        name, result = data.get('name'), data.get('result') or {}
        if result.get('blocked'):
            return 'BLOCKED', _short(f"{name}: {result.get('reason')}")
        if name == 'reconcile':
            return ('check', 'reconcile: all checks pass') if result.get('ok') else \
                ('check', _short(f"reconcile failed: {result.get('reason')}"))
        if name == 'lookup_vendor':
            vendor = result.get('vendor') or {}
            return 'tool', _short(f"lookup_vendor: {vendor.get('name') or result.get('reason')}")
        if name == 'lookup_history':
            count = len(result.get('history') or [])
            return 'tool', f"lookup_history: {count} {'bill' if count == 1 else 'bills'} on record"
        if name == 'draft_payment':
            return 'tool', f"draft_payment: {result.get('total')} {result.get('currency')}, {result.get('status')}"
        if name == 'place_hold':
            return 'tool', 'place_hold: saved for the owner'
        if name == 'acknowledge_notice':
            return 'tool', 'acknowledge_notice: informational, nothing to do'
        return 'tool', f"{name}: staged"
    if kind == 'hold':
        return 'HOLD', _short(data.get('reason'))
    if kind == 'end':
        label = {0: 'DONE', 2: 'HELD'}.get(data.get('exit_code'), 'END')
        tokens = (data.get('tokens_so_far') or {}).get('total_tokens')
        cost = data.get('estimated_cost_usd')
        money = 'no USD estimate' if cost is None else f'USD {cost}'
        return label, f"exit {data.get('exit_code')}, {tokens} tokens, {money}"
    if kind == 'stop':
        source = data.get('source') or 'unknown'
        cancelled = ', '.join(data.get('cancelled') or []) or 'nothing pending'
        return 'STOPPED', f"exit {data.get('exit_code')}, source: {source}, cancelled: {cancelled}, nothing committed"
    if kind == 'error':
        return 'ERROR', _short(f"exit {data.get('exit_code')}: {data.get('reason')}")
    return kind, _short(json.dumps(data, ensure_ascii=True))


def line(run_id, elapsed, kind, data):
    described = describe(kind, data)
    if described is None:
        return None
    tag, text = described
    return f"{run_id[-8:]} {elapsed:7.2f}s  {tag:<8} {text}"
