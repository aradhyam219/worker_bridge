import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from worker_bridge.project import PROTECTED


MODEL = 'meta/muse-ember'


def config(profile, base_url, token, live_model=None, *, edit_path='filter_lines.py',
           test_command='python -B -m unittest -v', stop_probe=False, project_scope=None,
           model_limits=None):
    live = live_model is not None
    model = live_model or MODEL
    target = profile / 'config' / 'opencode' / 'opencode.json'
    target.parent.mkdir(parents=True, exist_ok=True)
    rules = [{'action': action, 'resource': resource, 'effect': effect} for action, resource, effect in (
        ('*', '*', 'deny'), ('read', '*', 'allow'), ('glob', '*', 'allow'), ('grep', '*', 'allow'),
        ('question', '*', 'allow'), ('external_directory', '*', 'deny'),
        ('read', '.git*', 'deny'),
        ('opencode_worktree_remove', '*', 'deny'),
    )]
    paths, commands = project_scope if project_scope is not None else ([edit_path], [test_command])
    rules.extend({'action': 'edit', 'resource': path + '*' if path.endswith('/') else path,
                  'effect': 'allow'} for path in paths)
    rules.extend({'action': 'edit', 'resource': pattern, 'effect': 'deny'}
                 for name in PROTECTED for pattern in (name, f'{name}/*', f'*/{name}', f'*/{name}/*'))
    rules.extend({'action': 'shell', 'resource': command, 'effect': 'allow'} for command in commands)
    if stop_probe:
        rules.append({'action': 'shell', 'resource': 'python -B hold.py', 'effect': 'allow'})
    provider_id = 'openrouter' if live else 'pilot'
    provider = {'settings': {'baseURL': base_url, 'apiKey': token},
                'models': {model: {'name': model if live else 'Scripted pilot',
                                   'limit': model_limits or {'context': 1048576 if live else 32000, 'output': 8192},
                                   'tool_call': True}}}
    if not live:
        provider['package'] = '@opencode/ai/providers/openai-compatible'
    configuration = {'model': f'{provider_id}/{model}', 'small_model': f'{provider_id}/{model}',
                     'providers': {provider_id: provider}, 'update': 'disable',
                     'formatter': False, 'snapshots': False, 'permissions': rules}
    if live:
        configuration['disabled_providers'] = ['opencode', 'opencode-go', 'openai', 'anthropic']
    target.write_text(json.dumps(configuration, indent=2), encoding='utf-8')


class ScriptedProvider:
    def __init__(self, answer, *, cost=None):
        self.answer = answer
        self.requests = []
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                data = {'object': 'list', 'data': [{'id': MODEL, 'object': 'model'}]}
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps(data).encode())

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                parent.requests.append(body)
                message = parent.answer(body)
                choice = {'index': 0, 'finish_reason': 'tool_calls' if message.get('tool_calls') else 'stop'}
                base = {'id': f'gen-test-{len(parent.requests)}', 'model': body['model'], 'created': 1}
                usage = {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15}
                if cost is not None:
                    usage['cost'] = cost
                self.send_response(200)
                if body.get('stream'):
                    self.send_header('Content-Type', 'text/event-stream')
                    self.end_headers()
                    base['object'] = 'chat.completion.chunk'
                    delta = {**message}
                    if 'tool_calls' in delta:
                        delta['tool_calls'] = [dict(call, index=i) for i, call in enumerate(delta['tool_calls'])]
                    packets = [{**base, 'choices': [{**choice, 'finish_reason': None, 'delta': delta}]},
                               {**base, 'choices': [{**choice, 'delta': {}}], 'usage': usage}]
                    for packet in packets:
                        self.wfile.write(f'data: {json.dumps(packet)}\n\n'.encode())
                    self.wfile.write(b'data: [DONE]\n\n')
                else:
                    self.send_header('Content-Type', 'application/json')
                    self.end_headers()
                    self.wfile.write(json.dumps({**base, 'object': 'chat.completion',
                        'choices': [{**choice, 'message': message}], 'usage': usage}).encode())

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_port}/v1'

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.server.server_close()
