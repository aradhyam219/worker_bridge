"""Manual real-Docker recovery probe for abandoned isolated verification.

Run explicitly (never as part of a unit suite) from the repository root:

    python -m tests.docker_recovery

Requires a running local Docker engine and the prepared isolated image
(``iso.IMAGE``); the probe never builds, pulls, or restarts Docker and
never touches a real project.  It drives the real
``IsolatedWorkspace.verify`` directly, so no agent/scripted provider is
needed -- provider behaviour is not what abandonment recovery depends on.

The probe launches one child process running ``--verify-child`` against a
long check, terminates only that child while verification is active, and
then asserts that a subsequent verification reclaims the owned abandoned
volume/marker, the unchanged candidate still verifies, and an unrelated
probe-owned volume and host file survive untouched.
"""
import asyncio
from contextlib import suppress
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid

import worker_bridge.isolation as iso

REPO = Path(__file__).resolve().parents[1]
HOLD_SECONDS = 20


def _digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _candidate_digests(candidate):
    return {name: _digest(candidate / name)
            for name in ('app.py', 'verify.py', 'hold.py')}


def _volume_labels(name):
    return iso._verify_volume_labels(name, 15)


def _container_ids(name):
    return iso.docker('ps', '-a', '-q', '--filter', f'name=^/?{name}$', timeout=15)


def _volume_users(name):
    return iso.docker('ps', '-a', '--filter', f'volume={name}',
                      '--format', '{{.Names}}', timeout=15)


async def _child_main(workspace_dir, snapshot, log):
    workspace = iso.IsolatedWorkspace(workspace_dir)
    result = await workspace.verify(snapshot, ['python', '-B', 'hold.py'], 180, log)
    print(result, flush=True)


async def _wait_active(child, marker_dir, log_path, timeout=120):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if child.poll() is not None:
            tail = log_path.read_bytes()[-2000:].decode(errors='replace') \
                if log_path.is_file() else ''
            raise AssertionError(
                f'verifier child exited early (rc={child.returncode}): {tail}')
        if marker_dir.is_dir():
            for marker in sorted(marker_dir.iterdir()):
                if iso._verify_volume_id(marker.name) is None:
                    continue
                container = f'{marker.name}-run'
                running = await asyncio.to_thread(
                    iso.docker, 'ps', '-q', '--filter', f'name=^/?{container}$',
                    timeout=15)
                if running:
                    return marker.name
        await asyncio.sleep(0.25)
    raise AssertionError('verifier container did not become active within 120s')


async def _terminate_child(child):
    if child.poll() is not None:
        return
    child.terminate()
    try:
        await asyncio.to_thread(child.wait, 15)
    except subprocess.TimeoutExpired:
        child.kill()
        await asyncio.to_thread(child.wait, 15)


async def _wait_owned_container_gone(container):
    # The orphaned guest finishes its bounded hold on its own; only if it
    # somehow outlives that bound is this one exact, probe-owned container
    # removed.  The abandoned volume/marker are deliberately left behind
    # for the production recovery pass in the next verification.
    deadline = time.monotonic() + 75
    while time.monotonic() < deadline:
        if not await asyncio.to_thread(_container_ids, container):
            return
        await asyncio.sleep(0.5)
    await iso.remove_container(container)
    if await asyncio.to_thread(_container_ids, container):
        raise AssertionError(f'owned verifier container still present: {container}')


async def main():
    try:
        await asyncio.to_thread(iso.approved_image, iso.IMAGE)
    except Exception as error:
        raise SystemExit(
            'Docker recovery probe requires a running local Docker engine and '
            f'the prepared image {iso.IMAGE!r} (it builds/starts neither): {error}')
    with tempfile.TemporaryDirectory(prefix='worker-bridge-docker-recovery-') as temp:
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
        (candidate / 'hold.py').write_text(
            'import time\nfrom app import VALUE\n'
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
        abandoned = None
        try:
            iso.docker('volume', 'create', unrelated_volume, timeout=30)
            assert _volume_labels(unrelated_volume) is not None
            env = dict(os.environ)
            env['PYTHONPATH'] = str(REPO) + (
                os.pathsep + env['PYTHONPATH'] if env.get('PYTHONPATH') else '')
            child_log = root / 'child.log'
            with child_log.open('wb') as child_out:
                child = subprocess.Popen(
                    [sys.executable, '-B', '-m', 'tests.docker_recovery',
                     '--verify-child', str(child_dir), str(candidate),
                     str(root / 'held.log')],
                    cwd=str(REPO), env=env, stdin=subprocess.DEVNULL,
                    stdout=child_out, stderr=subprocess.STDOUT)
                abandoned = await _wait_active(child, marker_dir, child_log)
                print(f'verifier active: volume={abandoned}', flush=True)
                await _terminate_child(child)
            assert child.poll() is not None
            print(f'only the probe child was terminated (rc={child.returncode})',
                  flush=True)
            await _wait_owned_container_gone(f'{abandoned}-run')

            # Abandoned, but still provably owned and reclaimable: the dead
            # child's marker and labelled volume remain, unused by any
            # container, alongside the unrelated resources.
            marker = marker_dir / abandoned
            assert marker.is_file(), 'abandoned marker was not left behind'
            expected = {iso.VERIFY_LABEL_OWNER: recovery.identity,
                        iso.VERIFY_LABEL_KIND: iso.VERIFY_VOLUME_KIND,
                        iso.VERIFY_LABEL_ID: iso._verify_volume_id(abandoned)}
            assert _volume_labels(abandoned) == expected
            assert not _volume_users(abandoned)
            assert _volume_labels(unrelated_volume) is not None
            assert _candidate_digests(candidate) == before

            result = await recovery.verify(
                candidate, ['python', '-B', 'verify.py'], 120, root / 'recovery.log')
            assert result['passed'] and result['exit_code'] == 0, result
            assert not marker.exists(), 'recovery did not clear the abandoned marker'
            assert _volume_labels(abandoned) is None, \
                'recovery did not reclaim the abandoned volume'
            assert _volume_labels(unrelated_volume) is not None, \
                'unrelated volume did not survive recovery'
            assert unrelated_file.read_text(encoding='utf-8') == \
                'unrelated host file\n'
            assert _candidate_digests(candidate) == before, \
                'candidate changed across kill/recovery'
            print('abandoned volume/marker reclaimed; unchanged candidate '
                  'verified; unrelated volume and file survived.', flush=True)
        finally:
            if child is not None and child.poll() is None:
                with suppress(Exception):
                    await _terminate_child(child)
            # Remove only this probe's own leftovers (its fresh registry can
            # hold no one else's markers); on the success path the abandoned
            # volume was already reclaimed above, so this is a no-op there.
            if marker_dir.is_dir():
                for leftover in sorted(marker_dir.iterdir()):
                    if iso._verify_volume_id(leftover.name) is None:
                        continue
                    with suppress(Exception):
                        await iso.remove_container(f'{leftover.name}-run')
                    with suppress(Exception):
                        iso.docker('volume', 'rm', leftover.name, timeout=30)
            with suppress(Exception):
                iso.docker('volume', 'rm', unrelated_volume, timeout=30)
    print('Docker recovery probe passed.')


if __name__ == '__main__':
    if sys.argv[1:2] == ['--verify-child']:
        if len(sys.argv) != 5:
            raise SystemExit('usage: --verify-child WORKSPACE SNAPSHOT LOG')
        asyncio.run(_child_main(sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4])))
    else:
        asyncio.run(main())
