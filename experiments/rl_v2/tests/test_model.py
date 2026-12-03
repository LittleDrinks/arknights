"""Independent probability and entity policy probes."""
import math
import unittest

import torch

from experiments.rl_v2.model import joint_log_probs


class DistributionProbe(unittest.TestCase):
    def test_two_operations_with_one_and_three_legal_targets(self):
        operation = torch.tensor([0., math.log(2.), 100.], requires_grad=True)
        targets = torch.tensor([math.log(20.), 0., math.log(2.), math.log(3.), 100., 100.],
                               requires_grad=True)
        groups = (0, 1, 1, 1, 1, 2)
        valid = (True, True, True, True, False, False)
        actual = joint_log_probs(operation, targets, groups, valid)
        expected = torch.tensor([1/3, 1/9, 2/9, 1/3])
        torch.testing.assert_close(actual[:4].exp(), expected, atol=1e-7, rtol=0)
        torch.testing.assert_close(actual[:4], expected.log(), atol=1e-6, rtol=0)
        self.assertTrue(torch.isneginf(actual[4:]).all())
        (-actual[2]).backward()
        self.assertEqual(operation.grad[2].item(), 0.)
        self.assertEqual(targets.grad[4:].tolist(), [0., 0.])
        with torch.no_grad():
            operation.sub_(0.1 * operation.grad)
            targets.sub_(0.1 * targets.grad)
            after = joint_log_probs(operation, targets, groups, valid)
        self.assertGreater(after[2].item(), actual[2].item())


