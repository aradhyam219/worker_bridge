"""Run one native command and reap its descendants even if the supervisor dies."""
import ctypes
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time


def stop_children():
    # Only this single-threaded subreaper waits for these direct children.
    # Their PIDs cannot be reused until we reap them. Detached grandchildren
    # are adopted here when their parents exit, so repeat until none remain.
    parent = str(os.getpid()).encode()
    while True:
        # /proc/<pid>/task/<pid>/children requires CONFIG_CHECKPOINT_RESTORE,
        # which is optional on cloud kernels.
        for path in Path('/proc').glob('[0-9]*/stat'):
            try:
                fields = path.read_bytes().rsplit(b') ', 1)[1].split()
                if fields[1] == parent:
                    os.kill(int(path.parent.name), signal.SIGKILL)
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            return
        time.sleep(0.01)


def main():
    lifetime = int(sys.argv[1])
    if os.read(lifetime, 1) != b'1':
        return 1
    if int(os.readlink('/proc/self')) != os.getpid():
        raise RuntimeError('Linux supervision needs /proc in the current PID namespace')
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        raise OSError(ctypes.get_errno(), 'Cannot supervise Linux child processes')
    poller = select.poll()
    poller.register(lifetime, select.POLLIN)
    if poller.poll(0):
        return 1
    child = subprocess.Popen(sys.argv[2:], start_new_session=True)
    try:
        poller.register(os.pidfd_open(child.pid), select.POLLIN)
        poller.poll()
        status = child.poll()
        return status if status is not None and status >= 0 else 1
    finally:
        stop_children()


if __name__ == '__main__':
    sys.exit(main())
