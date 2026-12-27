import asyncio
import os
import subprocess
import sys
from pathlib import Path

from worker_bridge.acp import RUNTIME, child_env
from worker_bridge.host import ManagedProcess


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
    result = subprocess.run(['git', '-c', f'core.hooksPath={os.devnull}', '-C', str(cwd), *args],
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


async def verify_command(cwd, argv, timeout=120, log=None):
    job = ManagedProcess()
    process = None
    try:
        process = await job.start(*argv,
            cwd=cwd, env=child_env(), stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT)
        if log is None:
            output = (await asyncio.wait_for(process.communicate(), timeout))[0].decode(errors='replace').strip()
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
    return {'passed': process.returncode == 0, 'exit_code': process.returncode,
            'output': output}