class EntityProbe(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        torch.set_num_threads(1)

    def test_cross_version_checkpoint_and_entity_permutation(self):
        from dataclasses import replace
        from experiments.rl_v2.features import FeatureEncoder
        from experiments.rl_v2.model import EntityTransformer

        torch.manual_seed(74)
        encoder = FeatureEncoder()
        model = EntityTransformer().eval()
        new_version = EntityTransformer().eval()
        load = new_version.load_state_dict(model.state_dict(), strict=True)
        self.assertEqual((load.missing_keys, load.unexpected_keys), ([], []))
        intents = [{'type': 'buy', 'source': {'area': 'shop', 'idx': idx}} for idx in range(2)]
        old = {
            'version': 'act2autochess', 'round': 2, 'phase': 'PREP', 'candidates': intents,
            'own': {'funds': 9, 'shop': {'level': 3, 'slots': [
                {'id': 'old-alpha', 'kind': 'chess', 'price': 2, 'desc': '阻挡并治疗友军'},
                {'id': 'old-beta', 'kind': 'chess', 'price': 3, 'desc': '造成远程法术伤害'},
            ]}},
        }
        state = {**old, 'version': 'act3autochess@V3_1',
                 'own': {'funds': 9, 'shop': {'level': 3, 'slots': [
                     {**entry, 'id': entry['id'].replace('old', 'new')}
                     for entry in reversed(old['own']['shop']['slots'])
                 ]}}}
        sample = encoder.encode(state)
        perm = list(reversed(range(len(sample.entities))))
        shuffled = replace(
            sample, entities=tuple(sample.entities[i] for i in perm),
            entity_ids=tuple(sample.entity_ids[i] for i in perm),
            pointers=tuple(tuple(perm.index(i) if i >= 0 else -1 for i in refs)
                           for refs in sample.pointers),
        )
        with torch.inference_mode():
            expected = model([encoder.encode(old)]).log_probs[0].exp()
            actual = new_version([shuffled]).log_probs[0].exp().flip(0)
        error = (expected - actual).abs().max().item()
        print(f'probe 1 aligned probability max error={error:.3g}')
        self.assertLess(error, 1e-5)
        self.assertEqual([row['balance'] for row in sample.consequences], [6, 7])
        state['own']['shop']['slots'][0]['price'] = 5
        repriced = encoder.encode(state)
        self.assertEqual([row['balance'] for row in repriced.consequences], [4, 7])
        self.assertNotEqual(repriced.candidates, sample.candidates)

    def test_history_disambiguates_domains_without_future_information(self):
        from experiments.rl_v2.features import FeatureEncoder
        from experiments.rl_v2.model import EntityTransformer

        torch.manual_seed(603)
        model = EntityTransformer()
        optimizer = torch.optim.Adam(model.parameters(), lr=.003)
        encoder = FeatureEncoder()

        def fixture(acted, observation):
            past = {'round': 3, 'lp_loss': 1 + 6 * acted, 'passed': acted == 0,
                    'prediction': 3, 'lp_after': 12 - 6 * acted}
            return {
                'version': 'act2autochess' if observation % 2 == 0 else 'act3autochess@V3_1',
                'phase': 'PREP', 'round': 4, 'own': {'lp': 8, 'funds': 7},
                'history': [past],
                'candidates': [{'type': 'buy'}, {'type': 'levelUp'}],
            }

        training = [encoder.encode(fixture(index % 2, index // 2)) for index in range(8)]
        labels = torch.tensor([index % 2 for index in range(8)])
        for _ in range(24):
            output = model(training)
            objective = -torch.stack(output.log_probs)[torch.arange(8), labels].mean()
            optimizer.zero_grad()
            objective.backward()
            optimizer.step()

        validation = [fixture(index % 2, index // 2 + 37) for index in range(16)]
        labels = torch.tensor([index % 2 for index in range(16)])
        scores = {}
        model.eval()
        with torch.inference_mode():
            for mode in ('true', 'none', 'shuffled'):
                samples = [
                    encoder.encode(state, history_mode=mode,
                                   shuffled_history=validation[(index // 2) % 2]['history'])
                    for index, state in enumerate(validation)
                ]
                actions = torch.stack(model(samples).log_probs).argmax(dim=1)
                scores[mode] = (actions == labels).float().mean().item()
            state = validation[0]
            baseline = model([encoder.encode(state)]).logits[0]
            future = {**state, 'history': [*state['history'], {'round': 5, 'lp_loss': 999,
                                                             'passed': False}]}
            revised = model([encoder.encode(future)]).logits[0]
            torch.testing.assert_close(baseline, revised, rtol=0, atol=0)
        print(f'probe 4 history accuracies={scores} future-change=0')
        self.assertGreaterEqual(scores['true'], .9)
        self.assertAlmostEqual(scores['none'], .5, delta=.05)
        self.assertAlmostEqual(scores['shuffled'], .5, delta=.05)


class PrefixProbe(unittest.TestCase):
    def test_joint_probability_entropy_and_masked_prefix_gradients(self):
        from experiments.rl_v2.model import hierarchical_log_probs

        operations = torch.tensor([0., 8.], requires_grad=True)
        scores = torch.zeros((6, 4), requires_grad=True)
        paths = ((0, 0, 0, 0, 0), (0, 1, 1, 1, 1), (0, 1, 2, 2, 2),
                 (0, 1, 3, 3, 3), (0, 1, 4, 4, 4), (1, 2, 5, 5, 5))
        mask = (True, True, True, True, False, False)
        joint, entropy = hierarchical_log_probs(operations, scores, paths, mask)
        oracle = torch.tensor([.5, 1/6, 1/6, 1/6])
        torch.testing.assert_close(joint[:4].exp(), oracle, rtol=0, atol=1e-6)
        torch.testing.assert_close(entropy, -(oracle * oracle.log()).sum(), rtol=0, atol=1e-6)
        self.assertTrue(torch.isneginf(joint[4:]).all())
        (-joint[2] - .01 * entropy).backward()
        self.assertEqual(scores.grad[4:].tolist(), [[0.]*4, [0.]*4])
        self.assertEqual(operations.grad[1].item(), 0.)
        self.assertTrue(torch.isfinite(scores.grad).all())

    def test_empty_distribution(self):
        from experiments.rl_v2.model import hierarchical_log_probs

        joint, entropy = hierarchical_log_probs(torch.zeros(2), torch.empty((0, 4)), [])
        self.assertEqual(len(joint), 0)
        self.assertEqual(entropy.item(), 0.)
