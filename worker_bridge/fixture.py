import asyncio
import json
import os
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

from worker_bridge.acp import RUNTIME, child_env
from worker_bridge.host import ManagedProcess
from worker_bridge.host_tools import git_executable


FIXTURE = Path(__file__).resolve().parent / 'fixtures'
REPO = RUNTIME / 'fixture'
CLICK_SOURCE = RUNTIME / 'trial' / 'source'
CLICK_BASE = 'fd183b2ced1cb5857784fe7fb22f4982f671f098'
CLICK_EDIT = 'src/click/core.py'
CLICK_CHECK = 'bridge_trial_check.py'
CLICK_TEST = 'python -B -m unittest -v bridge_trial_check'
CLICK_CHECK_SOURCE = FIXTURE / 'click_pilot_checks.py'


def git(cwd, *args, env=None, raw=False, input_bytes=None):
    env = dict(os.environ if env is None else env)
    env.pop('OPENROUTER_API_KEY', None)
    executable = git_executable(environ=env, excluded=(cwd,))
    result = subprocess.run([executable, '-c', f'core.hooksPath={os.devnull}', '-C', str(cwd), *args],
                            check=True, input=input_bytes,
                            stdin=subprocess.DEVNULL if input_bytes is None else None, capture_output=True,
                            encoding=None if raw else 'utf-8', timeout=30, env=env)
    if raw:
        return result.stdout
    return result.stdout.rstrip('\r\n')


def checkout(destination):
    REPO.mkdir(parents=True, exist_ok=True)
    if not (REPO / '.git').exists():
        for name in ('filter_lines.py', 'test_filter_lines.py', 'hold.py'):
            source = FIXTURE / name
            (REPO / source.name).write_bytes(source.read_bytes())
        git(REPO, 'init', '-q')
        git(REPO, 'add', '--', 'filter_lines.py', 'test_filter_lines.py', 'hold.py')
        git(REPO, '-c', 'user.name=Pilot Fixture', '-c', 'user.email=fixture@example.invalid',
            'commit', '-qm', 'Initial disposable fixture')
    base = git(REPO, 'rev-parse', 'HEAD')
    git(REPO, 'worktree', 'add', '--detach', str(destination), base)
    return base


def baseline_file(cwd, base, name):
    return git(cwd, 'show', f'{base}:{name}', raw=True)


def checkout_click(destination):
    if not (CLICK_SOURCE / '.git').is_dir() or git(CLICK_SOURCE, 'rev-parse', 'HEAD') != CLICK_BASE:
        raise ValueError('The public Click 8.2.1 trial checkout is missing or at the wrong revision')
    git(CLICK_SOURCE, 'worktree', 'add', '--detach', str(destination), CLICK_BASE)
    if git(destination, 'rev-parse', 'HEAD') != CLICK_BASE:
        raise ValueError('The Click trial worktree started at an unexpected revision')
    (destination / CLICK_CHECK).write_bytes(CLICK_CHECK_SOURCE.read_bytes())
    return CLICK_BASE


def check_click_verifier(cwd):
    check = cwd / CLICK_CHECK
    if check.is_symlink() or not check.is_file():
        raise ValueError('The frozen Click verifier changed')
    contents = check.read_bytes()
    if contents != CLICK_CHECK_SOURCE.read_bytes():
        raise ValueError('The frozen Click verifier changed')
    return contents


async def verify(cwd, base, *, click_trial=False):
    if click_trial:
        check_click_verifier(cwd)
    elif (cwd / 'test_filter_lines.py').read_bytes().replace(b'\r\n', b'\n') != baseline_file(cwd, base, 'test_filter_lines.py'):
        raise ValueError('The frozen test file changed')
    arguments = [sys.executable, '-B', '-m', 'unittest', '-v']
    if click_trial:
        arguments.append('bridge_trial_check')
    return await verify_command(cwd, arguments, timeout=20)


