"""OpenAI-compatible chat completions over urllib, or trace-backed replay."""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from http.client import HTTPException, IncompleteRead
import json
import os
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


DEFAULT_URL = 'https://generativelanguage.googleapis.com/v1beta/openai'
DEFAULT_MODEL = 'gemini-3.1-flash-lite'
RESPONSE_LIMIT = 2 * 1024 * 1024


class ModelError(RuntimeError):
    pass


class NetworkBlocked(ModelError):
    pass


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise NetworkBlocked('Redirect blocked by the outbound network policy.')


def endpoint(base_url):
    try:
        base = urlsplit(base_url)
        host = base.hostname
        base.port
    except ValueError as error:
        raise NetworkBlocked('Invalid LLM_BASE_URL.') from error
    if (base.scheme not in ('http', 'https') or not host or base.username is not None
            or base.password is not None or base.query or base.fragment
            or any(char.isspace() or ord(char) < 32 for char in base_url) or '\\' in base_url):
        raise NetworkBlocked('Invalid LLM_BASE_URL.')
    denied = ('youtube.com', 'youtu.be', 'youtube-nocookie.com', 'x.com', 'twitter.com')
    host = host.rstrip('.').casefold()
    if any(host == domain or host.endswith('.' + domain) for domain in denied):
        raise NetworkBlocked('LLM_BASE_URL is on a blocked domain.')
    return urlunsplit((base.scheme, base.netloc, base.path.rstrip('/') + '/chat/completions', '', ''))


def parse_rate(name):
    try:
        value = Decimal(os.environ[name])
        if value.is_finite() and 0 <= value <= 1_000_000:
            return value.quantize(Decimal('0.000000001'))
        return None
    except (KeyError, InvalidOperation):
        return None


@dataclass
class Reply:
    message: dict
    model: str
    usage: dict
    cost: str | None = None


def tokens(raw_usage):
    if not isinstance(raw_usage, dict):
        return {}
    return {key: raw_usage[key] for key in ('prompt_tokens', 'completion_tokens', 'total_tokens')
            if type(raw_usage.get(key)) is int and 0 <= raw_usage[key] <= 1_000_000_000}


def message_from(raw):
    if not isinstance(raw, dict):
        raise ModelError('Invalid assistant message.')
    content = raw.get('content')
    if isinstance(content, list):
        content = '\n'.join(part['text'] for part in content
                            if isinstance(part, dict) and isinstance(part.get('text'), str))
    if content is not None and not isinstance(content, str):
        raise ModelError('Invalid assistant message content.')
    message = {'role': 'assistant', 'content': content}
    raw_calls = raw.get('tool_calls')
    if raw_calls is None:
        return message
    if not isinstance(raw_calls, list) or len(raw_calls) > 32:
        raise ModelError('Invalid or excessive assistant tool calls.')
    calls = []
    ids = set()
    for call in raw_calls:
        try:
            call_id, function = call['id'], call['function']
            name, arguments = function['name'], function['arguments']
        except (KeyError, TypeError) as error:
            raise ModelError('Malformed assistant tool call.') from error
        if (not isinstance(call_id, str) or not 0 < len(call_id) <= 128 or call_id in ids
                or not isinstance(name, str) or not 0 < len(name) <= 128 or not isinstance(arguments, str)):
            raise ModelError('Malformed assistant tool call.')
        ids.add(call_id)
        entry = {'id': call_id, 'type': 'function', 'function': {'name': name, 'arguments': arguments}}
        extra = call.get('extra_content')
        # Some providers (Gemini 3 via the OpenAI-compatible endpoint) attach a reasoning signature that must be
        # sent back unchanged on the next turn. Keep it only if it is small JSON.
        if isinstance(extra, dict) and len(json.dumps(extra)) <= 16384:
            entry['extra_content'] = extra
        calls.append(entry)
    message['tool_calls'] = calls
    return message



def backoff_seconds(retry_after, attempt):
    """Wait before retrying a rate-limited or temporarily unavailable provider."""
    try:
        if retry_after is not None:
            return min(60.0, max(1.0, float(retry_after)))
    except ValueError:
        pass
    return min(60.0, 5.0 * (2 ** attempt))

