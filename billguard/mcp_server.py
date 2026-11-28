"""Expose the BillGuard controller over newline-delimited JSON-RPC on stdio."""

from dataclasses import dataclass
import json
from pathlib import Path
import sys
from threading import Thread

from .controller import run
from .state import StateError, Store
from .trace import Trace


PROTOCOL_VERSION = '2024-11-05'
INPUT_DIRS = {'samples', 'tests', 'fixtures', 'inbox'}
STATUSES = {None: 'running', 0: 'done', 1: 'failed', 2: 'held', 3: 'stopped'}
TOOL_SPECS = {
    'start_run': ('Start a live BillGuard run for a repository input.', 'input_path'),
    'get_status': ('Get the status and exit code of a run.', 'run_id'),
    'get_trace': ('Read the events recorded so far for a run.', 'run_id'),
    'stop_run': ('Request cancellation of a run.', 'run_id'),
}


class InvalidParams(ValueError):
    pass


class UnknownMethod(ValueError):
    pass


@dataclass
class Run:
    trace: Trace
    worker: Thread | None = None
    exit_code: int | None = None

    def status(self):
        code = self.exit_code
        return {'run_id': self.trace.run_id, 'status': STATUSES[code], 'exit_code': code}


def input_path(root, value):
    requested = Path(value)
    try:
        candidate = root / requested
        location = candidate.relative_to(root)
        if len(location.parts) < 2 or location.parts[0] not in INPUT_DIRS or '..' in location.parts:
            raise ValueError
        resolved = candidate.resolve(strict=True)
        relative = resolved.relative_to(root)
        if len(relative.parts) > 1 and relative.parts[0] in INPUT_DIRS and resolved.is_file():
            return resolved
    except (OSError, ValueError, RuntimeError):
        pass
    raise InvalidParams('Input must be a regular file inside samples/, tests/, fixtures/ or inbox/.')


def list_tools():
    return [
        {'name': name, 'description': description,
         'inputSchema': {'type': 'object', 'properties': {key: {'type': 'string'}},
                         'required': [key], 'additionalProperties': False}}
        for name, (description, key) in TOOL_SPECS.items()
    ]


class Server:
    def __init__(self, root):
        self.root = root.resolve()
        self.runs = {}

    def dispatch(self, method, params):
        if method == 'initialize':
            return {'protocolVersion': PROTOCOL_VERSION, 'capabilities': {'tools': {}},
                    'serverInfo': {'name': 'billguard', 'version': '0.1.0'}}
        if method == 'notifications/initialized':
            return None
        if method == 'tools/list':
            return {'tools': list_tools()}
        if method == 'tools/call':
            name = params.get('name')
            arguments = params.get('arguments')
            if not isinstance(name, str) or name not in TOOL_SPECS:
                raise InvalidParams('Unknown tool.')
            key = TOOL_SPECS[name][1]
            if (not isinstance(arguments, dict) or arguments.keys() != {key}
                    or not isinstance(arguments[key], str) or not arguments[key].strip()):
                raise InvalidParams(f'Provide a nonempty {key} string.')
            try:
                value = self.call_tool(name, arguments[key])
            except (InvalidParams, StateError, OSError) as error:
                message = 'Could not access the run or sandbox.' if isinstance(error, OSError) else str(error)
                return {'content': [{'type': 'text', 'text': message}], 'isError': True}
            return {'content': [{'type': 'text', 'text': json.dumps(value, ensure_ascii=True)}]}
        raise UnknownMethod

    def call_tool(self, name, value):
        if name == 'start_run':
            path = input_path(self.root, value)
            entry = Run(Trace(self.root))

            def process():
                try:
                    entry.exit_code, _ = run(self.root, path, trace=entry.trace)
                except Exception:
                    entry.trace.close()
                    entry.exit_code = 1

            entry.worker = Thread(target=process, daemon=True)
            self.runs[entry.trace.run_id] = entry
            entry.worker.start()
            return entry.status()

        entry = self.runs.get(value)
        if entry is None:
            raise InvalidParams('Unknown run id.')
        if name == 'get_status':
            return entry.status()
        if name == 'stop_run':
            requested = entry.exit_code is None
            if requested:
                Store(self.root).request_stop(value, 'mcp_stop_run')
            return {**entry.status(), 'stop_requested': requested}

        events = []
        with entry.trace.lock, entry.trace.path.open(encoding='utf-8') as handle:
            events.extend(json.loads(line) for line in handle if line.endswith('\n'))
        return {'run_id': value, 'trace': entry.trace.path.relative_to(self.root).as_posix(), 'events': events}

    def close(self):
        pending = [entry for entry in self.runs.values() if entry.exit_code is None]
        if pending:
            store = Store(self.root)
            for entry in pending:
                store.request_stop(entry.trace.run_id)
            for entry in pending:
                entry.worker.join()


def error_response(request_id, code, message):
    return {'jsonrpc': '2.0', 'id': request_id, 'error': {'code': code, 'message': message}}


def response(server, line):
    try:
        request = json.loads(line)
    except (ValueError, RecursionError):
        return error_response(None, -32700, 'Parse error.')
    if (not isinstance(request, dict) or request.get('jsonrpc') != '2.0'
            or not isinstance(request.get('method'), str)
            or type(request.get('id')) not in (str, int, type(None))):
        return error_response(None, -32600, 'Invalid request.')
    request_id = request.get('id')
    notification = 'id' not in request
    try:
        params = request.get('params', {})
        if not isinstance(params, dict):
            raise InvalidParams('Expected named parameters.')
        result = server.dispatch(request['method'], params)
    except UnknownMethod:
        reply = error_response(request_id, -32601, 'Method not found.')
    except InvalidParams as error:
        reply = error_response(request_id, -32602, str(error))
    except Exception:
        reply = error_response(request_id, -32603, 'Internal error.')
    else:
        reply = {'jsonrpc': '2.0', 'id': request_id, 'result': result}
    return None if notification else reply


def serve(root):
    server = Server(root)
    try:
        for line in sys.stdin.buffer:
            reply = response(server, line)
            if reply is not None:
                print(json.dumps(reply, ensure_ascii=True), flush=True)
    finally:
        server.close()
    return 0
