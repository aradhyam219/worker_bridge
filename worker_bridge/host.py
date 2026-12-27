"""Host services for the supervisor. Native workers run with the user's authority."""
import asyncio
import os
from pathlib import Path
import re
import sys


if sys.platform == 'win32':
    import msvcrt
    from worker_bridge.windows import ProcessJob, pilot_key, process_running, read_key

    def lock(stream):
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)

elif sys.platform == 'linux':
    import fcntl

    def lock(stream):
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def read_key():
        key = os.environ.get('OPENROUTER_API_KEY', '').strip()
        if not key or not key.isascii() or not key.isprintable() or ' ' in key:
            raise ValueError('Configure OPENROUTER_API_KEY for the Linux supervisor')
        return key

    pilot_key = read_key

    def process_running(pid):
        try:
            stat = Path(f'/proc/{pid}/stat').read_bytes()
        except FileNotFoundError:
            return False
        return stat.rsplit(b') ', 1)[1][:1] not in (b'Z', b'X')

else:
    raise RuntimeError('Worker Bridge requires Windows or Linux')


def strict_key():
    """A proxy placeholder cannot establish the identity of the account key."""
    key = pilot_key()
    if not re.fullmatch(r'sk-or-v1-[0-9a-fA-F]{64}', key):
        raise ValueError('Strict ZDR requires a locally fingerprintable OpenRouter key')
    return key


class ManagedProcess:
    """Keep a Windows job handle or Linux lifetime pipe open until cleanup."""

    def __init__(self):
        self.job = ProcessJob() if sys.platform == 'win32' else None
        self.writer = None

    async def start(self, *argv, **options):
        if self.job is not None:
            process = await asyncio.create_subprocess_exec(*argv, **options)
            try:
                self.job.attach(process.pid)
            except OSError:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
                raise
            return process

        reader, self.writer = os.pipe()
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable, '-I', '-S', str(Path(__file__).with_name('_linux_guard.py')),
                str(reader), *argv, pass_fds=(reader,), start_new_session=True, **options)
            # asyncio may kill the guard if creation is cancelled. It must
            # not start the real command until we own its process handle.
            os.write(self.writer, b'1')
            return process
        finally:
            os.close(reader)

    def close(self):
        if self.job is not None:
            self.job.close()
        if self.writer is not None:
            os.close(self.writer)
            self.writer = None
