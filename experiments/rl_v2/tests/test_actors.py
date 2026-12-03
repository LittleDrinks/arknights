import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest

from experiments.rl_v2.actors import ActorPool, replay_fingerprint


class ActorPoolProbe(unittest.TestCase):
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
    print(worker, children[0], pool.directory.name, flush=True)
    if sys.argv[2] == "busy":
        pool.exchange("lookup", {0: {"kind": "chess", "limit": 1}})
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
                        _, error = child.communicate()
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
