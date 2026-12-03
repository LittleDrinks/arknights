from contextlib import redirect_stdout
from importlib.util import find_spec
from io import StringIO
import math
import os
import unittest
from unittest.mock import patch

from arknights.adapter import Session
from experiments import heuristic
from experiments.sol import agent


REGULATION = 'act3autochess@V3_1'


class FirstCombatReached(Exception):
    pass


class ObservedSession(Session):
    def __init__(self, *, stop_on_combat=False, **config):
        super().__init__(version=REGULATION, seed=1, mode='solo', max_requests=1024, **config)
        self.accepted = []
        self.command_prices = []
        self.stop_on_combat = stop_on_combat

    def act(self, action):
        reply = super().act(action)
        if reply['accepted']:
            self.accepted.append(action)
            if action['type'] == 'command':
                self.command_prices.append(reply['state']['own']['shop']['slots'][3]['price'])
        return reply

    def wait(self):
        state = super().wait()
        if self.stop_on_combat and state['phase'] == 'COMBAT':
            raise FirstCombatReached
        return state


class RegulationPolicies(unittest.TestCase):
    def assert_distinct_command_logits(self, decision, observation, features, count):
        import torch
        from experiments.rl.common import ActorCritic

        indices = [index for index, action in enumerate(decision.actions) if action['type'] == 'command']
        self.assertEqual(len(indices), count)
        with torch.random.fork_rng(devices=[]), torch.no_grad():
            torch.manual_seed(17)
            logits, _ = ActorCritic()(observation, features[indices])
        self.assertGreater(float(logits.max() - logits.min()), 1e-6)

    def enter_prep(self, game, band):
        for action in ({'type': 'confirm'}, {'type': 'band', 'bandId': band}, {'type': 'diyBring', 'slots': []}):
            reply = game.act(action)
            self.assertTrue(reply['accepted'], reply['result'])
            state = game.wait()
        self.assertEqual(state['phase'], 'PREP')
        return state

    def test_heuristics_complete_native_solo_games_after_custom_check(self):
        for policy in (heuristic, agent):
            for difficulty in ('NORMAL', 'HARD'):
                with self.subTest(policy=policy.__name__, difficulty=difficulty):
                    with ObservedSession(difficulty=difficulty) as game, redirect_stdout(StringIO()):
                        policy.play(game)
                        terminal = game.observe()
                    self.assertIn({'type': 'diyBring', 'slots': []}, game.accepted)
                    self.assertTrue(terminal['terminal'])
                    self.assertIsNotNone(terminal['outcome'])
                    self.assertGreaterEqual(terminal['round'], 1)
                    self.assertEqual([action['type'] for action in game.accepted[:2]], ['bondGroup', 'confirm'])

    @unittest.skipUnless(find_spec('torch'), 'PyTorch required by the RL environment')
    def test_rl_environment_steps_through_native_custom_check(self):
        from experiments.rl.common import PlayerEnv

        for difficulty in ('NORMAL', 'HARD'):
            with self.subTest(difficulty=difficulty), patch.dict(os.environ, ARK_GAME_VERSION=REGULATION):
                env = PlayerEnv(seed=1, mode='solo', difficulty=difficulty, reward_mode='sparse')
                try:
                    decision = env.reset()
                    for kind in ('bondGroup', 'confirm', 'wait', 'band', 'wait', 'diyBring', 'wait', 'ready', 'wait'):
                        index = next((i for i, action in enumerate(decision.actions) if action['type'] == kind), None)
                        self.assertIsNotNone(index, f'Missing native {kind} candidate')
                        decision, reward, terminated, truncated, info = env.step(index)
                        self.assertFalse(truncated, info)
                        self.assertFalse(terminated, info)
                        self.assertTrue(info['accepted'], info)
                        self.assertEqual(reward, 0)
                        if kind == 'bondGroup':
                            self.assertEqual(info['action']['idx'], 1)
                            self.assertEqual([action['type'] for action in decision.actions], ['confirm'])
                    self.assertEqual(info['steps'], 9)
                finally:
                    env.close()

    def test_heuristics_resolve_native_command_draft_before_readying(self):
        for policy in (heuristic, agent):
            with self.subTest(policy=policy.__name__):
                with ObservedSession(difficulty='NORMAL', stop_on_combat=True) as game, redirect_stdout(StringIO()):
                    prep = self.enter_prep(game, 'band_random')
                    draft = prep['own']['commandDraft']
                    self.assertEqual(draft['choiceId'], 'skill_change_2')
                    self.assertFalse(prep['own']['canReady'])
                    with self.assertRaises(FirstCombatReached):
                        policy.play(game)
                    self.assertIn({'type': 'commandChoice', 'choiceId': draft['id'], 'idx': 0}, game.accepted)

    @unittest.skipUnless(find_spec('torch'), 'PyTorch required by the RL environment')
    def test_rl_candidates_resolve_native_command_draft(self):
        from experiments.rl.common import build_decision

        with ObservedSession(difficulty='HARD') as game:
            prep = self.enter_prep(game, 'band_random')
            draft = prep['own']['commandDraft']
            self.assertEqual(draft['choiceId'], 'skill_change_2')
            actions = build_decision(prep).actions
            self.assertEqual([(action['type'], action['idx'], action['choiceId']) for action in actions],
                             [('commandChoice', 0, draft['id']), ('commandChoice', 1, draft['id'])])
            reply = game.act(actions[1])
            self.assertTrue(reply['accepted'], reply['result'])
            self.assertIsNone(reply['state']['own']['commandDraft'])
            self.assertTrue(reply['state']['own']['canReady'])

    def test_heuristics_use_native_discount_before_buying_equipment(self):
        for policy in (heuristic, agent):
            with self.subTest(policy=policy.__name__):
                with ObservedSession(difficulty='NORMAL', stop_on_combat=True) as game, redirect_stdout(StringIO()):
                    prep = self.enter_prep(game, 'band_price')
                    self.assertEqual(prep['own']['shop']['slots'][3]['price'], 1)
                    with self.assertRaises(FirstCombatReached):
                        policy.play(game)
                    self.assertEqual(game.command_prices, [0])

    @unittest.skipUnless(find_spec('torch'), 'PyTorch required by the RL environment')
    def test_rl_candidate_executes_native_discount_once(self):
        from experiments.rl.common import build_decision

        with ObservedSession(difficulty='NORMAL') as game:
            prep = self.enter_prep(game, 'band_price')
            self.assertEqual(prep['own']['shop']['slots'][3]['price'], 1)
            commands = [action for action in build_decision(prep).actions if action['type'] == 'command']
            self.assertEqual(len(commands), 1)
            reply = game.act(commands[0])
            self.assertTrue(reply['accepted'], reply['result'])
            self.assertEqual(game.command_prices, [0])
            self.assertFalse(any(action['type'] == 'command' for action in build_decision(reply['state']).actions))

    @unittest.skipUnless(find_spec('torch'), 'PyTorch required by the RL environment')
    def test_rl_distinguishes_native_transfer_shop_targets(self):
        from experiments.rl.common import build_decision, tensorize

        with ObservedSession(difficulty='NORMAL') as game:
            prep = self.enter_prep(game, 'band_transfer')
            decision = build_decision(prep)
            observation, features = tensorize(decision)
            commands = [(action, tuple(features[index].tolist())) for index, action in enumerate(decision.actions)
                        if action['type'] == 'command']
            self.assertEqual([action['target'] for action, _ in commands], [{'slot': 0}, {'slot': 1}, {'slot': 2}])
            self.assertEqual(len({feature for _, feature in commands}), 3)
            self.assert_distinct_command_logits(decision, observation, features, 3)
            reply = game.act(commands[1][0])
            self.assertTrue(reply['accepted'], reply['result'])

    @unittest.skipUnless(find_spec('torch'), 'PyTorch required by the RL environment')
    def test_rl_encodes_native_dance_tile_axes_separately(self):
        from experiments.rl.common import build_decision, tensorize

        with ObservedSession(difficulty='NORMAL') as game:
            prep = self.enter_prep(game, 'band_dance')
            decision = build_decision(prep)
            observation, features = tensorize(decision)
            commands = {(action['target']['row'], action['target']['col']): (action, features[index])
                        for index, action in enumerate(decision.actions) if action['type'] == 'command'}
            self.assertEqual(len(commands), 18)
            _, origin = commands[9, 3]
            _, next_row = commands[10, 3]
            action, next_col = commands[9, 4]
            row_fields = (origin[:32] != next_row[:32]).nonzero().flatten().tolist()
            col_fields = (origin[:32] != next_col[:32]).nonzero().flatten().tolist()
            self.assertEqual((len(row_fields), len(col_fields)), (1, 1))
            self.assertNotEqual(row_fields, col_fields)
            self.assertEqual(len({tuple(feature.tolist()) for _, feature in commands.values()}), 18)
            self.assert_distinct_command_logits(decision, observation, features, 18)
            reply = game.act(action)
            self.assertTrue(reply['accepted'], reply['result'])
            self.assertEqual(reply['state']['own']['command']['usesLeft'], 0)

    @unittest.skipUnless(find_spec('torch'), 'PyTorch required by the RL environment')
    def test_rl_chess_command_target_uses_visible_piece_coordinates(self):
        from experiments.rl.common import build_decision, tensorize

        with ObservedSession(difficulty='NORMAL') as game:
            self.enter_prep(game, 'band_survive')
            purchase = game.act({'type': 'buy', 'slot': 0})
            self.assertTrue(purchase['accepted'], purchase['result'])
            piece = next(piece for piece in purchase['state']['own']['hand'] if piece)
            position, = game.lookup({'kind': 'chess', 'id': piece['id']})['entries']
            tile = next(cell for cell in purchase['state']['own']['deployment']['cells']
                        if cell['kind'] == position['position'].lower())
            destination = {'area': 'board', 'row': tile['row'], 'col': tile['col']}
            move = game.act({'type': 'move', 'uid': piece['uid'], 'to': destination})
            self.assertTrue(move['accepted'], move['result'])
            decision = build_decision(move['state'])
            _, features = tensorize(decision)
            target, = [index for index, action in enumerate(decision.actions) if action['type'] == 'command'
                       and action['target'] == {'uid': piece['uid']}]
            self.assertAlmostEqual(float(features[target, 30]), math.tanh(tile['row'] / 20))
            self.assertAlmostEqual(float(features[target, 31]), math.tanh(tile['col'] / 10))
