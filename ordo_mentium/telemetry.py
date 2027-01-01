"""Summarize provider usage without counting token subsets twice."""
import hashlib
import hmac
import json


TOKEN_FIELDS = (
    'input_tokens', 'cached_input_tokens', 'uncached_input_tokens', 'cache_write_tokens',
    'output_tokens', 'reasoning_tokens',
)


def token_count(value):
    return value if type(value) is int and value >= 0 else None


def token_accounting(rows, requests):
    """Sum known generation usage; report missing observations separately.

    Uncached input is input minus cache reads. Cache writes, where reported,
    are a subset of input, and reasoning tokens are a subset of output.
    """
    generations = {row['generation']: row.get('usage') or {} for row in rows}
    totals = dict.fromkeys(TOKEN_FIELDS, 0)
    missing = dict.fromkeys(TOKEN_FIELDS, max(0, requests - len(generations)))
    paired_input = paired_cached = 0
    for usage in generations.values():
        prompt = token_count(usage.get('prompt_tokens'))
        completion = token_count(usage.get('completion_tokens'))
        prompt_details = usage.get('prompt_tokens_details')
        completion_details = usage.get('completion_tokens_details')
        prompt_details = prompt_details if isinstance(prompt_details, dict) else {}
        completion_details = completion_details if isinstance(completion_details, dict) else {}
        cached = token_count(prompt_details.get('cached_tokens'))
        writes = token_count(prompt_details.get('cache_write_tokens'))
        reasoning = token_count(completion_details.get('reasoning_tokens'))
        if prompt is not None:
            if cached is not None and cached > prompt:
                cached = None
            if writes is not None and writes > prompt:
                writes = None
        if completion is not None and reasoning is not None and reasoning > completion:
            reasoning = None
        uncached = None
        if prompt is not None and cached is not None:
            uncached = prompt - cached
            paired_input += prompt
            paired_cached += cached
        for field, count in zip(TOKEN_FIELDS, (prompt, cached, uncached, writes, completion, reasoning)):
            if count is None:
                missing[field] += 1
            else:
                totals[field] += count
    return {
        **totals, 'missing': missing, 'cache_covered_input_tokens': paired_input,
        'cache_covered_read_tokens': paired_cached,
        'cache_hit_rate': paired_cached / paired_input if paired_input else None,
    }


def combine_token_accounting(summaries):
    """Combine disjoint subagent aggregates using weighted cache hit rates."""
    totals = dict.fromkeys(TOKEN_FIELDS, 0)
    missing = dict.fromkeys(TOKEN_FIELDS, 0)
    paired_input = paired_cached = 0
    for summary in summaries:
        for field in TOKEN_FIELDS:
            totals[field] += summary[field]
            missing[field] += summary['missing'][field]
        paired_input += summary['cache_covered_input_tokens']
        paired_cached += summary['cache_covered_read_tokens']
    return {
        **totals, 'missing': missing, 'cache_covered_input_tokens': paired_input,
        'cache_covered_read_tokens': paired_cached,
        'cache_hit_rate': paired_cached / paired_input if paired_input else None,
    }


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')


def prompt_diagnostics(body, key, previous=None):
    """Compare canonical request structure using subagent-specific keyed digests.

    Record a logarithmic number of message-prefix checkpoints plus the final
    prefix. Compare the previous recorded request's full prefix when present.
    This describes request structure, not an exact provider token cache trace.
    """
    messages = body.get('messages')
    if not isinstance(messages, list):
        messages = []
    tools = canonical(body.get('tools'))
    earlier = (previous or {}).get('message_prefix_fingerprints') or {}
    prefix = hmac.new(key, b'message-prefix\0', hashlib.sha256)
    checkpoints = {}
    message_bytes = 0
    common_prefix = 0
    for count, message in enumerate(messages, 1):
        encoded = canonical(message)
        message_bytes += len(encoded)
        prefix.update(len(encoded).to_bytes(8, 'big'))
        prefix.update(encoded)
        fixed_checkpoint = count == len(messages) or (count & (count - 1)) == 0
        earlier_checkpoint = str(count) in earlier
        if fixed_checkpoint or earlier_checkpoint:
            fingerprint = prefix.hexdigest()[:32]
            if fixed_checkpoint:
                checkpoints[str(count)] = fingerprint
            if earlier_checkpoint and hmac.compare_digest(fingerprint, earlier[str(count)]):
                common_prefix = count
    tool_fingerprint = hmac.new(key, b'tools\0' + tools, hashlib.sha256).hexdigest()[:32]
    result = {
        'message_count': len(messages),
        'canonical_message_bytes': message_bytes,
        'canonical_tool_bytes': len(tools),
        'tools_fingerprint': tool_fingerprint,
        'message_prefix_fingerprints': checkpoints,
    }
    if previous:
        result['shared_prefix_messages_lower_bound'] = common_prefix
        result['tools_unchanged'] = tool_fingerprint == previous.get('tools_fingerprint')
    return result
