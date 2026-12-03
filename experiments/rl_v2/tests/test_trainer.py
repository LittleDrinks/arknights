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
                        after = state(actor, getattr(self, "first_faulty_action", False))
                        if after["terminal"]:
                            after["outcome"]["team"]["reason"] = "error"
                        self.first_faulty_action = True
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
        self.assertEqual(sum(item.actor == 1 for item in items), 4)
        self.assertTrue(all(item.actor == 1 for item in items))
        self.assertTrue(all(all(torch.isnan(torch.tensor(item.aux))) for item in items))
        self.assertEqual(rollouts.metrics()["counts"]["technical_failure"], 3)
        optimizer = torch.optim.SGD(policy.model.parameters(), lr=.1)
        update(policy.model, optimizer, items)
        self.assertIsNone(policy.model.rows[0].grad)
        self.assertFalse(torch.equal(policy.model.rows[1].detach(), torch.zeros(2)))
        in_band_failure = rollouts.collect(2)
        self.assertEqual([item.actor for item in in_band_failure], [1, 1])
        self.assertEqual(rollouts.metrics()["counts"]["technical_failure"], 4)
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
