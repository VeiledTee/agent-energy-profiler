"""Sampler shutdown when the sampler process is already gone.

stop() polls the process and then terminates it. The process can exit in
between (it was killed, it noticed its parent leave, it failed at start).
Such an exit must never raise ProcessLookupError, and must never be hidden
either: its exit code is what stop() returns, so Session.profile reports a
sampler that died as a failure. Each race is forced deterministically.
"""

import os
import signal
import sys
import tempfile
import time
import unittest
from unittest import mock

from agent_energy_profiler.sampling import Sampler
from agent_energy_profiler.session import Session

from test_profile import FAKE_PYNVML, RUN_ENV, Counter_
from agent_energy_profiler.measurement import CallableReader


def exited(pid, timeout=10.0):
	"""True once `pid` has exited (a zombie: not yet reaped by its parent)."""
	deadline = time.monotonic() + timeout
	while time.monotonic() < deadline:
		try:
			with open(f"/proc/{pid}/stat") as f:
				if f.read().rsplit(")", 1)[-1].split()[0] == "Z":
					return True
		except FileNotFoundError:
			return True
		time.sleep(0.01)
	return False


@unittest.skipUnless(sys.platform.startswith("linux"), "reads /proc for process state")
class TestStopAfterExit(unittest.TestCase):

	def setUp(self):
		self._tmp = tempfile.TemporaryDirectory()
		self.addCleanup(self._tmp.cleanup)
		self.d = self._tmp.name
		fake = os.path.join(self.d, "fake")
		os.makedirs(fake)
		with open(os.path.join(fake, "pynvml.py"), "w") as f:
			f.write(FAKE_PYNVML)
		env = {k: v for k, v in os.environ.items() if k not in RUN_ENV}
		env["PYTHONPATH"] = fake
		patcher = mock.patch.dict(os.environ, env, clear=True)
		patcher.start()
		self.addCleanup(patcher.stop)
		self.power = os.path.join(self.d, "power.csv")

	def started(self):
		s = Sampler(self.power, hz=50).start()
		self.addCleanup(s.stop)
		return s

	def test_process_exits_between_poll_and_terminate(self):
		s = self.started()
		os.kill(s._proc.pid, signal.SIGTERM)          # finishes cleanly, exit code 0
		self.assertTrue(exited(s._proc.pid))
		real_poll = s._proc.poll
		calls = []

		def stale_then_real():
			calls.append(1)
			return None if len(calls) == 1 else real_poll()
		# stop()'s first check still sees it running, as if it exited just after
		with mock.patch.object(s._proc, "poll", stale_then_real):
			code = s.stop()                           # must not raise ProcessLookupError
		self.assertEqual(code, 0)
		self.assertFalse(s.running)
		self.assertEqual(s.stop(), 0)                 # idempotent

	def test_a_killed_sampler_is_reported_not_hidden(self):
		s = self.started()
		os.kill(s._proc.pid, signal.SIGKILL)
		self.assertTrue(exited(s._proc.pid))
		self.assertEqual(s.stop(), -signal.SIGKILL)
		self.assertEqual(s.exit_code, -signal.SIGKILL)

	def test_a_sampler_that_never_starts_raises_with_its_log(self):
		s = Sampler(self.power, hz=50, python="/bin/false", startup_timeout_s=5)
		with self.assertRaisesRegex(RuntimeError, r"produced no samples; see .*sampler\.log"):
			s.start()
		self.assertEqual(s.exit_code, 1)
		self.assertFalse(s.running)
		self.assertEqual(s.stop(), 1)

	def test_profile_with_a_sampler_killed_mid_run_is_incomplete(self):
		with Session.profile("killed", out_dir=os.path.join(self.d, "run"), quiet=True,
		                     gpu=CallableReader(Counter_().read)) as p:
			with p.span("llm:x"):
				os.kill(p.sampler._proc.pid, signal.SIGKILL)
				self.assertTrue(exited(p.sampler._proc.pid))
		self.assertEqual(p.sampler_exit_code, -signal.SIGKILL)
		self.assertEqual(p.profile_status, "incomplete")
		self.assertIn(f"exited with code {-signal.SIGKILL}", str(p.profile_error))


if __name__ == "__main__":
	unittest.main()
