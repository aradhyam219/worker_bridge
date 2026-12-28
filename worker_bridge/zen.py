"""Anonymous, free-only OpenCode Zen catalog and completion transport."""
import json
import math
import tomllib
import urllib.request

from worker_bridge.privacy import normalize_policy


ROUTE = 'opencode-zen'
MODELS = ('opencode/big-pickle', 'opencode/deepseek-v4.1-flash-free',
          'opencode/muse-spark-1.3-contributor-free')
BASE_URL = 'https://opencode.ai/inference/openai/v1'
USER_AGENT = 'WorkerBridge (+https://github.com/aradhyam219/worker_bridge)'
_CATALOG = ('https://raw.githubusercontent.com/anomalyco/models.dev/dev/'
            'providers/opencode/models/%s.toml')


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


def _bare(model):
    if not isinstance(model, str) or model not in MODELS:
        raise ValueError('Expected an exact OpenCode Zen model ID')
    return model.split('/', 1)[1]


def validate_selection(model, route, privacy=None):
    """Require the exact Zen pair under a standard, model-approved policy."""
    _bare(model)
    if route != ROUTE:
        raise ValueError('Expected the exact OpenCode Zen route')
    policy = normalize_policy(privacy)
    if not isinstance(policy, dict) or policy.get('mode') != 'standard':
        raise ValueError('OpenCode Zen requires the standard privacy mode')
    if not isinstance(policy.get('zen_models'), (list, tuple, set, frozenset)) \
            or model not in policy['zen_models']:
        raise ValueError('The selected Zen model is not approved in the privacy policy')
    if model in (policy.get('blocked_models') or ()):
        raise ValueError('The selected Zen model is blocked in the privacy policy')
    allowed = policy.get('allowed_routes')
    if allowed is not None and (not isinstance(allowed, (list, tuple, set, frozenset))
                                or ROUTE not in allowed):
        raise ValueError('The OpenCode Zen route is not approved for this project')
    return policy


def _zero(value):
    return not isinstance(value, bool) and isinstance(value, (int, float)) \
        and value == 0


def _document_limits(document):
    """Validate a parsed catalog document; descriptive metadata is ignored."""
    if not isinstance(document, dict):
        raise ValueError('Invalid Zen model catalog')
    if type(document.get('schema')) is not int or document.get('schema') != 2:
        raise ValueError('Invalid Zen model catalog: schema must be 2')
    if 'deprecated' in document and type(document['deprecated']) is not bool:
        raise ValueError('Invalid Zen model catalog: deprecated must be a boolean')
    if document.get('deprecated') is True or document.get('status') == 'deprecated':
        raise ValueError('Invalid Zen model catalog: model is deprecated')
    if 'status' in document and document['status'] != 'active':
        raise ValueError('Invalid Zen model catalog: unrecognized model status')
    if any('tier' in key for key in document if isinstance(key, str)):
        raise ValueError('Invalid Zen model catalog: pricing tiers are unsupported')

    tools = (document.get('capabilities') or {}).get('tools') \
        if isinstance(document.get('capabilities'), dict) else None
    if not isinstance(tools, dict) or tools.get('supported') is not True:
        raise ValueError('Invalid Zen model catalog: tool calling is unsupported')

    limit = document.get('limit')
    if not isinstance(limit, dict) or not set(limit) <= {'context', 'input', 'output'} \
            or 'context' not in limit or 'output' not in limit:
        raise ValueError('Invalid Zen model catalog: invalid limit')
    if any(type(limit[k]) is not int or limit[k] < 1
           for k in limit) or limit['context'] < 2:
        raise ValueError('Invalid Zen model catalog: invalid limit')
    context = limit['context']
    prompt = limit.get('input', context)

    api = document.get('api')
    if not isinstance(api, dict) or set(api) != {'chat-completions'}:
        raise ValueError('Invalid Zen model catalog: not a chat-completions model')
    chat = api['chat-completions']
    if not isinstance(chat, dict) or not set(chat) <= {'base_url', 'compatibility'} \
            or chat.get('base_url') != BASE_URL \
            or ('compatibility' in chat and not isinstance(chat['compatibility'], dict)):
        raise ValueError('Invalid Zen model catalog: unexpected Zen API endpoint')

    cost = document.get('cost')
    if not isinstance(cost, dict) or set(cost) != {'text'} \
            or not isinstance(cost['text'], dict) \
            or set(cost['text']) != {'input', 'output'}:
        raise ValueError('Invalid Zen model catalog: invalid cost')
    for side, entry in cost['text'].items():
        allowed = {'price', 'cache'} if side == 'input' else {'price'}
        if not isinstance(entry, dict) or not set(entry) <= allowed \
                or not _zero(entry.get('price')):
            raise ValueError('Invalid Zen model catalog: invalid cost')
    cache = cost['text']['input'].get('cache')
    if cache is not None and (not isinstance(cache, dict)
                              or not set(cache) <= {'read', 'write'}
                              or 'read' not in cache
                              or not _zero(cache['read'])
                              or ('write' in cache and not _zero(cache['write']))):
        raise ValueError('Invalid Zen model catalog: invalid cost')

    return {'context': context, 'prompt': min(prompt, context),
            'completion': min(limit['output'], context)}


def endpoint_limits(model, opener=None):
    """Fetch the fixed upstream TOML and return its context/prompt/completion."""
    request = urllib.request.Request(_CATALOG % _bare(model),
                                      headers={'Accept': 'application/toml'})
    opener = opener or urllib.request.build_opener(NoRedirect())
    try:
        with opener.open(request, timeout=10) as response:
            raw = response.read(64 * 1024 + 1)
        if len(raw) > 64 * 1024:
            raise ValueError('Zen catalog exceeds the size bound')
        document = tomllib.loads(raw.decode('utf-8'))
    except ValueError:
        raise
    except Exception as error:
        raise ValueError('Could not load the Zen model catalog') from error
    return _document_limits(document)


def open_completion(opener, body, *, timeout=45):
    """POST to the fixed Zen chat endpoint via a caller-supplied no-redirect opener.

    The body must carry the full Zen model ID; it is sent with the bare ID,
    OpenRouter extensions stripped, and usage included. No key is sent.
    """
    if not isinstance(body, dict):
        raise ValueError('Completion body must be an object')
    bare = _bare(body.get('model'))
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) \
            or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError('Completion timeout must be a positive number of seconds')
    if opener is None or not hasattr(opener, 'open'):
        raise ValueError('A urllib opener is required')
    options = body.get('stream_options') or {}
    if not isinstance(options, dict):
        raise ValueError('stream_options must be an object')
    outgoing = body.copy()
    for field in ('provider', 'usage', 'reasoning'):
        outgoing.pop(field, None)
    outgoing.pop('stream_options', None)
    if body.get('stream') is True:
        outgoing['stream_options'] = {**options, 'include_usage': True}
    outgoing['model'] = bare
    try:
        payload = json.dumps(outgoing, allow_nan=False).encode('utf-8')
    except (TypeError, ValueError) as error:
        raise ValueError('Completion body must be finite JSON data') from error
    request = urllib.request.Request(BASE_URL + '/chat/completions', payload,
                                     {'Content-Type': 'application/json',
                                      'User-Agent': USER_AGENT}, method='POST')
    return opener.open(request, timeout=timeout)
