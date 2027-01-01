"""Deterministic replies for the unpaid log-filter exercise."""
import json
import uuid


def tool_call(name, **arguments):
    return {'role': 'assistant', 'content': None, 'tool_calls': [{
        'id': 'call_' + uuid.uuid4().hex, 'type': 'function',
        'function': {'name': name, 'arguments': json.dumps(arguments)},
    }]}


def steps(stage):
    if stage == 0:
        yield tool_call('read', path='filter_lines.py')
        yield tool_call('edit', path='filter_lines.py',
                        oldString='    return [line for line in lines if needle in line]',
                        newString='    if ignore_case:\n        needle = needle.casefold()\n'
                                  '    return [line for line in lines if needle in '
                                  '(line.casefold() if ignore_case else line)]')
    elif stage == 1:
        yield tool_call('edit', path='filter_lines.py',
                        oldString=' if needle in (line.casefold() if ignore_case else line)]',
                        newString=' if (needle in (line.casefold() if ignore_case else line)) != invert_match]')
    else:
        raise ValueError('The unpaid fixture has two scripted assignments')
    yield tool_call('shell', command='python -B -m unittest -v', description='Run the frozen fixture tests')


def scripted_answer(stage, *, cancellation_probe=False):
    if cancellation_probe:
        actions = iter([tool_call('edit', path='filter_lines.py',
                                  oldString='def select(lines, needle, ignore_case=False, invert_match=False):',
                                  newString='def select(lines, needle, ignore_case=False, invert_match=False):\n'
                                            '    # Kept in the worktree if this probe is interrupted.'),
                        tool_call('shell', command='python -B hold.py',
                                  description='Run the harmless Desktop Stop fixture')])
        outcome = 'The cancellation fixture stopped.'
    else:
        actions = iter(steps(stage))
        outcome = 'Finished the scripted fixture edit and ran the tests.'
    summary = {'role': 'assistant', 'content': outcome}

    def answer(request):
        if not request.get('tools'):
            return {'role': 'assistant', 'content': 'Log-filter fixture'}
        return next(actions, summary)

    return answer
