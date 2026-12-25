"""Cancellable independent checks bound to a candidate fingerprint."""
import asyncio
import time
import uuid

from worker_bridge.fixture import verify_command


SUPERVISION_SECONDS = 60


class Verification:
    def __init__(self, cwd, commands, fingerprint, expected, directory, timeout, finished):
        self.last_owner = time.monotonic()
        self.reason = None
        self.result = {'status': 'running', 'passed': False, 'fingerprint': expected,
                       'checks': [], 'timeout_seconds': timeout}
        self.logs = directory / ('checks-' + uuid.uuid4().hex)
        self.logs.mkdir()

        async def check():
            if fingerprint() != expected:
                raise ValueError('Candidate changed before verification')
            for index, argv in enumerate(commands, 1):
                log = self.logs / f'{index}.log'
                result = await verify_command(cwd, argv, timeout=None, log=log)
                result['log'] = result.pop('output')
                self.result['checks'].append({'argv': argv, **result})
                if fingerprint() != expected:
                    raise ValueError('Candidate changed during verification')

        self.task = asyncio.create_task(self.execute(check, timeout))
        self.task.add_done_callback(lambda _: finished(self.result))

    async def execute(self, check, timeout):
        pending = asyncio.create_task(check())
        try:
            async with asyncio.timeout(timeout):
                while not pending.done():
                    if time.monotonic() - self.last_owner > SUPERVISION_SECONDS:
                        self.reason = self.reason or 'Supervisor lease expired'
                        raise asyncio.CancelledError
                    await asyncio.wait({pending}, timeout=0.25)
                pending.result()
            passed = all(result['passed'] for result in self.result['checks'])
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

    def interrupt(self, reason):
        # Expire the lease rather than repeatedly injecting cancellation while the job is cleaning up.
        self.reason = self.reason or reason
        self.last_owner = float('-inf')
