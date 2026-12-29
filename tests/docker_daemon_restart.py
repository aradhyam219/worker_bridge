"""Manual real-Docker daemon-restart recovery probe (Phase 6).

Run only as the final bridge.yml step on a disposable GitHub-hosted Linux
runner, which passes the explicit opt-in and runner.environment values this
probe checks before touching Docker:

    python -m tests.docker_daemon_restart

It never builds, pulls, or globally cleans anything.  It drives the real
``IsolatedWorkspace.verify`` in a child process against a long guest sleep,
restarts the Docker daemon there (the fixed restart argv lives only in
``_restart_daemon``), then asserts that the interrupted check never passed,
nothing replayed automatically, and a subsequent verification succeeds with
the candidate intact and the abandoned marker/volume reclaimed by the
production logic while an unrelated probe volume and host file survive.
"""
import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid

import worker_bridge.isolation as iso
from tests.docker_recovery import (_candidate_digests, _child_main, _container_ids,
                                   _terminate_child, _volume_labels, _volume_users,
                                   _wait_active)

REPO = Path(__file__).resolve().parents[1]
OPT_IN_ENV = 'WORKER_BRIDGE_DAEMON_RESTART_PROBE'
RUNNER_ENVIRONMENT_ENV = 'WORKER_BRIDGE_RUNNER_ENVIRONMENT'
HOLD_SECONDS = 120


def _require_guarded():
    if (sys.platform != 'linux'
            or os.environ.get('GITHUB_ACTIONS') != 'true'
            or os.environ.get(OPT_IN_ENV) != '1'
            or os.environ.get(RUNNER_ENVIRONMENT_ENV) != 'github-hosted'):
        raise SystemExit(
            'refusing Docker daemon restart probe outside explicit opted-in '
            'GitHub-hosted Linux CI')


def _require_default_socket():
    if os.environ.get('DOCKER_HOST') or os.environ.get('DOCKER_CONTEXT'):
        raise SystemExit('Docker daemon restart probe requires the local default Docker socket')
    try:
        context = json.loads(iso.docker('context', 'inspect', timeout=15))[0]
        endpoint = context['Endpoints']['docker']['Host']
    except Exception as error:
        raise SystemExit(f'cannot prove the local default Docker socket: {error}') from error
    if endpoint != 'unix:///var/run/docker.sock' \
            or not Path('/var/run/docker.sock').is_socket():
        raise SystemExit(
            f'Docker daemon restart probe requires unix:///var/run/docker.sock, got {endpoint!r}')


def _daemon_pid():
    output = subprocess.run(
        ['systemctl', 'show', '-p', 'MainPID', '--value', 'docker.service'],
        check=True, capture_output=True, text=True, timeout=15).stdout
    pid = int(output.strip().rsplit('=', 1)[-1])
    assert pid > 0, output
    return pid


