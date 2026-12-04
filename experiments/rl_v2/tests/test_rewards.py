import unittest

from experiments.rl_v2.rewards import RewardTracker


class RewardTest(unittest.TestCase):
    def test_cold_start_rewards_survival_and_preserves_terminal_order(self):
        returns = []
        for fatal_round in range(3, 15):
            tracker = RewardTracker()
            records = [{"round": number, "participated": True, "passed": True,
                        "lp_before": 15, "lp_after": 15, "lp_loss": 0}
                       for number in range(1, fatal_round)]
            fatal = {"round": fatal_round, "participated": True, "passed": False,
                     "lp_before": 15, "lp_after": 0, "lp_loss": 15, "boss_damage_ratio": 0.5}
            returns.append(tracker.step({"terminal": True, "battle_records": [*records, fatal]}))
        for actual, expected in zip(returns, [-1.043, -1.038, -1.031, -1.022, -0.966, -0.962,
                                               -0.956, -0.948, -0.938, -0.935, -0.910, -0.8225], strict=True):
            self.assertAlmostEqual(actual, expected)
        self.assertEqual(sorted(set(returns)), returns)

        early = {"round": 1, "participated": True, "passed": False, "lp_before": 15, "lp_after": 10}
        tracker = RewardTracker()
        self.assertAlmostEqual(tracker.step({"battle_records": [early]}), 0.003)
        self.assertEqual(tracker.step({"battle_records": [early]}), 0)
        for incomplete in ({"lp_after": 0}, {"participated": False}, {"participated": None}):
            tracker = RewardTracker()
            result = tracker.step({"battle_records": [{**early, **incomplete}]})
            self.assertLessEqual(result, 0)

        deficit = {**early, "lp_after": 1}
        for mode, anneal in (("sparse", 1), ("staged", 0), ("staged", 1)):
            tracker = RewardTracker(mode, anneal=anneal)
            shaping = tracker.step({"battle_records": [deficit]})
            if mode == "sparse" or not anneal:
                self.assertEqual(shaping, 0)
            self.assertAlmostEqual(shaping + tracker.step({"terminal": True,
                                   "outcome": {"team": {"victory": True}}}), 1.0)

    def test_sparse_distinguishes_hidden_loss_from_full_clear(self):
        tracker = RewardTracker("sparse")
        team = {"victory": True, "roundsPassed": 14, "hiddenReached": True, "hiddenCleared": False}
        state = {"round": 15, "terminal": True, "outcome": {"team": team, "learner": {"alive": True}}}
        self.assertEqual(tracker.step(state), -1)
        self.assertEqual(tracker.step(state), 0)
        self.assertTrue(tracker.stats["team_victory"])
        self.assertTrue(tracker.stats["r14_win"])
        self.assertTrue(tracker.stats["r15_entered"])
        self.assertFalse(tracker.stats["r15_cleared"])
        self.assertFalse(tracker.stats["full_clear"])
        self.assertTrue(tracker.stats["learner_alive"])
        tracker = RewardTracker("sparse")
        self.assertEqual(tracker.step({**state, "outcome": {"team": {**team, "hiddenCleared": True}}}), 1)
        tracker = RewardTracker("sparse")
        self.assertEqual(tracker.step({**state, "round": 14, "outcome": {"team": {**team, "hiddenReached": False}}}), 1)

    def test_staged_caps_full_progress_and_cannot_turn_r15_loss_into_a_win(self):
        battles = [{"round": number, "participated": True, "passed": True, "lp_after": 15,
                    "boss_damage_ratio": 1.0} for number in range(1, 16)]
        team = {"victory": True, "roundsPassed": 14, "hiddenReached": True, "hiddenCleared": False}
        for mode, anneal, expected in (("staged", 1, 0.29), ("staged", 0, 0), ("sparse", 1, 0)):
            with self.subTest(mode=mode, anneal=anneal):
                tracker = RewardTracker(mode, anneal=anneal)
                progress = tracker.step({"battle_records": battles})
                self.assertAlmostEqual(progress, expected)
                terminal = tracker.step({"terminal": True, "round": 15, "outcome": {"team": team}})
                self.assertEqual(terminal, -1)
                self.assertLessEqual(progress + terminal, -0.70)
                self.assertFalse(tracker.stats["full_clear"])
                self.assertTrue(tracker.stats["r15_entered"])

    def test_staged_rewards_completed_waves_once_with_bounded_boss_progress(self):
        tracker = RewardTracker()
        self.assertEqual(tracker.step({"round": 1, "own": {"permanentLayers": 10**12}}), 0)
        round_1 = {"round": 1, "lp_before": 15, "lp_after": 12, "lp_loss": 3, "passed": False}
        round_2 = {"round": 2, "lp_before": 12, "lp_after": 8, "lp_loss": 4, "passed": False}
        self.assertEqual(tracker.step({"battle_records": [round_1]}), 0)
        self.assertAlmostEqual(tracker.step({"battle_records": [round_1, round_2]}), -0.01)
        self.assertEqual(tracker.step({"battle_records": [round_1, round_2]}), 0)

        wave_7 = {"round": 7, "lp_loss": 2, "passed": False}
        wave_12 = {"round": 12, "lp_loss": 0, "passed": True}
        wave_13 = {"round": 13, "lp_loss": 0, "passed": True}
        self.assertAlmostEqual(tracker.step({"battle_records": [wave_7, wave_12, wave_13]}), 0.0488)
        boss = {"round": 14, "boss_damage_ratio": 0.4, "passed": False}
        self.assertAlmostEqual(tracker.step({"battle_records": [boss]}), 0.03)
        self.assertEqual(tracker.step({"battle_records": [boss]}), 0)
        self.assertEqual(tracker.step({"terminal": True}), -1)
        self.assertLessEqual(tracker.intermediate_spent, 0.30)

    def test_prefix_and_budget_failure_have_no_duplicate_shaping(self):
        wave_12 = {"round": 12, "lp_loss": 0, "passed": True}
        wave_13 = {"round": 13, "lp_loss": 0, "passed": True}
        tracker = RewardTracker()
        self.assertEqual(tracker.step({"battle_records": [wave_12]}, replay=True), 0)
        reward = tracker.step({"battle_records": [wave_12, wave_13]})
        self.assertAlmostEqual(reward, .025)
        end = tracker.step({"terminal": True, "failure": "action_budget"})
        self.assertAlmostEqual(reward + end, -1.30)
        self.assertTrue(tracker.stats["policy_failure"])
        self.assertEqual(tracker.step({"terminal": True}), 0)

    def test_eliminated_learner_does_not_receive_spectator_shaping(self):
        tracker = RewardTracker()
        records = [
            {"round": 11, "lp_before": 1, "lp_after": 0, "lp_loss": 1,
             "participated": True, "passed": False},
            {"round": 12, "lp_before": 0, "lp_after": 0, "lp_loss": 0,
             "participated": False, "passed": True},
            {"round": 13, "lp_before": 0, "lp_after": 0, "lp_loss": 0,
             "participated": False, "passed": True},
        ]
        self.assertAlmostEqual(tracker.step({"battle_records": records}), -0.0014)
        self.assertEqual(tracker.stats["round_passes"], {11: False})
