import unittest

from experiments.rl_v2.ppo import GAEItem, gae


class AdvantageTest(unittest.TestCase):
    def test_interleaved_actors_terminal_truncation_and_failure(self):
        steps = [
            GAEItem(0, 10, 0.2, 0.4, 0.5),
            GAEItem(1, 20, 0.3, 0.7, 0.2),
            GAEItem(0, 10, 1.0, 0.5, 99.0, "terminal"),
            GAEItem(1, 20, 0.8, 0.2, 0.4, "truncated"),
            GAEItem(0, 11, -1.0, 0.25, 99.0, "failure"),
            GAEItem(1, 21, 0.5, 0.25, 0.5, "truncated"),
        ]
        actual = gae(steps, gamma=0.5, lam=0.5)
        for got, expected in zip(actual, [0.175, -0.1, 0.5, 0.8, -1.25, 0.5], strict=True):
            self.assertAlmostEqual(got, expected, places=14)


class ColdStartPPOTest(unittest.TestCase):
    def test_collect_reuses_the_fast_actor_and_drains_each_budget(self):
        from types import SimpleNamespace
        import torch
        from experiments.rl_v2.trainer import Rollouts, update

        class Transport:
            size = 2

            def __init__(self, budget_failure=False, balanced=False):
                self.requests = {}
                self.steps = [0, 0]
                self.resets = [0, 0]
                self.budget_failure = budget_failure
                self.balanced = balanced

            def submit(self, command, requests):
                assert not self.requests.keys() & requests.keys()
                self.requests.update({actor: command for actor in requests})
                if command == "reset":
                    for actor in requests:
                        self.resets[actor] += 1

            def receive(self, *, min_batch):
                actors = tuple(self.requests)
                if not self.balanced and self.requests.get(0) == "act" and 1 in self.requests:
                    actors = (1,)
                replies = {}
                for actor in actors:
                    command = self.requests.pop(actor)
                    self.steps[actor] = self.steps[actor] + 1 if command == "act" else 0
                    step = self.steps[actor]
                    terminal_step = 5 if self.balanced and actor == 0 else 3
                    state = {"round": 1, "terminal": step == terminal_step, "step": step,
                             "candidates": [{"type": "freeze"}, {"type": "ready"}]}
                    if self.budget_failure and step:
                        state["battle_records"] = [{"round": 1, "participated": True, "lp_after": 15}]
                        if step == 3:
                            state["failure"] = "action_budget"
                    result = (state, False) if command == "reset" else {"accepted": True, "state": state}
                    replies[actor] = True, result
                return replies

        class Model(torch.nn.Module):
            def __init__(self):
                super().__init__()
                self.weight = torch.nn.Parameter(torch.zeros(()))

            def forward(self, samples):
                logp = torch.stack((self.weight, -self.weight)).log_softmax(0)
                entropy = -(logp.exp() * logp).sum()
                return SimpleNamespace(values=torch.tensor(samples) / 4 + self.weight,
                                       log_probs=[logp] * len(samples), aux=torch.zeros((len(samples), 2)),
                                       entropy=entropy.expand(len(samples)))

        policy = SimpleNamespace(history_bank=(), model=Model(),
                                 sample=lambda state, *_args, **_kwargs: state["step"])
        transport = Transport()
        rollouts = Rollouts(transport, policy, {}, reward_mode="sparse")
        first = rollouts.collect(3)
        self.assertEqual([(item.actor, item.boundary) for item in first], [
            (1, "continue"), (1, "continue"), (1, "terminal"), (1, "continue"),
            (1, "continue"), (1, "terminal"), (0, "continue"), (0, "continue"), (0, "terminal"),
        ])
        advantages = gae([GAEItem(item.actor, item.episode, item.reward, item.value,
                                  item.next_value, item.boundary) for item in first], gamma=0.5, lam=0.5)
        self.assertEqual(advantages, [0.03125, -0.375, -1.5] * 3)
        optimizer = torch.optim.SGD(policy.model.parameters(), lr=0.1)
        batches = [first]
        for iteration in range(2):
            if iteration:
                batches.append(rollouts.collect(2))
            items = batches[-1]
            self.assertEqual(len(items), 9)
            self.assertEqual(transport.requests, {})
            self.assertEqual(rollouts.active, {})
            with torch.no_grad():
                fresh = policy.model([item.sample for item in items])
                for item, logp, value in zip(items, fresh.log_probs, fresh.values, strict=True):
                    self.assertEqual((logp[item.action] - item.logp).exp().item(), 1.0)
                    self.assertEqual(value.item(), item.value)
            previous = policy.model.weight.item()
            self.assertIsNotNone(update(policy.model, optimizer, items, minibatch=len(items)))
            self.assertNotEqual(policy.model.weight.item(), previous)
        first, second = batches
        self.assertFalse({item.episode for item in first} & {item.episode for item in second})
        evaluation = Rollouts(Transport(), policy, {}, reward_mode="sparse")
        summary = evaluation.evaluate(3)
        self.assertEqual((summary["games"], summary["decisions"]), (3, 9))

        discounted = Rollouts(Transport(budget_failure=True), policy, {})
        trajectory = [item for item in discounted.collect(3) if item.actor == 1][:3]
        self.assertAlmostEqual(trajectory[0].reward, 0.003)
        self.assertEqual(trajectory[-1].boundary, "terminal")
        self.assertAlmostEqual(sum(item.reward for item in trajectory), -1.30)

        with self.subTest("three committed and three buffered decisions reach the budget of six"):
            balanced = Transport(balanced=True)
            items = Rollouts(balanced, policy, {}, reward_mode="sparse").collect(3)
            self.assertEqual(balanced.resets, [1, 1])
            self.assertEqual([item.actor for item in items], [1] * 3 + [0] * 5)

    def test_cli_defaults_and_overrides_for_gae(self):
        from experiments.rl_v2.trainer import parser

        defaults = parser().parse_args(["--output", "unused"])
        self.assertEqual((defaults.gamma, defaults.lam), (1.0, None))
        overrides = parser().parse_args(["--output", "unused", "--gamma", "1", "--lam", "0.8"])
        self.assertEqual((overrides.gamma, overrides.lam), (1, 0.8))
        for gamma in ("0.995", "0.99"):
            with self.assertRaises(SystemExit):
                parser().parse_args(["--output", "unused", "--gamma", gamma])

    def test_resume_inherits_training_settings_and_adamw_state(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from pathlib import Path
        import tempfile
        import torch
        from experiments.rl_v2.policy import load_checkpoint
        from experiments.rl_v2.trainer import parser, run

        with tempfile.TemporaryDirectory() as directory, redirect_stdout(StringIO()):
            root = Path(directory)
            common = ["--tmp-dir", directory, "--num-actors", "1", "--updates", "1",
                      "--steps-per-actor", "1", "--eval-games", "0"]
            first = root / "first"
            second = root / "second"
            third = root / "third"
            run(parser().parse_args([*common, "--output", str(first), "--history-mode", "none",
                                     "--max-actions", "2", "--lam", "0.7", "--anneal-wins", "0.4",
                                     "--lr", "0.001", "--reward-mode", "sparse", "--ppo-epochs", "3",
                                     "--entropy-floor", "0.2"]))
            resumed = ["--resume-ckpt", str(first / "checkpoint.pt")]
            run(parser().parse_args([*common, *resumed, "--output", str(second)]))
            run(parser().parse_args([*common, *resumed, "--output", str(third), "--history-mode", "shuffled",
                                     "--max-actions", "1", "--lam", "0.3", "--anneal-wins", "0",
                                     "--lr", "0.002", "--reward-mode", "staged", "--ppo-epochs", "1",
                                     "--entropy-floor", "0"]))

            original, inherited, overridden = [
                torch.load(folder / "checkpoint.pt", map_location="cpu", weights_only=True)
                for folder in (first, second, third)
            ]
            keys = ("history_mode", "max_actions", "lam", "anneal_wins")
            self.assertEqual(tuple(inherited[key] for key in keys), ("none", 2, 0.7, 0.4))
            self.assertEqual(tuple(overridden[key] for key in keys), ("shuffled", 1, 0.3, 0.0))
            self.assertEqual(inherited["train_config"],
                             {"reward_mode": "sparse", "ppo_epochs": 3, "entropy_floor": 0.2})
            self.assertEqual(overridden["train_config"],
                             {"reward_mode": "staged", "ppo_epochs": 1, "entropy_floor": 0.0})
            self.assertEqual(inherited["recent_natural_wins"], [False, False])
            for checkpoint, step, lr in ((original, 3, 0.001), (inherited, 6, 0.001), (overridden, 4, 0.002)):
                self.assertEqual(checkpoint["optimizer"]["param_groups"][0]["lr"], lr)
                states = [state for state in checkpoint["optimizer"]["state"].values()
                          if state["step"].item() == step]
                self.assertTrue(states)
                self.assertTrue(any(state["exp_avg"].count_nonzero().item() for state in states))
            for key in ("optimizer", "lam", "anneal_wins", "train_config"):
                del original[key]
            legacy = root / "legacy.pt"
            torch.save(original, legacy)
            loaded = load_checkpoint(legacy, load_optimizer=True)
            self.assertEqual((loaded.history_mode, loaded.max_actions, loaded.lam, loaded.anneal_wins),
                             ("none", 2, 0.95, 0.0))
            self.assertEqual(loaded.train_config,
                             {"reward_mode": "staged", "ppo_epochs": 2, "entropy_floor": 0.4})
            self.assertIsNone(loaded.optimizer_state)

    def test_undiscounted_returns_keep_512_step_terminal_order(self):
        from experiments.rl_v2.rewards import RewardTracker
        from experiments.rl_v2.trainer import parser

        gamma = parser().parse_args(["--output", "unused"]).gamma
        waves = [{"round": number, "participated": True, "passed": True, "lp_after": 15}
                 for number in range(1, 14)]
        win = {"terminal": True, "outcome": {"team": {"victory": True}}}
        loss = {"terminal": True}
        exhausted = {"terminal": True, "failure": "action_budget"}
        for mode in ("sparse", "staged"):
            def episode(end, turn, records=(), *, discount=gamma):
                tracker = RewardTracker(mode)
                rewards = [tracker.step({"battle_records": records}), *([0] * (turn - 2)), tracker.step(end)]
                return gae([GAEItem(0, 1, value, 0, 0) for value in rewards], gamma=discount, lam=1)[0]

            if mode == "sparse":
                self.assertGreater(episode(exhausted, 512, discount=0.995), episode(loss, 64, discount=0.995))
            else:
                self.assertGreater(episode(loss, 512, waves, discount=0.99), episode(win, 396, discount=0.99))
            self.assertGreater(episode(win, 396), episode(loss, 512, waves))
            self.assertGreaterEqual(episode(loss, 64), episode(exhausted, 512, waves))
            self.assertAlmostEqual(episode(win, 512), 1)

    def test_two_actions_learn_after_a_swap_cycle_using_production_ppo(self):
        from types import SimpleNamespace
        import torch
        from experiments.rl_v2.projection import StrongholdSession
        from experiments.rl_v2.rewards import RewardTracker
        from experiments.rl_v2.tests.test_projection import TinyGame
        from experiments.rl_v2.trainer import Decision, update

        class TwoActions(TinyGame):
            def observe(self):
                state = super().observe()
                if self.phase == "RESULT":
                    state["outcome"] = {"team": {"victory": self.won}}
                return state

            def act(self, action):
                if action["type"] == "move":
                    return super().act(action)
                self.phase, self.won = "RESULT", action["type"] == "ready"
                return {"accepted": True, "state": self.observe()}

        class TwoLogits(torch.nn.Module):
            def __init__(self):
                super().__init__()
                self.logits = torch.nn.Parameter(torch.zeros(2))

            def forward(self, samples):
                logs = [self.logits.log_softmax(0) for _ in samples]
                entropy = torch.stack([-(row.exp() * row).sum() for row in logs])
                return SimpleNamespace(log_probs=logs, values=self.logits.new_zeros(len(samples)),
                                       aux=self.logits.new_zeros((len(samples), 2)), entropy=entropy)

        torch.manual_seed(17)
        model = TwoLogits()
        optimizer = torch.optim.SGD(model.parameters(), lr=0.45)
        self.assertEqual(float(model.logits.softmax(0).detach()[1]), 0.5)
        decisions = 0
        for episode in range(16):
            session = StrongholdSession(TwoActions())
            reward = RewardTracker()
            state = session.observe()
            if not episode:
                # Two moves restore the full visible position. Both directed
                # cycle edges are now masked, leaving two terminal actions.
                for _ in range(2):
                    move = next(a for a in state["candidates"] if a["type"] == "move")
                    state = session.act(move)["state"]
                    self.assertEqual(reward.step(state, replay=True), 0.0)
                    self.assertEqual(reward.step(state), 0.0)
                    decisions += 1
                self.assertEqual(reward.step(state), 0.0)
                self.assertEqual({a["type"] for a in state["candidates"]}, {"freeze", "ready"})
            actions = {a["type"]: a for a in state["candidates"]}
            logp = model([None]).log_probs[0].detach()
            action = int(torch.multinomial(logp.exp(), 1))
            kinds = ("freeze", "ready")
            state = session.act(actions[kinds[action]])["state"]
            decisions += 1
            paid = reward.step(state)
            self.assertEqual(paid, (-1, 1)[action])
            self.assertEqual(reward.step(state), 0.0)
            update(model, optimizer, [Decision(0, episode, 1, None, action, kinds,
                                              float(logp[action]), 0., paid, "terminal")])
        probability = float(model.logits.softmax(0).detach()[1])
        self.assertLessEqual(decisions, 50)
        self.assertGreater(probability, 0.8)
        print(f"probe 3 cold-start P(correct)=0.5→{probability:.5f} in {decisions} decisions")


class ActorFaultTest(unittest.TestCase):
    def test_resume_rejects_feature_cache_that_moves_trained_slots(self):
        from pathlib import Path
        import tempfile
        import torch
        from experiments.rl_v2.features import FeatureEncoder
        from experiments.rl_v2.model import EntityTransformer
        from experiments.rl_v2.policy import save_checkpoint
        from experiments.rl_v2.trainer import parser, run

        existing = ("act2autochess", "chess", "a")
        added = ("act2autochess", "chess", "b")
        with tempfile.TemporaryDirectory() as directory:
            checkpoint, cache, output = (Path(directory) / name for name in ("weights.pt", "features.pt", "training"))
            save_checkpoint(checkpoint, EntityTransformer(), FeatureEncoder(id_map={existing: 17}))
            args = parser().parse_args(["--output", str(output), "--tmp-dir", directory,
                                        "--resume-ckpt", str(checkpoint), "--feature-cache", str(cache),
                                        "--num-actors", "1", "--updates", "1", "--max-actions", "1",
                                        "--steps-per-actor", "1", "--eval-games", "0"])
            for mapping in ({existing: 18}, {added: 17}):
                torch.save(FeatureEncoder(id_map=mapping).state_dict(), cache)
                with self.assertRaisesRegex(ValueError, "ID slot conflict"):
                    run(args)
            torch.save(FeatureEncoder(id_map={added: 18}).state_dict(), cache)
            run(args)
            saved = torch.load(output / "checkpoint.pt", map_location="cpu", weights_only=True)
            self.assertEqual(saved["encoder"]["id_map"], {existing: 17, added: 18})

    def test_resume_annealing_counts_natural_games_across_restart_streak(self):
        from pathlib import Path
        import tempfile
        from types import SimpleNamespace
        import torch
        from experiments.rl_v2.features import FeatureEncoder
        from experiments.rl_v2.model import EntityTransformer
        from experiments.rl_v2.policy import PortablePolicy, load_checkpoint, save_checkpoint
        from experiments.rl_v2.trainer import Rollouts

        class Transport:
            size = 1

            def __init__(self):
                self.reply = {}
                self.restarts = 0
                self.step = 0

            def submit(self, command, requests):
                payload = requests[0]
                if command == "reset":
                    replayed = bool(payload[1])
                    self.restarts += replayed
                    self.step = int(replayed)
                    result = ({"terminal": False, "candidates": [{"type": "ready"}]}, replayed)
                else:
                    self.step += 1
                    state = {"terminal": self.step == 2, "candidates": [{"type": "ready"}],
                             "outcome": {"team": {"victory": True}},
                             "battle_records": [{"round": 1, "participated": True, "lp_after": 15}]}
                    result = {"state": state, "accepted": True}
                self.reply[0] = True, result

            def receive(self, *, min_batch):
                replies, self.reply = self.reply, {}
                return replies

        class Model(torch.nn.Module):
            def forward(self, samples):
                return SimpleNamespace(values=torch.zeros(len(samples)), aux=torch.zeros(len(samples), 2),
                                       log_probs=[torch.zeros(1)] * len(samples))

        with tempfile.TemporaryDirectory() as directory:
            checkpoint = Path(directory) / "weights.pt"
            save_checkpoint(checkpoint, EntityTransformer(), FeatureEncoder(), recent_natural_wins=[True] * 64)
            loaded = load_checkpoint(checkpoint)
        self.assertEqual(loaded.recent_natural_wins, (True,) * 64)
        policy = PortablePolicy(Model(), loaded.encoder, recent_natural_wins=loaded.recent_natural_wins)
        policy.sample = lambda *_args, **_kwargs: None
        transport = Transport()
        rollouts = Rollouts(transport, policy, {}, anneal_wins=1.0, restart_ratio=1.0, replay_strategy="uniform")
        self.assertEqual([item.reward for item in rollouts.collect(1)], [0.0, 1.0])
        self.assertEqual(len(rollouts.collect(65)), 65)
        self.assertEqual(transport.restarts, 65)
        rollouts.restart_ratio = 0
        self.assertEqual([item.reward for item in rollouts.collect(1)], [0.0, 1.0])

    def test_lookup_miss_does_not_delay_dispatch_to_encoded_actor(self):
        from types import SimpleNamespace
        import torch
        from experiments.rl_v2.trainer import Rollouts

        class Transport:
            size = 2

            def __init__(self):
                self.pending = {}
                self.dispatched_fast = False

            def submit(self, command, requests):
                self.dispatched_fast |= command == "act" and 1 in requests
                self.pending.update({actor: command for actor in requests})

            def receive(self, *, min_batch):
                replies = {}
                for actor, command in self.pending.items():
                    state = {"actor": actor, "terminal": command == "act", "candidates": [{"type": "ready"}]}
                    if command == "lookup":
                        if not self.dispatched_fast:
                            raise AssertionError("Fast actor was held behind a lookup")
                        result = {"value": 7}
                    else:
                        result = (state, False) if command == "reset" else {"state": state, "accepted": True}
                    replies[actor] = True, result
                self.pending.clear()
                return replies

        class Model(torch.nn.Module):
            def forward(self, samples):
                return SimpleNamespace(values=torch.tensor(samples, dtype=torch.float32),
                                       log_probs=[torch.zeros(1)] * len(samples), aux=torch.zeros(len(samples), 2))

        def sample(state, lookup, **_):
            return 1 if state["actor"] else lookup({"id": "visible"})["value"]

        policy = SimpleNamespace(history_bank=(), model=Model(), sample=sample)
        rollouts = Rollouts(Transport(), policy, {})
        items = rollouts.collect(1)
        self.assertEqual([(item.actor, item.value) for item in items], [(1, 1.0), (0, 7.0), (1, 1.0)])
        self.assertEqual(rollouts.active, {})

    def test_invalid_domain_leaves_no_training_artifacts(self):
        from pathlib import Path
        import tempfile
        from experiments.rl_v2.trainer import parser, run

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "training"
            args = parser().parse_args(["--output", str(output), "--tmp-dir", directory,
                                        "--num-actors", "1", "--updates", "1", "--steps-per-actor", "1",
                                        "--eval-games", "0", "--domain-rand", "unknown_mode_zz"])
            with self.assertRaisesRegex(RuntimeError, "No valid PPO updates"):
                run(args)
            self.assertFalse(any((output / name).exists() for name in ("checkpoint.pt", "export", "metrics.json")))

    def test_prefix_never_updates_when_slow_actor_fails_during_drain(self):
        from types import SimpleNamespace
        import torch
        from experiments.rl_v2.trainer import Rollouts, update

        class Transport:
            size = 2

            def __init__(self):
                self.pending = {}
                self.visited = set()
                self.slow_steps = 0

            def submit(self, command, requests):
                for actor in requests:
                    state = {"actor": actor, "terminal": command == "act" and actor == 1,
                             "candidates": [{"type": "freeze"}, {"type": "ready"}]}
                    if command == "reset":
                        self.pending[actor] = True, (state, False)
                    elif actor == 0 and self.slow_steps >= 2:
                        self.pending[actor] = False, "Backend exited"
                    else:
                        self.slow_steps += actor == 0
                        self.visited.add(actor)
                        self.pending[actor] = True, {"state": state, "accepted": True}

            def receive(self, *, min_batch):
                replies, self.pending = self.pending, {}
                return replies

        class Model(torch.nn.Module):
            def __init__(self):
                super().__init__()
                self.slow_value = torch.nn.Parameter(torch.tensor(0.5))
                self.fast_value = torch.nn.Parameter(torch.tensor(0.0))

            def forward(self, samples):
                values = torch.stack([self.fast_value if actor else self.slow_value for actor in samples])
                return SimpleNamespace(values=values, log_probs=[torch.full((2,), -0.69314718)] * len(samples),
                                       aux=torch.zeros(len(samples), 2), entropy=torch.zeros(len(samples)))

        transport = Transport()
        model = Model()
        optimizer = torch.optim.Adam(model.parameters())
        policy = SimpleNamespace(history_bank=(), model=model,
                                 sample=lambda state, *_args, **_kwargs: state["actor"])
        rollouts = Rollouts(transport, policy, {})
        first = rollouts.collect(1)
        self.assertEqual(transport.visited, {0, 1})
        self.assertEqual([item.actor for item in first], [1, 1])
        self.assertIsNotNone(update(model, optimizer, first))
        second = rollouts.collect(1)
        self.assertIsNotNone(update(model, optimizer, second))
        self.assertGreater(rollouts.metrics()["counts"]["technical_failure"], 0)
        self.assertIsNone(model.slow_value.grad)
        self.assertNotIn(model.slow_value, optimizer.state)
        self.assertEqual(model.slow_value.item(), 0.5)

    def test_faulty_actor_recovers_without_entering_ppo(self):
        from types import SimpleNamespace
        import torch
        from experiments.rl_v2.trainer import Rollouts, update

        def state(actor, terminal=False):
            return {
                "actor": actor, "round": 1, "terminal": terminal,
                "candidates": [{"type": "freeze"}, {"type": "ready"}],
                "outcome": {"team": {"victory": True}} if terminal else None,
                "battle_records": (
                    [{"round": 1, "participated": actor == 0, "passed": True, "lp_loss": 0}]
                    if terminal else []
                ),
            }

        class Transport:
            size = 2

            def __init__(self):
                self.attempt = 0
                self.pending = {}

            def submit(self, command, requests):
                self.pending.update(self.exchange(command, requests))

            def receive(self, *, min_batch):
                replies, self.pending = self.pending, {}
                return replies

            def exchange(self, command, requests):
                results = {}
                for actor in requests:
                    if command == "reset":
                        self.attempt += actor == 0
                        if actor == 0 and self.attempt == 1:
                            results[actor] = False, "Reset interrupted"
                        else:
                            results[actor] = True, (state(actor), False)
                    elif command == "lookup":
                        if actor == 0 and self.attempt == 3:
                            results[actor] = False, "Lookup interrupted"
                        else:
                            results[actor] = True, {}
                    elif actor == 0 and self.attempt == 2:
                        if getattr(self, "first_action", False):
                            results[actor] = False, "Act interrupted"
                        else:
                            self.first_action = True
                            results[actor] = True, {"accepted": True, "state": state(actor)}
                    elif actor == 0 and self.attempt == 4:
                        after = state(actor, True)
                        after["outcome"]["team"]["reason"] = "error"
                        results[actor] = True, {"accepted": True, "state": after}
                    else:
                        results[actor] = True, {"accepted": True, "state": state(actor, True)}
                return results

        class Model(torch.nn.Module):
            def __init__(self):
                super().__init__()
                self.rows = torch.nn.ParameterList([torch.nn.Parameter(torch.zeros(2)) for _ in range(2)])

            def forward(self, samples):
                logp = [self.rows[actor].log_softmax(0) for actor in samples]
                values = logp[0].new_zeros(len(samples))
                entropy = torch.stack([-(row.exp() * row).sum() for row in logp])
                return SimpleNamespace(log_probs=logp, values=values, aux=values.new_zeros((len(samples), 2)),
                                       entropy=entropy)

        class Policy:
            history_bank = ()

            def __init__(self):
                self.model = Model()

            def sample(self, state, lookup, **_):
                lookup({})
                return state["actor"]

        policy = Policy()
        rollouts = Rollouts(Transport(), policy, {})
        items = rollouts.collect(4)
        self.assertEqual(len(items), 8)
        self.assertTrue(all(item.actor == 1 for item in items))
        self.assertTrue(all(all(torch.isnan(torch.tensor(item.aux))) for item in items))
        self.assertEqual(rollouts.metrics()["counts"]["technical_failure"], 4)
        optimizer = torch.optim.SGD(policy.model.parameters(), lr=.1)
        update(policy.model, optimizer, items)
        self.assertIsNone(policy.model.rows[0].grad)
        self.assertFalse(torch.equal(policy.model.rows[1].detach(), torch.zeros(2)))
        recovered = rollouts.collect(1)
        recovered, = [item for item in recovered if item.actor == 0]
        self.assertEqual(recovered.aux, (0, 1))

    def test_natural_and_restarted_outcomes_have_disjoint_denominators(self):
        from types import SimpleNamespace
        from experiments.rl_v2.trainer import Rollouts

        rollouts = Rollouts(None, SimpleNamespace(history_bank=()), {})
        rollouts.results.extend((
            {"full_clear": True, "round_reached": 14},
            {"technical_failure": True},
            {"round_reached": 3},
            {"restart": True, "full_clear": True, "r15_cleared": True, "round_reached": 15},
            {"restart": True, "policy_failure": True},
        ))
        metrics = rollouts.metrics()
        self.assertEqual((metrics["natural_wins"], metrics["natural_games"], metrics["natural_win_rate"]),
                         (1, 3, 1 / 3))
        self.assertEqual((metrics["restart_successes"], metrics["restart_games"], metrics["restart_success_rate"]),
                         (1, 2, 1 / 2))
        self.assertEqual(metrics["stage_pass_rates"][15], 0)
