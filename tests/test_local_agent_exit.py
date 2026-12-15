"""Custom CLI exit, pipe draining and cancellation without a provider account."""

import io
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch

from backend.agents import local_agents


class LocalAgentExitTests(unittest.TestCase):
    def test_aider_receives_code_mode_only_for_implementation(self):
        source = {"kind": "custom_cli", "adapter": "aider",
                  "command": [sys.executable, "-c", "import sys; print(sys.argv[sys.argv.index('--chat-mode')+1])"]}
        with tempfile.TemporaryDirectory() as cwd:
            for role, expected in (("review", "ask"), ("idea", "ask"), ("backend", "code"), ("frontend", "code"),
                                   ("single", "code"), ("worktree", "code")):
                with self.subTest(role=role), local_agents.dispatch(source, cwd, {}, threading.Event(), role=role) as send:
                    self.assertEqual(send("task", None, lambda *_: None), (expected, None))

    def test_exited_cli_does_not_wait_for_descendants_stdout(self):
        program = (
            "import subprocess,sys\n"
            "sys.stdin.read()\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
            "stdout=sys.stdout, stderr=subprocess.DEVNULL)\n"
            "print('completed', flush=True)\n"
        )
        stop, finished = threading.Event(), threading.Event()
        results, errors, processes = [], [], []
        popen = subprocess.Popen

        def launch(*args, **kwargs):
            process = popen(*args, **kwargs)
            processes.append(process)
            return process

        with tempfile.TemporaryDirectory() as cwd:
            def run():
                try:
                    results.append(local_agents.call(
                        {"kind": "custom_cli", "adapter": "text",
                         "command": [sys.executable, "-c", program]},
                        "test", None, cwd, {}, lambda *_: None, stop))
                except Exception as error:
                    errors.append(error)
                finally:
                    finished.set()

            with patch.object(local_agents.subprocess, "Popen", side_effect=launch):
                worker = threading.Thread(target=run)
                worker.start()
                try:
                    completed = finished.wait(4)
                    self.assertEqual(processes[0].poll(), 0)
                    self.assertTrue(completed, "CLI 已退出，但仍在等待子进程持有的 stdout")
                    self.assertEqual(errors, [])
                    self.assertEqual(results, [("completed", None)])
                finally:
                    stop.set()
                    worker.join(4)
                    self.assertFalse(worker.is_alive())

    def mocked_command(self, get, stop, *, exited):
        process = Mock(stdin=io.StringIO(), stdout=io.StringIO(), returncode=0)
        process.poll.return_value = 0 if exited else None
        pending = Mock()
        clock = [0]

        def receive(**kwargs):
            clock[0] += 100
            return get(**kwargs)

        pending.get.side_effect = receive
        with patch.object(local_agents.subprocess, "Popen", return_value=process), \
                patch.object(local_agents.queue, "Queue", return_value=pending), \
                patch.object(local_agents.threading, "Thread"), \
                patch.object(local_agents.drivers, "_process_tree", return_value=nullcontext()), \
                patch("time.monotonic", side_effect=lambda: clock[0]):
            return local_agents.call({"kind": "custom_cli", "command": ["fixture"]},
                                     "test", None, ".", {}, lambda *_: None, stop)

    def test_exited_cli_drains_buffered_json_even_after_deadline(self):
        stop = threading.Event()
        chunks = iter(['{"text":\n', '"completed", "session_id":"local-1"}\n'])
        empty_reads = 0

        def get(**kwargs):
            nonlocal empty_reads
            try:
                return next(chunks)
            except StopIteration:
                empty_reads += 1
                if empty_reads > 1:
                    stop.set()
                raise queue.Empty

        self.assertEqual(self.mocked_command(get, stop, exited=True), ("completed", "local-1"))
        self.assertEqual(empty_reads, 1)

    def test_live_silent_cli_only_stops_when_cancelled(self):
        stop = threading.Event()
        reads = 0

        def get(**kwargs):
            nonlocal reads
            reads += 1
            if reads == 10:
                stop.set()
            raise queue.Empty

        with self.assertRaisesRegex(InterruptedError, "本地成员已停止"):
            self.mocked_command(get, stop, exited=False)
        self.assertEqual(reads, 10)


if __name__ == "__main__":
    unittest.main()