async def _restart_daemon():
    process = await asyncio.create_subprocess_exec(
        'sudo', '-n', 'systemctl', 'restart', 'docker.service',
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        output, _ = await asyncio.wait_for(process.communicate(), 120)
    except TimeoutError:
        process.kill()
        await process.wait()
        raise AssertionError('docker.service restart did not finish within 120s')
    assert process.returncode == 0, output.decode(errors='replace')


async def _wait_daemon_back(old_pid, timeout=120):
    deadline = time.monotonic() + timeout
    while True:
        try:
            pid = await asyncio.to_thread(_daemon_pid)
            if pid != old_pid:
                assert await asyncio.to_thread(
                    iso.docker, 'info', '--format', '{{.ID}}', timeout=15)
                return pid
        except Exception:
            pass
        if time.monotonic() >= deadline:
            raise AssertionError('docker.service did not return with a new PID within 120s')
        await asyncio.sleep(0.5)


def _marker_volumes(marker_dir):
    if not marker_dir.is_dir():
        return set()
    return {path.name for path in marker_dir.iterdir()
            if iso._verify_volume_id(path.name)}


async def _wait_guest_sleeping(child, held_log, marker, child_log, timeout=120):
    # Proof the guest itself started its long sleep (not merely that Docker
    # created a container): its unique flushed line must reach held.log,
    # exactly once, while the verifier child is still alive.
    deadline = time.monotonic() + timeout
    while True:
        if child.poll() is not None:
            tail = child_log.read_bytes()[-2000:].decode(errors='replace') \
                if child_log.is_file() else ''
            raise AssertionError(
                f'verifier child exited before guest hold started '
                f'(rc={child.returncode}): {tail}')
        if held_log.is_file():
            count = held_log.read_text(
                encoding='utf-8', errors='replace').splitlines().count(marker)
            if count == 1:
                return
            assert count == 0, f'guest hold marker printed {count} times: {marker}'
        if time.monotonic() >= deadline:
            raise AssertionError('guest hold marker did not appear within 120s')
        await asyncio.sleep(0.25)


async def _wait_child_exit(child, timeout=120):
    deadline = time.monotonic() + timeout
    while child.poll() is None:
        if time.monotonic() >= deadline:
            raise AssertionError('interrupted verifier child did not exit within 120s')
        await asyncio.sleep(0.25)


async def _wait_container_gone(container, timeout=60):
    # Poll only: removing the verifier container here would force the pass.
    deadline = time.monotonic() + timeout
    while True:
        if not await asyncio.to_thread(_container_ids, container):
            return
        if time.monotonic() >= deadline:
            raise AssertionError(f'verifier container still present: {container}')
        await asyncio.sleep(0.5)


async def main():
    _require_guarded()
    try:
        await asyncio.to_thread(iso.approved_image, iso.IMAGE)
    except Exception as error:
        raise SystemExit(
            'Docker daemon restart probe requires a running local Docker engine and '
            f'the prepared image {iso.IMAGE!r} (it builds/starts neither): {error}') from error
    _require_default_socket()
    if iso.docker('ps', '-q', timeout=15):
        raise SystemExit('refusing daemon restart probe while other containers are running')
    try:
        old_pid = _daemon_pid()
    except Exception as error:
        raise SystemExit(f'cannot read docker.service MainPID: {error}') from error
    with tempfile.TemporaryDirectory(prefix='worker-bridge-docker-daemon-restart-') as temp:
        root = Path(temp)
        runs = root / 'runs'
        child_dir, recovery_dir = runs / uuid.uuid4().hex, runs / uuid.uuid4().hex
        child_dir.mkdir(parents=True)
        recovery_dir.mkdir(parents=True)
        candidate = root / 'candidate'
        candidate.mkdir()
        (candidate / 'app.py').write_text('VALUE = 2\n', encoding='utf-8')
        (candidate / 'verify.py').write_text(
            'from app import VALUE\nassert VALUE == 2\nprint("candidate ok")\n',
            encoding='utf-8')
        hold_token = uuid.uuid4().hex
        guest_marker = f'worker-bridge-daemon-restart-hold-{hold_token}'
        (candidate / 'hold.py').write_text(
            'import time\nfrom app import VALUE\n'
            f'print({guest_marker!r}, flush=True)\n'
            f'time.sleep({HOLD_SECONDS})\nassert VALUE == 2\n', encoding='utf-8')
        unrelated_file = root / 'unrelated.txt'
        unrelated_file.write_text('unrelated host file\n', encoding='utf-8')
        unrelated_volume = f'worker-bridge-probe-unrelated-{uuid.uuid4().hex}'
        before = _candidate_digests(candidate)
        child_ws = iso.IsolatedWorkspace(child_dir)
        recovery = iso.IsolatedWorkspace(recovery_dir)
        assert child_ws.registry == recovery.registry
        assert child_ws.identity == recovery.identity
        marker_dir = recovery.registry / iso.VERIFY_MARKER_DIRNAME
        child = None
        try:
            iso.docker('volume', 'create', unrelated_volume, timeout=30)
            assert _volume_labels(unrelated_volume) is not None
            env = dict(os.environ)
            env['PYTHONPATH'] = str(REPO) + (
                os.pathsep + env['PYTHONPATH'] if env.get('PYTHONPATH') else '')
            child_log = root / 'child.log'
            held_log = root / 'held.log'
            with child_log.open('wb') as child_out:
                child = subprocess.Popen(
                    [sys.executable, '-B', '-m', 'tests.docker_daemon_restart',
                     '--verify-child', str(child_dir), str(candidate), str(held_log)],
                    cwd=str(REPO), env=env, stdin=subprocess.DEVNULL,
                    stdout=child_out, stderr=subprocess.STDOUT)
                abandoned = await _wait_active(child, marker_dir, child_log)
            print(f'verifier active: volume={abandoned}', flush=True)
            await _wait_guest_sleeping(child, held_log, guest_marker, child_log)
            # Immediately before the restart: the guest line is still there
            # exactly once, the marker is the only pending marker, and the
            # owned verifier is the sole running container.
            assert child.poll() is None
            assert _marker_volumes(marker_dir) == {abandoned}, \
                f'expected exactly the owned marker, got {sorted(_marker_volumes(marker_dir))}'
            assert held_log.read_text(
                encoding='utf-8', errors='replace').splitlines().count(guest_marker) == 1, \
                'guest hold marker must appear exactly once in held.log'
            running = iso.docker('ps', '--format', '{{.Names}}', timeout=15).splitlines()
            assert running == [f'{abandoned}-run'], \
                f'expected only the owned verifier running, got {running}'
            print(f'guest holding ({guest_marker}); sole running container '
                  f'{abandoned}-run; restarting daemon.', flush=True)
            await _restart_daemon()
            new_pid = await _wait_daemon_back(old_pid)
            print(f'docker.service restarted: pid {old_pid} -> {new_pid}', flush=True)
            await _wait_child_exit(child)
            child_text = child_log.read_text(encoding='utf-8', errors='replace')
            assert "'passed': True" not in child_text, child_text[-2000:]
            assert "'passed': False" in child_text or child.returncode != 0, child_text[-2000:]
            print(f'interrupted check did not pass (child rc={child.returncode})', flush=True)
            await _wait_container_gone(f'{abandoned}-run')

            # No automatic replay: before the explicit verification below, at
            # most the one interrupted volume may be pending.  If the
            # interrupted verify's own production cleanup already reclaimed
            # it during the outage, both must already be gone together;
            # otherwise they remain provably owned and unused, for the
            # production reclaim pass in the next verification.
            present = _marker_volumes(marker_dir)
            assert present <= {abandoned}, \
                f'automatic replay created verifier volume(s): {sorted(present)}'
            marker = marker_dir / abandoned
            if marker.is_file():
                expected = {iso.VERIFY_LABEL_OWNER: recovery.identity,
                            iso.VERIFY_LABEL_KIND: iso.VERIFY_VOLUME_KIND,
                            iso.VERIFY_LABEL_ID: iso._verify_volume_id(abandoned)}
                assert _volume_labels(abandoned) == expected
                assert not _volume_users(abandoned)
            else:
                assert _volume_labels(abandoned) is None, \
                    'interrupted verifier volume remains without its marker'

            result = await recovery.verify(
                candidate, ['python', '-B', 'verify.py'], 120, root / 'recovery.log')
            assert result['passed'] and result['exit_code'] == 0, result
            assert not marker.exists(), 'production logic did not reclaim the abandoned marker'
            assert _volume_labels(abandoned) is None, \
                'production logic did not reclaim the abandoned volume'
            assert _volume_labels(unrelated_volume) is not None, \
                'unrelated volume did not survive daemon restart/recovery'
            assert unrelated_file.read_text(encoding='utf-8') == 'unrelated host file\n'
            assert _candidate_digests(candidate) == before, \
                'candidate changed across daemon restart/recovery'
            print('abandoned marker/volume reclaimed by production logic; unchanged '
                  'candidate verified; unrelated volume and file survived.', flush=True)
        finally:
            if child is not None and child.poll() is None:
                with suppress(Exception):
                    await _terminate_child(child)
            # Remove only this probe's unrelated volume.  The verifier
            # container/volume/marker are deliberately never removed here:
            # production logic owns them, and leftovers stay as evidence on
            # failure instead of being cleaned away to force a pass.
            with suppress(Exception):
                iso.docker('volume', 'rm', unrelated_volume, timeout=30)
    print('Docker daemon restart probe passed.')


if __name__ == '__main__':
    _require_guarded()
    if sys.argv[1:2] == ['--verify-child']:
        if len(sys.argv) != 5:
            raise SystemExit('usage: --verify-child WORKSPACE SNAPSHOT LOG')
        asyncio.run(_child_main(sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4])))
    else:
        if len(sys.argv) != 1:
            raise SystemExit('usage: python -m tests.docker_daemon_restart')
        asyncio.run(main())