class LiveModel:
    def __init__(self, on_request=None):
        self.name = os.environ.get('LLM_MODEL') or DEFAULT_MODEL
        self.url = endpoint(os.environ.get('LLM_BASE_URL') or DEFAULT_URL)
        self.auth = os.environ.get('LLM_AUTH', '').strip()
        self.input_rate = parse_rate('LLM_INPUT_USD_PER_MILLION')
        self.output_rate = parse_rate('LLM_OUTPUT_USD_PER_MILLION')
        self.opener = build_opener(ProxyHandler({}), NoRedirects())
        self.on_request = on_request
        try:
            self.retries = min(6, max(0, int(os.environ.get('LLM_RETRIES') or 4)))
        except ValueError:
            self.retries = 4
        self.retried = 0
        try:
            self.timeout = max(0.05, float(os.environ.get('LLM_TIMEOUT_SECONDS') or 120))
        except ValueError:
            self.timeout = 120.0

    def complete(self, messages, definitions):
        if not self.auth:
            raise ModelError('Set LLM_AUTH in the environment to run the live model.')
        body = json.dumps({'model': self.name, 'messages': messages, 'tools': definitions,
                           'tool_choice': 'auto'}, ensure_ascii=True).encode('utf-8')
        request = Request(self.url, data=body, method='POST', headers={
            'Content-Type': 'application/json', 'Authorization': 'Bearer ' + self.auth,
        })
        retry = {}
        for attempt in range(self.retries + 1):
            if self.on_request is not None:
                self.on_request(**retry)
            try:
                with self.opener.open(request, timeout=self.timeout) as response:
                    raw = response.read(RESPONSE_LIMIT + 1)
                    # A bounded HTTPResponse.read can return short at EOF.
                    remaining = getattr(response, 'length', None)
                    if len(raw) <= RESPONSE_LIMIT and remaining:
                        raise IncompleteRead(raw, remaining)
                break
            except HTTPError as error:
                retry_after = error.headers.get('Retry-After') if error.headers else None
                try:
                    detail = error.read(8192).decode('utf-8', 'replace')
                except (HTTPException, OSError, ValueError):
                    detail = ''
                error.close()
                if error.code == 429 and 'PerDay' in detail:
                    raise ModelError('Model daily quota exhausted (HTTP 429). Use another LLM_MODEL or replay mode.') from error
                if 300 <= error.code < 400:
                    raise NetworkBlocked('Redirect blocked by the outbound network policy.') from error
                if error.code not in (429, 500, 502, 503) or attempt == self.retries:
                    raise ModelError(f'Chat completions returned HTTP {error.code}.') from error
                previous_http_status = error.code
            except (HTTPException, URLError, OSError, ValueError) as error:
                # A reset before the reply is a transport fault; a cut body (IncompleteRead) is not retried.
                if not isinstance(error, (TimeoutError, URLError, ConnectionError)) or attempt == self.retries:
                    raise ModelError(f'Chat completions request failed ({type(error).__name__}).') from error
                previous_http_status, retry_after = None, None
            self.retried += 1
            delay = backoff_seconds(retry_after, attempt)
            wait_started = time.monotonic()
            time.sleep(delay)
            retry = {'previous_http_status': previous_http_status,
                     'retry_wait_seconds': time.monotonic() - wait_started}
        if len(raw) > RESPONSE_LIMIT:
            raise ModelError('Chat completions response exceeded 2 MiB.')
        try:
            result = json.loads(raw)
            choice = result['choices'][0]
            if not isinstance(choice, dict):
                raise ModelError('Invalid chat completions response.')
            finish_reason = choice.get('finish_reason')
            if finish_reason in ('length', 'content_filter'):
                raise ModelError(f'Model did not finish the reply ({finish_reason}).')
            message = message_from(choice['message'])
            model = result.get('model') or self.name
            if not isinstance(model, str):
                raise ModelError('Invalid model name in response.')
        except (ValueError, KeyError, IndexError, TypeError, RecursionError) as error:
            raise ModelError('Invalid chat completions response.') from error
        usage = tokens(result.get('usage'))
        cost = None
        if (self.input_rate is not None and self.output_rate is not None
                and {'prompt_tokens', 'completion_tokens'} <= usage.keys()):
            estimate = (usage['prompt_tokens'] * self.input_rate + usage['completion_tokens'] * self.output_rate) / 1_000_000
            cost = format(estimate, 'f')
        return Reply(message, model, usage, cost)


class ReplayModel:
    def __init__(self, trace_path):
        self.input = None
        self.replies = []
        self.index = 0
        self.terminal = None
        try:
            with trace_path.open(encoding='utf-8') as handle:
                for line in handle:
                    row = json.loads(line)
                    kind, data = row['kind'], row['data']
                    if kind == 'input' and self.input is None:
                        self.input = data
                    elif kind == 'decide':
                        if not isinstance(data['model'], str):
                            raise ModelError('Invalid model name in the replay trace.')
                        self.replies.append(Reply(message_from(data['message']), data['model'],
                                                  tokens(data.get('usage')), data.get('step_cost_usd')))
                    elif kind in ('end', 'stop', 'error'):
                        self.terminal = kind
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError) as error:
            raise ModelError('Cannot read the replay trace.') from error
        if not isinstance(self.input, dict) or self.terminal != 'end':
            raise ModelError('Replay requires a trace from a completed or held run.')
        self.name = self.input.get('model', DEFAULT_MODEL)
        ledger = self.input.get('starting_ledger', [])
        if not isinstance(self.name, str) or not isinstance(ledger, list) or any(
            not isinstance(row, dict) or any(not isinstance(row.get(key), str) for key in ('vendor_id', 'bill_number', 'period'))
            for row in ledger
        ):
            raise ModelError('Invalid starting state in the replay trace.')

    def complete(self, messages, definitions):
        if self.index >= len(self.replies):
            raise ModelError('Replay trace ran out of assistant responses.')
        reply = self.replies[self.index]
        self.index += 1
        return reply
