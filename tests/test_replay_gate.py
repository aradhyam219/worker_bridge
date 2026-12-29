"""Offline regression for the replay-probe counter gate.

A late concurrent counter writer must stay blocked while the gate is held
(the hard-kill probe's TOCTOU), then proceed unchanged once released. A
failure from the original save must surface exactly once, not be retried
as if it were lock contention.
"""
from concurrent.futures import ThreadPoolExecutor
import errno
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import unittest
from unittest import mock

import tests.replay_interruption as probe
from tests.replay_interruption import counter_gate, gate_save_counter


def fake_gateway(save_counter=None):
    calls = []

    def recording_save(path, value, *, durable=True):
        calls.append((path, value, durable))
        Path(path).write_text(f'{value}\n', encoding='ascii')
        return value

    gateway = SimpleNamespace(
        state_store=SimpleNamespace(save_counter=save_counter or recording_save))
    return gateway, calls


class CounterGateTests(unittest.TestCase):
    def test_uncontended_write_preserves_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            gate, counter = Path(tmp) / 'gate.lock', Path(tmp) / 'request-count.txt'
            gateway, calls = fake_gateway()
            gate_save_counter(gateway, gate)
            self.assertEqual(gateway.state_store.save_counter(counter, 7), 7)
            self.assertEqual(calls, [(counter, 7, True)])
            self.assertEqual(counter.read_text(encoding='ascii'), '7\n')

    def test_save_failure_propagates_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            gate, counter = Path(tmp) / 'gate.lock', Path(tmp) / 'request-count.txt'
            calls = []

            def failing_save(path, value, *, durable=True):
                calls.append((path, value, durable))
                raise PermissionError(errno.EACCES, 'save failed')

            gateway, _ = fake_gateway(save_counter=failing_save)
            gate_save_counter(gateway, gate)
            with counter_gate(gate) as acquired:
                self.assertTrue(acquired)
            with self.assertRaises(PermissionError):
                gateway.state_store.save_counter(counter, 5)
            self.assertEqual(calls, [(counter, 5, True)])

    def test_late_writer_blocked_until_gate_released(self):
        with tempfile.TemporaryDirectory() as tmp:
            gate, counter = Path(tmp) / 'gate.lock', Path(tmp) / 'request-count.txt'
            gateway, calls = fake_gateway()
            gate_save_counter(gateway, gate)
            contended = threading.Event()
            real_lock = probe.host_lock

            def tracking_lock(stream):
                try:
                    return real_lock(stream)
                except OSError:
                    contended.set()
                    raise

            with ThreadPoolExecutor(max_workers=1) as executor:
                with counter_gate(gate) as acquired:
                    self.assertTrue(acquired)
                    with mock.patch.object(probe, 'host_lock', tracking_lock):
                        future = executor.submit(
                            gateway.state_store.save_counter, counter, 3)
                        # Writer has actually seen contention on the held gate.
                        self.assertTrue(contended.wait(5))
                        self.assertFalse(future.done())
                        self.assertEqual(calls, [])
                        self.assertFalse(counter.exists())
                self.assertEqual(future.result(timeout=5), 3)
            self.assertEqual(calls, [(counter, 3, True)])
            self.assertEqual(counter.read_text(encoding='ascii'), '3\n')


if __name__ == '__main__':
    unittest.main()
