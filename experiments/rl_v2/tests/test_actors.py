import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from experiments.rl_v2.actors import ActorPool, replay_fingerprint


class ActorPoolProbe(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "Uses Linux process signals")
    def test_ready_actors_keep_stepping_while_one_backend_is_stopped(self):
        with ActorPool(3) as pool:
            configs = {actor: ({"mode": "solo", "difficulty": "NORMAL", "seed": 50 + actor}, ())
                       for actor in range(3)}
            initial = pool.exchange("reset", configs)
            self.assertTrue(all(ok for ok, _ in initial.values()))
            worker = pool.workers[0][1].pid
            node, = map(int, subprocess.check_output(
                ["ps", "-o", "pid=", "--ppid", str(worker)], text=True).split())
            actions = {actor: (next(action for action in state["candidates"]
                                    if action["type"] == "confirm"), None)
                       for actor, (_, (state, _)) in initial.items()}
            state = initial[0][1][0]
            for kind in ("confirm", "band"):
                action = next(action for action in state["candidates"] if action["type"] == kind)
                ok, reply = pool.exchange("act", {0: (action, None)})[0]
                self.assertTrue(ok and reply["accepted"])
                state = reply["state"]
            prediction = {"passed": 0.6, "lp_loss": 1.5}
            actions[0] = next(action for action in state["candidates"] if action["type"] == "ready"), prediction
            os.kill(node, signal.SIGSTOP)
            try:
                pool.submit("act", actions)
                with self.assertRaises(ValueError):
                    pool.submit("reset", configs)
                for cycle in range(3):
                    completed = {}
                    while len(completed) < 2:
                        replies = pool.receive(min_batch=3, timeout=5)
                        self.assertTrue(replies, "Fast actors stalled behind the stopped backend")
                        completed.update(replies)
                    self.assertEqual(set(completed), {1, 2})
                    self.assertTrue(all(ok and reply["accepted"] for ok, reply in completed.values()))
                    reset = pool.exchange("reset", {actor: configs[actor] for actor in completed})
                    for actor, (ok, (state, replayed)) in reset.items():
                        self.assertTrue(ok)
                        self.assertFalse(replayed)
                        self.assertEqual(replay_fingerprint(state), replay_fingerprint(initial[actor][1][0]))
                    if cycle < 2:
                        pool.submit("act", {actor: actions[actor] for actor in completed})
            finally:
                os.kill(node, signal.SIGCONT)
            actor, (ok, reply) = pool.receive(timeout=5).popitem()
            self.assertEqual(actor, 0)
            self.assertTrue(ok and reply["accepted"])
            self.assertEqual(reply["state"]["battle_records"][0]["prediction"], prediction)
            self.assertEqual(pool.receive(), {})

    @unittest.skipUnless(sys.platform == "linux", "Uses Linux process signals")
    def test_large_request_to_paused_worker_does_not_block_other_rpcs(self):
        config = {"mode": "solo", "difficulty": "NORMAL", "seed": 51}
        with ActorPool(2) as pool:
            self.assertTrue(all(ok for ok, _ in pool.exchange("reset", {0: (config, ()), 1: (config, ())}).values()))
            worker = pool.workers[0][1].pid
            os.kill(worker, signal.SIGSTOP)
            def stalled(*_):
                raise AssertionError("submit blocked while writing to the paused worker")
            handler = signal.signal(signal.SIGALRM, stalled)
            signal.alarm(5)
            try:
                pool.submit("reset", {0: (config, (bytes(2**20),), config, None)})
                pool.submit("lookup", {1: {"kind": "chess", "limit": 1}})
                replies = pool.receive(timeout=3)
                self.assertEqual(set(replies), {1})
                self.assertTrue(replies[1][0])
            finally:
                signal.alarm(0)
                signal.signal(signal.SIGALRM, handler)
                os.kill(worker, signal.SIGCONT)
            self.assertTrue(pool.receive(timeout=5)[0][0])

    @unittest.skipUnless(sys.platform == "linux", "Uses Linux socket backpressure")
    def test_partial_reply_from_paused_worker_does_not_hide_complete_reply(self):
        socketpair = socket.socketpair

        def bounded_socketpair(*args, **kwargs):
            parent, child = socketpair(*args, **kwargs)
            child.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            return parent, child

        config = {"mode": "solo", "difficulty": "NORMAL", "seed": 51}
        with patch("socket.socketpair", side_effect=bounded_socketpair), ActorPool(2) as pool:
            self.assertTrue(all(ok for ok, _ in pool.exchange("reset", {0: (config, ()), 1: (config, ())}).values()))
            channel, process = pool.workers[0]
            pool.submit("lookup", {0: {"kind": "chess", "limit": 100}})
            self.assertTrue(select.select([channel], [], [], 5)[0])
            os.kill(process.pid, signal.SIGSTOP)
            def stalled(*_):
                raise AssertionError("receive blocked on an incomplete frame")
            handler = signal.signal(signal.SIGALRM, stalled)
            signal.alarm(5)
            try:
                pool.submit("lookup", {1: {"kind": "chess", "limit": 1}})
                replies = pool.receive(timeout=3)
                self.assertEqual(set(replies), {1})
                self.assertTrue(replies[1][0])
                self.assertEqual(pool.receive(timeout=0.05), {})
            finally:
                signal.alarm(0)
                signal.signal(signal.SIGALRM, handler)
                os.kill(process.pid, signal.SIGCONT)
            ok, result = pool.receive(timeout=5)[0]
            self.assertTrue(ok)
            self.assertEqual(len(result["entries"]), 100)

    def test_prefix_fingerprints_each_visible_reply(self):
        config = {"mode": "solo", "difficulty": "NORMAL", "seed": 51}
        fallback = {**config, "seed": 52}
        with ActorPool(1) as pool:
            ok, (state, replayed) = pool.exchange("reset", {0: (config, ())})[0]
            self.assertTrue(ok)
            self.assertFalse(replayed)
            initial = replay_fingerprint(state)
            prefix = []
            for operation in ("confirm", "band"):
                action = next(a for a in state["candidates"] if a["type"] == operation)
                ok, result = pool.exchange("act", {0: (action, None)})[0]
                self.assertTrue(ok)
                self.assertTrue(result["accepted"])
                state = result["state"]
                prefix.append((action, True, None, replay_fingerprint(state)))
            valid = pool.exchange("reset", {0: (config, prefix, fallback, initial)})[0]
            self.assertTrue(valid[0])
            self.assertTrue(valid[1][1])
            self.assertEqual(replay_fingerprint(valid[1][0]), prefix[-1][3])

            # Change only the intermediate expectation while the final
            # expectation, legality and both accepted bits stay intact.
            changed = [(*prefix[0][:3], "0" * 64), prefix[1]]
            divergent = pool.exchange("reset", {0: (config, changed, fallback, initial)})[0]
            self.assertTrue(divergent[0])
            self.assertFalse(divergent[1][1])
            natural = pool.exchange("reset", {0: (fallback, ())})[0]
            self.assertEqual(replay_fingerprint(divergent[1][0]), replay_fingerprint(natural[1][0]))

    def test_prefix_rejects_disagreement_before_first_action(self):
        config = {"mode": "solo", "difficulty": "NORMAL", "seed": 51}
        fallback = {**config, "seed": 53}
        with ActorPool(1) as pool:
            ok, (before, _) = pool.exchange("reset", {0: (config, ())})[0]
            self.assertTrue(ok)
            action = next(a for a in before["candidates"] if a["type"] == "confirm")
            ok, reply = pool.exchange("act", {0: (action, None)})[0]
            self.assertTrue(ok)
            self.assertTrue(reply["accepted"])
            prefix = [(action, True, None, replay_fingerprint(reply["state"]))]
            # The exact original after-state can still match even if the
            # expected initial decision is taken from a different phase.
            wrong_initial = replay_fingerprint(reply["state"])
            self.assertNotEqual(wrong_initial, replay_fingerprint(before))
            divergent = pool.exchange("reset", {0: (config, prefix, fallback, wrong_initial)})[0]
            self.assertTrue(divergent[0])
            self.assertFalse(divergent[1][1])

    @unittest.skipUnless(sys.platform == "linux", "Uses Linux /proc child process accounting")
    def test_sigterm_and_sigint_reap_actor_node_and_temporary_directory(self):
        script = """
import os
import signal
import subprocess
import sys
from experiments.rl_v2.actors import ActorPool
with ActorPool(1, tmp_dir=sys.argv[1]) as pool:
    config = {"mode": "solo", "difficulty": "NORMAL", "seed": 51}
    success, result = pool.exchange("reset", {0: (config, ())})[0]
    if not success:
        raise RuntimeError(result)
    worker = pool.workers[0][1].pid
    children = subprocess.check_output(["ps", "-o", "pid=", "--ppid", str(worker)], text=True).split()
    if len(children) != 1:
        raise RuntimeError(f"Expected persistent Node child, got {children}")
    if sys.argv[2] == "busy":
        os.kill(int(children[0]), signal.SIGSTOP)
        pool.submit("lookup", {0: {"kind": "chess", "limit": 1}})
        os.kill(worker, signal.SIGSTOP)
    print(worker, children[0], pool.directory.name, flush=True)
    if sys.argv[2] == "busy":
        pool.receive()
    else:
        signal.pause()
"""
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signum=signum), tempfile.TemporaryDirectory() as tmp:
                mode = "busy" if signum == signal.SIGTERM else "idle"
                with subprocess.Popen(
                    [sys.executable, "-c", script, tmp, mode],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
                ) as child:
                    worker = node = None
                    try:
                        ready = child.stdout.readline()
                        self.assertTrue(ready, child.stderr.read() if not ready else "")
                        worker, node, path = ready.split()
                        self.assertTrue(Path(path).is_dir())
                        for pid in (worker, node):
                            self.assertTrue(Path(f"/proc/{pid}").exists())
                        child.send_signal(signum)
                        _, error = child.communicate(timeout=5)
                        self.assertEqual(child.returncode, 128 + signum, error)
                        for pid in (worker, node):
                            self.assertFalse(Path(f"/proc/{pid}").exists(), f"Leaked child {pid}")
                        self.assertEqual(list(Path(tmp).glob("ark-rl2-*")), [])
                    finally:
                        if child.poll() is None:
                            child.kill()
                        # Test cleanup for a regressing implementation.
                        if worker and Path(f"/proc/{worker}").exists():
                            try:
                                os.killpg(int(worker), signal.SIGKILL)
                            except ProcessLookupError:
                                pass
