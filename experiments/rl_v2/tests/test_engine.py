from collections import deque
import importlib.util
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest


class PlayerTape:
    """Record only the public game calls consumed by exported play()."""

    def __init__(self, game):
        self.game = game
        self.calls = deque()

    def _call(self, name, *args):
        if self.game is not None:
            result = getattr(self.game, name)(*args)
            self.calls.append((name, args, result))
            return result
        expected, params, result = self.calls.popleft()
        if (name, args) != (expected, params):
            raise AssertionError(f"Playback diverged: expected {expected}, got {name}")
        return result

    def observe(self):
        return self._call("observe")

    def act(self, action):
        return self._call("act", action)

    def wait(self):
        return self._call("wait")

    def lookup(self, query):
        if self.game is not None:
            return self.game.lookup(query)
        return self.lookup_source(query)


class EngineProbe(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "Uses Linux process signals")
    def test_killed_node_discards_an_episode_during_the_batch_drain(self):
        from types import SimpleNamespace
        import torch
        from experiments.rl_v2.actors import ActorPool
        from experiments.rl_v2.trainer import Rollouts, update

        class PacedTransport:
            size = 2

            def __init__(self, pool):
                self.pool = pool
                self.pending = {}
                self.initial_batches = 2
                self.slow_acts = 0
                self.fast_completed = False

            def submit(self, command, requests):
                if command == "act" and 0 in requests:
                    self.slow_acts += 1
                    if self.slow_acts == 3:
                        if not self.fast_completed:
                            raise AssertionError("Slow actor reached the fault before fast actor finished")
                        worker = self.pool.workers[0][1].pid
                        node, = map(int, subprocess.check_output(
                            ["ps", "-o", "pid=", "--ppid", str(worker)], text=True).split())
                        os.kill(node, signal.SIGKILL)
                self.pending.update({actor: command for actor in requests})
                self.pool.submit(command, requests)

            def receive(self, *, min_batch):
                actors = set(self.pending)
                if self.initial_batches:
                    self.initial_batches -= 1
                elif 1 in actors:
                    actors = {1}
                replies = {}
                while actors - replies.keys():
                    ready = self.pool.receive(actors - replies.keys(), timeout=10)
                    if not ready:
                        raise AssertionError("Actor failed to reply")
                    replies.update(ready)
                for actor, (ok, result) in replies.items():
                    command = self.pending.pop(actor)
                    if ok:
                        state = result[0] if command == "reset" else result["state"]
                        state["test_actor"] = actor
                        self.fast_completed |= actor == 1 and state["terminal"]
                return replies

        class Model(torch.nn.Module):
            def __init__(self):
                super().__init__()
                self.values = torch.nn.ParameterList([torch.nn.Parameter(torch.zeros(())) for _ in range(2)])

            def forward(self, samples):
                logp = [torch.tensor([0.0] + [-torch.inf] * (count - 1)) for _, count in samples]
                values = torch.stack([self.values[actor] for actor, _ in samples])
                return SimpleNamespace(values=values, log_probs=logp,
                                       aux=torch.zeros(len(samples), 2), entropy=torch.zeros(len(samples)))

        model = Model()
        policy = SimpleNamespace(model=model, history_bank=(),
                                 sample=lambda state, *_args, **_kwargs: (
                                     state["test_actor"], len(state["candidates"])))
        config = {"mode": "solo", "difficulty": "NORMAL", "version": "act3autochess@V3_1"}
        with ActorPool(2, max_actions=3) as pool:
            transport = PacedTransport(pool)
            rollouts = Rollouts(transport, policy, config)
            first = rollouts.collect(1)
            self.assertEqual(transport.slow_acts, 3)
            self.assertEqual([item.actor for item in first], [1, 1, 1])
            optimizer = torch.optim.Adam(model.parameters())
            self.assertIsNotNone(update(model, optimizer, first))
            self.assertEqual(rollouts.metrics()["counts"]["technical_failure"], 1)
            self.assertEqual(rollouts.active, {})
            self.assertIsNone(model.values[0].grad)
            self.assertNotIn(model.values[0], optimizer.state)
            self.assertEqual(model.values[0].item(), 0.0)

    def test_two_seasons_rollout_ppo_export_and_frozen_evaluation(self):
        import torch
        from arknights.adapter import Session
        from experiments.rl_v2.actors import ActorPool
        from experiments.rl_v2.features import FeatureEncoder
        from experiments.rl_v2.model import EntityTransformer
        from experiments.rl_v2.policy import PortablePolicy, battle_prediction, export_policy, save_checkpoint
        from experiments.rl_v2.projection import StrongholdSession
        from experiments.rl_v2.trainer import Rollouts, update

        torch.set_num_threads(1)
        for config in (
            {"version": "act3autochess@V3_1", "modeId": "mode_single_5"},
            {"version": "act2autochess"},
        ):
            with self.subTest(version=config["version"]), tempfile.TemporaryDirectory() as temp:
                config = {**config, "mode": "solo", "difficulty": "NORMAL"}
                torch.manual_seed(71)
                policy = PortablePolicy(EntityTransformer(), FeatureEncoder(), max_actions=160)
                optimizer = torch.optim.AdamW(policy.model.parameters(), lr=3e-4)
                started = time.monotonic()
                with ActorPool(4, tmp_dir=temp, max_actions=policy.max_actions) as pool:
                    trainer = Rollouts(pool, policy, config, seed=71)
                    items = trainer.collect(32)
                    self.assertGreaterEqual(len(items), 128)
                    self.assertEqual({item.episode for item in items},
                                     {item.episode for item in items if item.boundary == "terminal"})
                    self.assertTrue(all(item.boundary != "failure" for item in items))
                    update(policy.model, optimizer, items, epochs=2, minibatch=128)
                    self.assertEqual(int(optimizer.state[policy.model.value_head.weight]["step"]),
                                     2 * ((len(items) + 127) // 128))
                    decisions_s = len(items) / (time.monotonic() - started)
                    checkpoint = Path(temp) / "weights.pt"
                    save_checkpoint(checkpoint, policy.model, policy.encoder, max_actions=policy.max_actions)
                    entry = export_policy(Path(temp) / "portable", checkpoint)
                    spec = importlib.util.spec_from_file_location("portable_probe", entry)
                    module = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(module)
                    frozen = module.load_policy()
                    started = time.monotonic()
                    evaluation = Rollouts(pool, frozen, config, seed=31, evaluation=True)
                    stats = evaluation.evaluate(4)
                    self.assertEqual(len({result["seed"] for result in evaluation.results}), 4)
                    games_h = 3600 * stats["games"] / (time.monotonic() - started)
                    self.assertEqual(stats["counts"]["technical_failure"], 0)
                policy.model.eval()
                max_difference = 0.0
                with Session(**config, seed=71, max_requests=10000) as game:
                    tape = PlayerTape(game)
                    exported_failure = False
                    try:
                        result = module.play(tape)
                    except RuntimeError as exc:
                        self.assertRegex(str(exc), r"(action_budget|no_candidates) at round=\d+ actions=\d+")
                        exported_failure = True
                    tape.game = None
                    tape.lookup_source = game.lookup
                    session = StrongholdSession(tape, max_actions=policy.max_actions)
                    state = session.observe()
                    compared = 0
                    while not state["terminal"]:
                        compared += 1
                        before = policy.forward(state, session.lookup).logits[0]
                        exported = frozen.forward(state, session.lookup)
                        after = exported.logits[0]
                        self.assertTrue(torch.equal(before.isfinite(), after.isfinite()))
                        finite = before.isfinite()
                        max_difference = max(max_difference, float((before[finite] - after[finite]).abs().max()))
                        intent = state["candidates"][int(after.argmax())]
                        state = session.act(intent, prediction=battle_prediction(exported.aux[0]))["state"]
                    self.assertGreater(compared, 0)
                    self.assertEqual(bool(state.get("failure")), exported_failure)
                    if not exported_failure:
                        self.assertEqual(result, state["outcome"])
                    self.assertFalse(tape.calls)
                self.assertLess(max_difference, 1e-5)
                with (entry.parent / "weights.pt").open("ab") as stream:
                    stream.write(b"mismatched transport")
                with self.assertRaisesRegex(RuntimeError, "Export file changed: weights.pt"):
                    module.load_policy()
                print(f"\n{config['version']}: {decisions_s:.2f} decisions/s, "
                      f"{games_h:.2f} games/h (frozen), export max logit diff={max_difference:.2g}",
                      flush=True)
