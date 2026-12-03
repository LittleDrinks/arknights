import importlib.util
from pathlib import Path
import tempfile
import unittest

import torch

from experiments.rl_v2.features import FeatureEncoder
from experiments.rl_v2.model import EntityTransformer
from experiments.rl_v2.policy import PortablePolicy, export_policy, save_checkpoint


class IntentGame:
    def __init__(self):
        self.decisions = 0

    def observe(self):
        return {"round": 3, "phase": "PREP", "can_act": True, "terminal": False,
                "candidates": [{"type": "ready"}]}

    def act(self, intent, *, prediction):
        if intent != {"type": "ready"} or not 0 <= prediction["passed"] <= 1:
            raise AssertionError((intent, prediction))
        self.decisions += 1
        return {"accepted": True, "state": {"round": 3, "terminal": True,
                                            "outcome": {"team": {"victory": True}}}}

    def wait(self):
        raise AssertionError("Unexpected wait")

    def lookup(self, query):
        return {"entries": []}


class NativeGame(IntentGame):
    def observe(self):
        self.reads = getattr(self, "reads", 0) + 1
        state = super().observe()
        del state["candidates"]
        state["actions"] = [{"type": "ready", "targets": {"ready": [True]}}]
        return state

    def act(self, intent):
        return super().act(intent, prediction={"passed": 0.5})


class ExportProtocolTest(unittest.TestCase):
    def test_exported_play_dispatches_same_native_and_intent_contracts(self):
        with tempfile.TemporaryDirectory() as directory:
            checkpoint = Path(directory) / "checkpoint.pt"
            save_checkpoint(checkpoint, EntityTransformer(), FeatureEncoder())
            entry = export_policy(Path(directory) / "export", checkpoint)
            spec = importlib.util.spec_from_file_location("protocol_export_probe", entry)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            native = NativeGame()
            for game in (native, IntentGame()):
                self.assertEqual(module.play(game), {"team": {"victory": True}})
                self.assertEqual(game.decisions, 1)
            self.assertEqual(native.reads, 1)

    def test_failure_diagnostics_preserve_reason_round_and_count(self):
        for failure in ("no_candidates", "action_budget"):
            with self.subTest(failure=failure):
                opening = {"round": 7, "terminal": True, "failure": failure, "decision_count": 15}
                policy = PortablePolicy(EntityTransformer(), FeatureEncoder())
                with self.assertRaisesRegex(RuntimeError, f"{failure}.*round=7.*actions=15"):
                    policy.play_session(IntentGame(), initial_state=opening)

    def test_hidden_intent_and_lookup_records_leave_model_input_identical(self):
        class RedactedIntentGame(IntentGame):
            def __init__(self, text):
                super().__init__()
                self.text = text

            def observe(self):
                state = super().observe()
                state["version"] = "act3autochess@V3_1"
                state["own"] = {
                    "effects": [{"hidden": True, "desc": self.text}],
                    "shop": {"slots": [{"kind": "chess", "id": "unit-a"}]},
                }
                state["candidates"].append({"type": "freeze", "visible": False})
                return state

            def lookup(self, query):
                return {"hidden": True, "entries": [{"id": "unit-a", "desc": self.text}]}

        model = EntityTransformer().eval()
        seen = []
        with model.register_forward_pre_hook(lambda _model, args: seen.append(args[0][0])):
            for text in ("攻击", "治疗"):
                policy = PortablePolicy(model, FeatureEncoder())
                self.assertEqual(policy.play(RedactedIntentGame(text)), {"team": {"victory": True}})
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0], seen[1])
