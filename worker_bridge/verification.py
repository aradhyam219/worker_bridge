"""Cancellable independent checks bound to a candidate fingerprint."""
import asyncio
import inspect
import time
import uuid

from worker_bridge.fixture import verify_command
from worker_bridge.python_checks import config_digest, verifier_config


SUPERVISION_SECONDS = 60


def read_only_report(edit_paths, checks, patch):
    """Explicit read-only report: nothing editable, nothing to run, no patch."""
    return not edit_paths and not checks and not patch


class Verification:
    def __init__(self, cwd, commands, fingerprint, expected, directory, timeout, finished,
                 execute_command=verify_command, execution='native', image=None, verifier=None,
                 integrity_only=False):
        self.lease_until = time.monotonic() + SUPERVISION_SECONDS
        self.reason = None
        # Integrity-only applies only with no commands; the generic empty
        # case (and edits with no tests) must still fail below.
        self.integrity_only = bool(integrity_only and not commands)
        verifier = verifier or verifier_config(cwd, commands, execution=execution, image=image)
        self.result = {'status': 'running', 'passed': False, 'fingerprint': expected,
                       'checks': [], 'timeout_seconds': timeout, 'started_at': time.time(),
                       'verifier': verifier, 'verifier_digest': config_digest(verifier)}
        if self.integrity_only:
            self.result.update(integrity_only=True, kind='integrity_only', label='integrity-only')
        self.logs = directory / ('checks-' + uuid.uuid4().hex)
        self.logs.mkdir()

        async def current():
            value = fingerprint()
            if inspect.isawaitable(value):
                value = await value
            return value

        async def check():
            if await current() != expected:
                raise ValueError('Candidate changed before verification')
            for index, argv in enumerate(commands, 1):
                log = self.logs / f'{index}.log'
                result = await execute_command(cwd, argv, timeout=None, log=log)
                result['log'] = result.pop('output')
                self.result['checks'].append({'argv': argv, **result})
                if await current() != expected:
                    raise ValueError('Candidate changed during verification')
            if not commands and await current() != expected:
                raise ValueError('Candidate changed during verification')

        self.task = asyncio.create_task(self.execute(check, timeout))
        self.task.add_done_callback(lambda _: finished(self.result))

    async def execute(self, check, timeout):
        pending = asyncio.create_task(check())
        try:
            async with asyncio.timeout(timeout):
                while not pending.done():
                    if time.monotonic() > self.lease_until:
                        self.reason = self.reason or 'Supervisor lease expired'
                        raise asyncio.CancelledError
                    await asyncio.wait({pending}, timeout=0.25)
                pending.result()
            passed = bool(self.result['checks']) and all(
                result.get('passed') for result in self.result['checks'])
            if self.integrity_only and not self.result['checks']:
                # Fingerprint held (checked in check()); no tests were run,
                # so this passes as integrity-only only, never as a test pass.
                passed = True
            self.result.update(status='passed' if passed else 'failed', passed=passed)
        except asyncio.CancelledError:
            self.result.update(status='cancelled', reason=self.reason or 'Supervisor cancelled')
        except TimeoutError:
            self.result.update(status='failed', reason='Independent verification deadline exceeded')
        except Exception as error:
            self.result.update(status='failed', reason=str(error)[:600])
        finally:
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            self.result['finished_at'] = time.time()

    def interrupt(self, reason):
        # Expire the lease rather than repeatedly injecting cancellation while the job is cleaning up.
        self.reason = self.reason or reason
        self.lease_until = float('-inf')
