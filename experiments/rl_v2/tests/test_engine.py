from collections import deque
import importlib.util
from pathlib import Path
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
                    self.assertEqual([sum(d.actor == i for d in items) for i in range(4)], [32] * 4)
                    self.assertTrue(all(item.boundary != "failure" for item in items))
                    update(policy.model, optimizer, items, epochs=2, minibatch=128)
                    self.assertEqual(int(optimizer.state[policy.model.value_head.weight]["step"]), 2)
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