async def _run_verify_process(cwd, spawn_argv, timeout, log, stdin_data=None, env=None):
    job = ManagedProcess()
    process = None
    try:
        process = await job.start(*spawn_argv,
            cwd=cwd, env=child_env() if env is None else env,
            stdin=asyncio.subprocess.PIPE if stdin_data is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        if stdin_data is not None:
            process.stdin.write(stdin_data)
            await process.stdin.drain()
            process.stdin.close()
        if log is None:
            if stdin_data is None:
                raw = (await asyncio.wait_for(process.communicate(), timeout))[0]
            else:
                raw = await asyncio.wait_for(_collect(process), timeout)
            output = raw.decode(errors='replace').strip()
        else:
            async def capture():
                with log.open('wb') as stream:
                    while chunk := await process.stdout.read(65536):
                        stream.write(chunk)
                await process.wait()

            await asyncio.wait_for(capture(), timeout)
            output = str(log)
    except TimeoutError:
        raise RuntimeError('Independent verification timed out') from None
    finally:
        job.close()
        if process and process.returncode is None:
            if os.name == 'nt':
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await process.wait()
    return process.returncode, output


async def _collect(process):
    chunks = []
    while chunk := await process.stdout.read(65536):
        chunks.append(chunk)
    await process.wait()
    return b''.join(chunks)


def _failed_check(cwd, argv, kind, reason, log, exit_code=2):
    from worker_bridge.python_checks import verifier_config
    message = str(reason)[:600]
    if log is not None:
        Path(log).write_text(message + '\n', encoding='utf-8', errors='replace')
        output = str(log)
    else:
        output = message
    check = {'kind': kind, 'passed': False, 'reason': message,
             'counts': {'run': 0, 'passed': 0, 'failed': 0, 'skipped': 0, 'errors': 1}}
    return {'passed': False, 'exit_code': exit_code, 'output': output, 'check': check,
            'verifier': verifier_config(cwd, [argv])}


async def verify_command(cwd, argv, timeout=120, log=None):
    from worker_bridge import python_checks
    info = python_checks.classify(argv)
    with tempfile.TemporaryDirectory(prefix='worker-bridge-cache-') as temporary:
        env = child_env(Path(temporary) / 'cache', cwd)
        if info is None:
            exit_code, output = await _run_verify_process(cwd, argv, timeout, log, env=env)
            return {'passed': exit_code == 0, 'exit_code': exit_code, 'output': output,
                    'check': {'kind': 'script', 'passed': exit_code == 0},
                    'verifier': python_checks.verifier_config(cwd, [argv])}
        # Recognised unittest/pytest command: run the trusted runner by file
        # path in an isolated interpreter.  Its stdin carries the only copy of
        # the result nonce; its stdout is never trusted as evidence.
        try:
            planned = python_checks.plan(cwd, argv)
        except Exception as error:
            return _failed_check(cwd, argv, info['kind'], str(error), log)
        nonce = secrets.token_hex(16)
        result_path = Path(temporary) / 'result.json'
        config = {'nonce': nonce, 'result_path': str(result_path), 'kind': planned['kind'],
                  'args': planned['args'], 'cwd': planned['cwd'],
                  'import_roots': planned['import_roots'], 'top_names': planned['top_names']}
        spawn_argv = [*planned['interpreter'], '-I', '-B', str(python_checks.TRUSTED_RUNNER)]
        stdin_data = (json.dumps(config) + '\n').encode()
        exit_code, output = await _run_verify_process(cwd, spawn_argv, timeout, log,
                                                      stdin_data=stdin_data, env=env)
        evidence = None
        try:
            value = json.loads(result_path.read_text(encoding='utf-8'))
            if isinstance(value, dict) and value.get('nonce') == nonce:
                evidence = value
        except (OSError, ValueError):
            pass
    if evidence is None:
        return _failed_check(cwd, argv, info['kind'],
                             'Trusted Python test runner produced no valid evidence; '
                             'stdout and exit code alone cannot satisfy a test check', log,
                             exit_code=exit_code)
    passed = bool(exit_code == 0 and evidence.get('passed'))
    evidence = {key: value for key, value in evidence.items() if key != 'nonce'}
    return {'passed': passed, 'exit_code': exit_code, 'output': output, 'check': evidence,
            'verifier': python_checks.verifier_config(cwd, [argv])}
