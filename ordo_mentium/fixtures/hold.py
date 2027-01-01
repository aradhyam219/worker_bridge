"""Harmless process tree for the cancellation test."""
import os
from pathlib import Path
import subprocess
import sys
import time


if len(sys.argv) == 1:
    child = subprocess.Popen([sys.executable, __file__, 'child'])
    Path('parent.pid').write_text(str(os.getpid()))
    child.wait()
else:
    Path('child.pid').write_text(str(os.getpid()))
    with Path('heartbeat').open('a') as stream:
        while True:
            stream.write('.')
            stream.flush()
            time.sleep(0.15)
