import math
import unittest

import torch

from experiments.rl_v2.awr_align import clipped_weights, joint_kl


class AlignmentMathTest(unittest.TestCase):
    def test_clipped_exponential_and_exact_joint_kl(self):
        values = torch.tensor([-math.log(2), 0, math.log(4), 10000.0], dtype=torch.float64)
        torch.testing.assert_close(
            clipped_weights(values, beta=1.0),
            torch.tensor([0.5, 1.0, 4.0, 5.0], dtype=torch.float64),
        )
        reference = torch.tensor([0.5, 0.125, 0.375, 0.0], dtype=torch.float64)
        aligned = torch.tensor([0.25, 0.25, 0.5, 0.0], dtype=torch.float64)
        expected = 0.375 * math.log(1.5)
        self.assertAlmostEqual(joint_kl(reference.log(), aligned.log()).item(), expected, places=12)
        self.assertEqual(joint_kl(reference.log(), reference.log()).item(), 0)


class FrozenAlignmentProbe(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.threads = torch.get_num_threads()
        torch.set_num_threads(1)

    @classmethod
    def tearDownClass(cls):
        torch.set_num_threads(cls.threads)

    def sample(self, encoder, *, loss=0, alternate=False, different_operations=False):
        state = {
            "version": "act3autochess@V3_1", "phase": "PREP", "round": 4,
            "own": {"funds": 8, "lp": 17, "shop": {"slots": [
                {"id": "occasional" if alternate else "covered", "kind": "chess", "price": 3},
                {"id": "unmapped", "kind": "chess", "price": 3},
            ]}},
            "public": {},
            "history": [{"round": 3, "lp_before": 17 + loss, "lp_after": 17,
                         "lp_loss": loss, "passed": loss == 0, "prediction": 0}],
            "candidates": [
                {"type": "buy", "source": {"area": "shop", "idx": 0}},
                {"type": "buy", "source": {"area": "shop", "idx": 1}},
            ],
        }
        if different_operations:
            state["candidates"][1] = {"type": "ready", "ready": True}
        return encoder.encode(state)

    def test_zero_residual_reference_coverage_gradient_and_rollback(self):
        from experiments.rl_v2.awr_align import AlignmentStep, align
        from experiments.rl_v2.features import FeatureEncoder
        from experiments.rl_v2.model import EntityTransformer

        torch.manual_seed(45)
        model = EntityTransformer().eval()
        initial = {name: weight.clone() for name, weight in model.state_dict().items()}
        encoder = FeatureEncoder(id_map={
            ("act3autochess@V3_1", "chess", "covered"): 1,
            ("act3autochess@V3_1", "chess", "occasional"): 2,
        })
        covered = self.sample(encoder)
        occasional = self.sample(encoder, alternate=True)
        neutral = self.sample(FeatureEncoder())
        with torch.no_grad():
            baseline = model([neutral]).log_probs[0]
            model.use_lora = True
            enabled = model([covered]).log_probs[0]
            model.use_lora = False
        initial_kl = joint_kl(baseline, enabled).item()
        self.assertLess(initial_kl, 1e-6)
        episodes = [
            [AlignmentStep(occasional if episode == 0 else covered, 0, 4, 3.0)]
            for episode in range(10)
        ]
        baseline_probability = baseline[0].exp().item()
        reports = align(model, episodes, stages=("ids", "lora"), steps=2, lr=.003)
        probability = model([covered]).log_probs[0][0].exp().item()
        self.assertGreater(probability, baseline_probability)
        self.assertGreaterEqual(reports[0].updates, 1)
        self.assertEqual(reports[1].stage, "lora")
        self.assertGreaterEqual(reports[1].updates, 1)
        self.assertTrue(model.use_lora)
        after = model.state_dict()
        for name in initial:
            if name == "id_delta.weight":
                self.assertFalse(torch.equal(initial[name][1], after[name][1]))
                self.assertTrue(torch.equal(initial[name][2:], after[name][2:]))
                self.assertTrue(torch.equal(initial[name][0], after[name][0]))
            elif not name.startswith(("lora_", "lora_enabled")):
                self.assertTrue(torch.equal(initial[name], after[name]), name)
        self.assertLessEqual(reports[-1].kl, .02)

        model.load_state_dict(initial, strict=True)
        model.use_lora = False
        different_operations = self.sample(encoder, different_operations=True)
        stress = [[AlignmentStep(different_operations, 0, 4, 3.0)] for _ in range(10)]
        rejected = align(model, stress, stages=("lora",), steps=1, lr=30)
        self.assertEqual(rejected[0].updates, 0)
        self.assertGreater(rejected[0].rejected_kl, .02)
        self.assertFalse(model.use_lora)
        for name, weight in model.state_dict().items():
            self.assertTrue(torch.equal(initial[name], weight), name)
        print(f"probe ⑤ initial KL={initial_kl:.6g}, favorable p={baseline_probability:.5f}→{probability:.5f}, "
              f"accepted KL={reports[-1].kl:.6g}, rejected KL={rejected[0].rejected_kl:.6g}")

    def test_public_history_calibration_loses_gain_when_outcomes_are_shuffled(self):
        from copy import deepcopy

        from experiments.rl_v2.awr_align import AlignmentStep, align
        from experiments.rl_v2.features import FeatureEncoder
        from experiments.rl_v2.model import EntityTransformer

        torch.manual_seed(73)
        foundation = EntityTransformer().eval()
        encoder = FeatureEncoder()
        domains = [self.sample(encoder, loss=previous) for previous in (0, 16)]
        labels = torch.tensor([1., 0.])

        def brier(model):
            with torch.no_grad():
                errors = model(domains).aux[:, 1].sigmoid() - labels
                return errors.square().mean().item()

        def episodes(shuffled):
            samples = []
            for episode in range(12):
                domain = episode % 2
                label = domain if not shuffled else episode // 2 % 2
                samples.append([AlignmentStep(domains[domain], 0, 4, 0., float(label), label == 0)])
            return samples

        baseline = brier(foundation)
        aligned = deepcopy(foundation)
        scrambled = deepcopy(foundation)
        fit = align(aligned, episodes(False), stages=("heads",), steps=128, lr=.024)
        permuted = align(scrambled, episodes(True), stages=("heads",), steps=128, lr=.024)
        self.assertAlmostEqual(fit[0].kl, 0, places=8)
        self.assertAlmostEqual(permuted[0].kl, 0, places=8)
        calibrated, shuffled = brier(aligned), brier(scrambled)
        self.assertLess(calibrated, min(baseline - .05, .12))
        self.assertGreater(shuffled, .17)
        self.assertGreater(shuffled - calibrated, .1)
        for name, original in foundation.state_dict().items():
            if not name.startswith(("value_head.", "aux_head.")):
                self.assertTrue(torch.equal(original, aligned.state_dict()[name]), name)
        print(f"probe ⑤ pass Brier baseline={baseline:.5f}, calibrated={calibrated:.5f}, shuffled={shuffled:.5f}")


class FeedbackKLTest(unittest.TestCase):
    def test_head_update_with_zero_open_loop_kl_rolls_back_on_feedback(self):
        from types import SimpleNamespace

        from experiments.rl_v2.awr_align import AlignmentStep, align
        from experiments.rl_v2.policy import PortablePolicy

        class HistoryEncoder:
            def encode(self, state, *_args, **_kwargs):
                if not state["history"]:
                    return 0.0
                return 12.0 * (state["history"][0]["prediction"]["passed"] - 0.5)

        class TwoRoundModel(torch.nn.Module):
            def __init__(self):
                super().__init__()
                self.value_head = torch.nn.Linear(1, 1, bias=False)
                self.aux_head = torch.nn.Linear(1, 2, bias=False)
                torch.nn.init.zeros_(self.value_head.weight)
                torch.nn.init.zeros_(self.aux_head.weight)
                self.use_lora = False

            def forward(self, samples):
                ones = self.value_head.weight.new_ones((len(samples), 1))
                return SimpleNamespace(
                    values=self.value_head(ones).squeeze(1),
                    aux=self.aux_head(ones),
                    log_probs=[ones.new_tensor([0., value]).log_softmax(0) for value in samples],
                )

        model = TwoRoundModel()
        policy = PortablePolicy(model, HistoryEncoder())
        earlier = {"round": 1, "history": []}
        later = {"round": 2, "history": [{"round": 1, "prediction": {"passed": 0.5}}]}
        episodes = [[AlignmentStep(0., 0, 1, 0., passed=True, state=earlier),
                     AlignmentStep(0., 0, 2, 0., passed=True, state=later)] for _ in range(10)]
        before = {key: value.clone() for key, value in model.state_dict().items()}
        checked = align(model, episodes, policy=policy, stages=("heads",), steps=1, lr=1.0)[0]
        self.assertEqual(checked.updates, 0)
        # Adam's first aux pass-logit step is 1. The second round's Bernoulli
        # policy changes by logit 12 * (sigmoid(1) - .5), weighted by one half.
        shift = 12.0 * (1.0 / (1.0 + math.exp(-1.0)) - .5)
        expected = math.log(math.cosh(shift / 2.0)) / 2.0
        self.assertAlmostEqual(checked.rejected_kl, expected, places=6)
        self.assertGreater(checked.rejected_kl, .02)
        for key, value in model.state_dict().items():
            self.assertTrue(torch.equal(value, before[key]))
        self.assertEqual(later["history"][0]["prediction"], {"passed": 0.5})
        self.assertFalse(model.use_lora)
        print(f"feedback KL rejected={checked.rejected_kl:.6f} nats")

    def test_checkpoint_remap_kl_uses_original_source_encoder(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from experiments.rl_v2.awr_align import align_checkpoint
        from experiments.rl_v2.features import ALIGNMENT_ID_START, FeatureEncoder
        from experiments.rl_v2.model import EntityTransformer
        from experiments.rl_v2.policy import load_checkpoint, save_checkpoint

        version = "act3autochess@V3_1"
        identity = (version, "chess", "recast")
        state = {
            "version": version, "round": 1, "phase": "PREP",
            "own": {"shop": {"slots": [{"kind": "chess", "id": "recast", "price": 3}]}},
            "candidates": [{"type": "buy", "source": {"area": "shop", "idx": 0}}, {"type": "ready"}],
        }
        encoder = FeatureEncoder()
        encoder.catalog[identity] = {"id": "recast", "desc": "受到指挥"}, "public"
        original = encoder.encode(state)
        old_slot = next(slot for slot in original.entity_ids if slot)
        self.assertLess(old_slot, ALIGNMENT_ID_START)
        moved = FeatureEncoder(id_map={identity: ALIGNMENT_ID_START})
        moved.catalog.update(encoder.catalog)
        remapped = moved.encode(state)
        torch.set_num_threads(1)
        torch.manual_seed(13)
        model = EntityTransformer()
        with torch.no_grad():
            model.id_delta.weight[old_slot].normal_(0, 5.)
        model.id_delta.weight.requires_grad_(False)
        opt = torch.optim.Adam(model.parameters(), lr=.01)
        for _ in range(20):
            rows = model([original, remapped]).log_probs
            loss = -(rows[0][0] + rows[1][1])
            opt.zero_grad()
            loss.backward()
            opt.step()
        with torch.no_grad():
            bad_kl = joint_kl(*model([original, remapped]).log_probs).item()
        self.assertGreater(bad_kl, .02)
        with TemporaryDirectory() as directory:
            source, target = Path(directory) / "source.pt", Path(directory) / "target.pt"
            save_checkpoint(source, model, encoder)
            episodes = [[{"state": state, "action": 0, "return_": 1.}] for _ in range(10)]
            reports = align_checkpoint(source, target, episodes, new_ids=[identity],
                                       stages=("ids",), lr=1e-6, steps=1)
            self.assertAlmostEqual(reports[0].rejected_kl, bad_kl, places=4)
            before, after = load_checkpoint(source), load_checkpoint(target)
            self.assertEqual(before.encoder.id_map, after.encoder.id_map)
            with torch.no_grad():
                torch.testing.assert_close(before.forward(state, None).log_probs[0],
                                           after.forward(state, None).log_probs[0], atol=0, rtol=0)
