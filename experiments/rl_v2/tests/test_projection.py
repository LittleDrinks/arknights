import unittest

from experiments.rl_v2.projection import fingerprint, project_state


class VisibleProjectionTest(unittest.TestCase):
    def test_slots_and_nested_allowlist(self):
        raw = {
            "phase": "PREP", "round": 1, "clock": {"now": 400},
            "futureShops": ["secret"], "own": {
                "hand": [None, {"visibility": "unknown", "uid": 17},
                         {"uid": 23, "id": "operator", "kind": "chess",
                          "items": [{"uid": 51, "id": "item", "params": {"damage": 3}}]}],
                "commandDraft": {"id": "opaque", "cards": [{"effectId": "effect", "choiceId": 9}]},
            },
            "public": {"deadline": 1000, "setupRevision": 6,
                       "players": [{"seat": 1, "lp": 11, "funds": 90, "hand": [None]}]},
            "outcome": {"summary": {"players": [{"funds": 90}]}},
        }
        state = project_state(raw)
        self.assertEqual(state["own"]["hand"], [
            None, {"visibility": "unknown"},
            {"id": "operator", "kind": "chess", "items": [{"id": "item"}]},
        ])
        self.assertEqual(state["own"]["commandDraft"], {"cards": [{"effectId": "effect"}]})
        self.assertNotIn("shop", state["own"])
        self.assertEqual(state["public"], {"players": [{"seat": 1, "lp": 11}]})
        self.assertNotIn("clock", state)
        self.assertNotIn("futureShops", state)
        self.assertNotIn("summary", state["outcome"])

    def test_fingerprint_ignores_transport_and_order_only_where_unordered(self):
        first = {
            "phase": "PREP", "round": 3,
            "clock": {"now": 1},
            "own": {"funds": 7, "shop": {"refreshSeq": 1}, "hand": [{"id": "a"}, None],
                    "board": [{"row": 9, "col": 4, "id": "a", "uid": 200},
                              {"row": 9, "col": 5, "id": "b", "uid": 201}]},
        }
        second = {
            "phase": "PREP", "round": 3,
            "clock": {"now": 99},
            "own": {"funds": 7, "shop": {"refreshSeq": 208}, "hand": [{"id": "a"}, None],
                    "board": [{"row": 9, "col": 5, "id": "b", "uid": 900},
                              {"row": 9, "col": 4, "id": "a", "uid": 901}]},
        }
        self.assertEqual(fingerprint(first), fingerprint(second))
        second["own"]["hand"].reverse()
        self.assertNotEqual(fingerprint(first), fingerprint(second))


class TinyGame:
    """Native-wire stand-in with configurable readout cadence."""

    def __init__(self, chunks=2):
        self.chunks = chunks
        self.time = 0
        self.own = {"lp": 12, "funds": 5, "board": [],
                    "hand": [{"kind": "chess", "id": "a", "uid": 999}, None],
                    "shop": {"slots": [{"kind": "chess", "id": "b", "price": 6}]}}
        self.phase = "PREP"
        self.round = 1
        self.actions = []

    def observe(self):
        import copy
        return copy.deepcopy({
            "phase": self.phase, "round": self.round, "terminal": self.phase == "RESULT",
            "can_act": self.phase == "PREP",
            "clock": {"now": self.time},
            "own": self.own, "public": {},
            "actions": [
                {"type": "move", "targets": {"uid": [999], "hand": [0, 1], "dir": ["RIGHT"]}},
                {"type": "ready", "targets": {"ready": [False, True]}},
                {"type": "freeze", "targets": {}},
            ] if self.phase == "PREP" else [],
        })

    def wait(self):
        self.time += 1
        if self.chunks == self.time:
            self.own["lp"] -= 2
            self.round, self.phase = 2, "PREP"
        return self.observe()

    def act(self, action):
        self.actions.append(action)
        kind = action["type"]
        if kind == "freeze":
            self.time += 1
            return {"accepted": False, "state": self.observe(), "result": {"error": "BAD_TARGET"}}
        if kind == "move":
            self.own["hand"].reverse()
        else:
            self.phase = "COMBAT"
        return {"accepted": True, "state": self.observe(), "result": {"ok": True}}

    def lookup(self, query):
        return {"version": "test", "source": "published", "entries": [], "clock": 17}


class DecisionSessionTest(unittest.TestCase):
    def test_forced_waits_emit_one_transition_and_settlement(self):
        from experiments.rl_v2.projection import StrongholdSession

        histories = []
        for chunks in [1, 4, 21]:
            game = TinyGame(chunks)
            session = StrongholdSession(game)
            session.observe()
            next_state = session.act({"type": "ready"}, prediction=1.5)["state"]
            self.assertEqual(game.time, chunks)
            self.assertEqual(game.actions, [{"type": "ready"}])
            self.assertEqual(next_state["round"], 2)
            self.assertTrue(next_state["can_act"])
            histories.append(next_state["history"])
        self.assertEqual(histories, [[{
            "round": 1, "lp_before": 12, "lp_after": 10, "lp_loss": 2,
            "passed": False, "prediction": 1.5, "boss_damage_ratio": None, "completed": True,
            "participated": True, "learner_alive": None, "team_passed": None,
        }]] * 3)

    def test_rejection_and_reversal_are_masked(self):
        from experiments.rl_v2.projection import StrongholdSession, slot

        game = TinyGame()
        session = StrongholdSession(game)
        frozen = session.act({"type": "freeze"})
        self.assertFalse(frozen["accepted"])
        self.assertNotIn({"type": "freeze"}, frozen["state"]["candidates"])
        move = {"type": "move", "source": slot("hand", 0), "to": slot("hand", 1)}
        reverse = {"type": "move", "source": slot("hand", 1), "to": slot("hand", 0)}
        self.assertIn(reverse, session.act(move)["state"]["candidates"])
        self.assertEqual(game.actions[-1], {"type": "move", "uid": 999, "to": slot("hand", 1)})
        state = session.act(reverse)["state"]
        self.assertNotIn(move, state["candidates"])
        self.assertNotIn({"type": "freeze"}, state["candidates"])

    def test_exhausted_actions_are_policy_failure(self):
        from experiments.rl_v2.projection import StrongholdSession

        game = TinyGame()
        session = StrongholdSession(game, max_actions=1)
        state = session.act({"type": "freeze"})["state"]
        self.assertTrue(state["terminal"])
        self.assertEqual(state["failure"], "action_budget")
        self.assertEqual(state["decision_count"], 1)
        self.assertEqual(state["candidates"], [])

    def test_native_command_and_equipment_bindings_use_visible_positions(self):
        from experiments.rl_v2.projection import StrongholdSession, board, slot

        class CommandGame(TinyGame):
            def observe(self):
                state = super().observe()
                state["own"]["board"] = [
                    {"uid": 31, "row": 9, "col": 4, "kind": "chess", "equipCapacity": 2, "items": [
                        {"uid": 101, "id": "equipped-1"},
                        {"uid": 102, "id": "equipped-2"},
                    ]},
                ]
                state["own"]["temp"] = [{"uid": 501, "kind": "item", "id": "new"}]
                state["own"]["commandDraft"] = {"id": "command-draft", "cards": [{"cost": 2}]}
                targets = [{}, {"uid": 31}, {"slot": 4}, {"row": 11, "col": 5}]
                state["own"]["command"] = {"effectId": "order", "targets": targets}
                state["actions"] += [
                    {"type": "command", "targets": {"effectId": ["order"], "target": targets}},
                    {"type": "commandChoice", "targets": {"choiceId": ["command-draft"], "idx": [0]}},
                    {"type": "equip", "targets": {"itemUid": [501], "targetUid": [31],
                                                  "replaceUid": [101, 102]}},
                ]
                return state

            def act(self, action):
                self.actions.append(action)
                return {"accepted": True, "state": self.observe()}

        game = CommandGame()
        session = StrongholdSession(game)
        state = session.observe()
        self.assertEqual(state["own"]["command"]["targets"], [
            {"area": "none"}, board(9, 4), slot("shop", 4), board(11, 5),
        ])
        for projected, native in zip(state["own"]["command"]["targets"], [
            {}, {"uid": 31}, {"slot": 4}, {"row": 11, "col": 5},
        ]):
            self.assertTrue(session.act({"type": "command", "effectId": "order",
                                         "target": projected})["accepted"])
            self.assertEqual(game.actions[-1], {"type": "command", "effectId": "order", "target": native})
        session.act({"type": "commandChoice", "idx": 0})
        self.assertEqual(game.actions[-1], {"type": "commandChoice", "idx": 0,
                                           "choiceId": "command-draft"})
        target = board(9, 4)
        session.act({"type": "equip", "source": slot("temp", 0), "target": target,
                     "replace": {"area": "equipment", "owner": target, "slot": 1}})
        self.assertEqual(game.actions[-1], {"type": "equip", "itemUid": 501,
                                           "targetUid": 31, "replaceUid": 102})

    def test_r15_defeat_uses_hidden_clear_flag_and_observed_boss_hp(self):
        from experiments.rl_v2.projection import StrongholdSession

        class HiddenGame(TinyGame):
            def __init__(self):
                super().__init__()
                self.round = 15

            def observe(self):
                state = super().observe()
                if self.phase == "COMBAT":
                    state["phase"] = "HIDDEN_CORE"
                state["public"].update(hiddenRound=15, teamLp=max(0, 4 - self.time * 4),
                                       bossHp={"hp": 100 - self.time * 63, "max": 100})
                if self.phase == "RESULT":
                    state["outcome"] = {"team": {"victory": True, "hiddenCleared": False,
                                                 "hiddenReached": True}}
                return state

            def wait(self):
                self.time += 1
                self.phase = "RESULT"
                return self.observe()

        player = StrongholdSession(HiddenGame())
        state = player.act({"type": "ready"}, prediction={"lp_loss": 1.5, "passed": 0.6})["state"]
        self.assertTrue(state["terminal"])
        self.assertTrue(state["r15_entered"])
        self.assertEqual(state["history"], [{
            "round": 15, "lp_before": 4, "lp_after": 0, "lp_loss": 4,
            "passed": False, "prediction": {"lp_loss": 1.5, "passed": 0.6},
            "boss_damage_ratio": 0.63, "completed": True,
            "participated": True, "learner_alive": None, "team_passed": False,
        }])


class HiddenObservationTest(unittest.TestCase):
    def test_hidden_data_cannot_change_policy_input_or_candidate_support(self):
        import torch
        from experiments.rl_v2.features import FeatureEncoder
        from experiments.rl_v2.model import EntityTransformer
        from experiments.rl_v2.projection import StrongholdSession

        class HiddenData(TinyGame):
            def __init__(self, content):
                super().__init__()
                self.content = content

            def observe(self):
                state = super().observe()
                state["own"]["effects"] = [
                    {flag: marker, "id": self.content, "desc": self.content}
                    for flag, marker in (("visible", False), ("hidden", True), ("isHidden", True))
                ]
                state["own"]["diy"] = {self.content: {"charId": self.content}}
                state["own"]["hand"][0].update(visible=False, id=self.content, uid=999)
                return state

        a, b = (StrongholdSession(HiddenData(text)) for text in ("攻击", "治疗"))
        first, second = a.observe(), b.observe()
        self.assertEqual(first, second)
        self.assertEqual(first["own"]["diyOptions"], [])
        self.assertFalse(any(intent["type"] == "move" for intent in first["candidates"]))
        samples = [FeatureEncoder().encode(first, a.lookup),
                   FeatureEncoder().encode(second, b.lookup)]
        self.assertEqual(*samples)
        with torch.inference_mode():
            scores = EntityTransformer().eval()(samples).log_probs
        torch.testing.assert_close(scores[0], scores[1], rtol=0, atol=0)

    def test_diy_offers_exactly_the_484_legal_subsets(self):
        from experiments.rl_v2.projection import StrongholdSession

        class Draft(TinyGame):
            def observe(self):
                state = super().observe()
                state["phase"] = "CUSTOM_CHECK"
                roster = {f"chess_char_{tier}_diy{i}_a": {"charId": f"op{i}"}
                          for tier in (5, 6) for i in range(1, 7)}
                state["own"]["diy"] = roster
                state["actions"] = [{"type": "diyBring", "targets": {
                    "slots": list(roster), "limits": {"5": 2, "6": 2},
                }}]
                return state

        expected = {tuple(i for i in range(12) if mask >> i & 1)
                    for mask in range(1 << 12)
                    if (mask & 63).bit_count() <= 2 and (mask >> 6).bit_count() <= 2}
        result = StrongholdSession(Draft()).observe()["candidates"]
        self.assertEqual(len(result), 484)
        self.assertEqual({tuple(action["slots"]) for action in result}, expected)

    def test_timed_wait_does_not_mask_same_board_or_hide_changed_support(self):
        from experiments.rl_v2.projection import StrongholdSession

        class Timed(TinyGame):
            def observe(self):
                state = super().observe()
                state["public"]["deadline"] = 20
                state["actions"] = [
                    {"type": "freeze"} if self.time < 2 else {"type": "refresh"}
                ]
                return state

            def wait(self):
                self.time += 1
                return self.observe()

        session = StrongholdSession(Timed())
        first = session.observe()
        wait = {"type": "wait"}
        self.assertIn(wait, first["candidates"])
        second = session.act(wait)["state"]
        self.assertIn(wait, second["candidates"])
        self.assertEqual(fingerprint(first), fingerprint(second))
        third = session.act(wait)["state"]
        self.assertNotEqual(fingerprint(second), fingerprint(third))
        self.assertIn({"type": "refresh"}, third["candidates"])

    def test_eliminated_learner_is_not_a_participant_in_later_rounds(self):
        from experiments.rl_v2.projection import StrongholdSession

        class Coop(TinyGame):
            def __init__(self):
                super().__init__()
                self.round = 11
                self.own.update(alive=True, lp=1)
                self.frames = iter([
                    ("SETTLE", 11, False, 0),
                    ("COMBAT", 12, False, 0),
                    ("SETTLE", 12, False, 0),
                    ("RESULT", 12, False, 0),
                ])

            def wait(self):
                self.phase, self.round, self.own["alive"], self.own["lp"] = next(self.frames)
                return self.observe()

        session = StrongholdSession(Coop())
        result = session.act({"type": "ready"}, prediction=0.7)["state"]
        first, second = result["battle_records"]
        self.assertTrue(first["participated"])
        self.assertFalse(first["learner_alive"])
        self.assertEqual(first["lp_loss"], 1)
        self.assertFalse(second["participated"])
        self.assertFalse(second["learner_alive"])
        self.assertIsNone(second["lp_loss"])
        self.assertIsNone(second["passed"])
        self.assertIsNone(second["prediction"])

    def test_moves_respect_public_ground_and_high_tiles(self):
        from experiments.rl_v2.projection import StrongholdSession

        class Terrains(TinyGame):
            def observe(self):
                state = super().observe()
                state["own"]["deployment"] = {"cells": [
                    {"row": 9, "col": 4, "kind": "melee"}, {"row": 9, "col": 5, "kind": "ranged"},
                ]}
                state["own"]["hand"] = [
                    {"id": "ground", "uid": 999, "kind": "chess"},
                    {"id": "range", "uid": 1, "kind": "chess"},
                ]
                state["actions"][0]["targets"]["uid"].append(1)
                return state

            def lookup(self, query):
                cls = {"ground": "MELEE", "range": "RANGED"}[query["id"]]
                return {"entries": [{"position": cls}]}

        candidates = StrongholdSession(Terrains()).observe()["candidates"]
        actual = {(move["source"]["idx"], move["to"]["col"]) for move in candidates
                  if move["type"] == "move" and move["to"]["area"] == "board"}
        self.assertEqual(actual, {(0, 4), (1, 4), (1, 5)})

    def test_off_page_terrain_yields_no_board_deployments(self):
        from experiments.rl_v2.projection import StrongholdSession

        class Occluded(TinyGame):
            def observe(self):
                state = super().observe()
                state["own"]["deployment"] = {"cells": {"visibility": "off_page", "uid": 77}}
                return state

        state = StrongholdSession(Occluded()).observe()
        self.assertEqual(state["own"]["deployment"]["cells"], {"visibility": "off_page"})
        self.assertFalse(any(a.get("to", {}).get("area") == "board" for a in state["candidates"]))

    def test_regular_equipment_does_not_generate_art_and_art_targets_use_supported_directions(self):
        from experiments.rl_v2.projection import StrongholdSession

        class Arts(TinyGame):
            def observe(self):
                state = super().observe()
                state["version"] = "act2autochess"
                state["own"]["hand"] = [
                    {"id": "chess_item_1_01_e_a", "uid": 999, "kind": "item"},
                    {"id": "chess_item_6_03_m", "uid": 2, "kind": "item"},
                    {"id": "chess_item_6_02_m", "uid": 3, "kind": "item"},
                ]
                state["own"]["board"] = [{"uid": 10, "kind": "chess", "row": 10, "col": 3}]
                state["actions"][0]["targets"]["board"] = {"rows": [9, 10], "cols": [2, 3]}
                state["actions"].append({"type": "art", "targets": {
                    "itemUid": [999, 2, 3], "dir": ["UP", "RIGHT"],
                }})
                return state

        arts = [action for action in StrongholdSession(Arts()).observe()["candidates"]
                if action["type"] == "art"]
        self.assertEqual(len(arts), 12)
        self.assertEqual({(a["source"]["idx"], a["target"]["row"], a["target"]["col"], a["dir"])
                          for a in arts}, {
            (1, r, c, d) for r in (9, 10) for c in (2, 3) for d in ("UP", "RIGHT")
        } | {(2, 10, 3, "UP"), (2, 10, 3, "RIGHT"), (2, 9, 3, "UP"), (2, 10, 2, "RIGHT")})


class ReviewRegressionTest(unittest.TestCase):
    def test_off_page_source_and_hidden_or_nonfull_equipment_replacement(self):
        from experiments.rl_v2.projection import StrongholdSession

        class Equipment(TinyGame):
            def __init__(self, items, source_id="new"):
                super().__init__()
                self.items, self.source_id = items, source_id

            def observe(self):
                state = super().observe()
                state["version"] = "act3autochess@V3_1"
                state["own"]["board"] = [
                    {"uid": 11, "kind": "chess", "row": 9, "col": 4, "items": self.items},
                ]
                state["own"]["temp"] = [{"uid": 32, "kind": "item", "id": self.source_id,
                                          "golden": self.source_id.endswith("_b")}]
                state["actions"] = [{"type": "equip", "targets": {
                    "itemUid": [32], "targetUid": [11], "replaceUid": [21, 22],
                }}]
                return state

        first = {"id": "first", "uid": 21}
        second = {"id": "second", "uid": 22}
        for items, source_id, expected in (
            ([first], "new", []),
            ([first, {**second, "hidden": True}], "new", []),
            ({"visibility": "off_page"}, "new", []),
            ([first, second], "first", []),
            ([{**first, "id": "chess_item_1_01_e_b"}, second], "chess_item_1_01_e_b", [0, 1]),
            ([first, second], "new", [0, 1]),
        ):
            with self.subTest(items=items, source_id=source_id):
                candidates = StrongholdSession(Equipment(items, source_id)).observe()["candidates"]
                self.assertEqual([a["replace"]["slot"] for a in candidates if "replace" in a],
                                 expected)

    def test_hidden_lookup_page_cannot_emit_entries(self):
        from experiments.rl_v2.projection import StrongholdSession

        class Diary(TinyGame):
            def lookup(self, query):
                return {"visible": False, "entries": [{"id": "stub", "desc": "攻击"}]}

        response = StrongholdSession(Diary()).lookup({"kind": "chess", "id": "stub"})
        self.assertEqual(response, {"visibility": "off_page", "entries": []})

    def test_jessica_shield_only_has_the_orthogonal_neighbors_of_its_owner(self):
        from experiments.rl_v2.projection import StrongholdSession

        class Shield(TinyGame):
            def observe(self):
                state = super().observe()
                state["own"]["hand"][0] = {"uid": 999, "id": "token_10032_jesca2_jckshd",
                                           "kind": "token", "ownerUid": 91}
                state["own"]["board"] = [
                    {"uid": 91, "kind": "chess", "row": 10, "col": 5},
                ]
                state["own"]["deployment"] = {"cells": [
                    {"row": r, "col": c, "kind": ("ranged" if (r, c) == (10, 6) else "melee")}
                    for r in range(9, 12) for c in range(4, 7)
                ]}
                return state

        candidates = StrongholdSession(Shield()).observe()["candidates"]
        positions = {(a["to"]["row"], a["to"]["col"]) for a in candidates
                     if a["type"] == "move" and a["to"]["area"] == "board"}
        self.assertEqual(positions, {(9, 5), (10, 4), (11, 5)})

    def test_visible_intent_state_whitelist_preserves_metadata(self):
        from experiments.rl_v2.projection import sanitize_intent_state

        result = sanitize_intent_state({
            "intent_protocol": 1, "phase": "PREP", "round": 8, "terminal": False,
            "can_act": True, "decision_count": 12, "clock": 80, "failure": "action_budget",
            "history": [{"round": 7, "completed": True, "lp_loss": 0, "seed": 2}],
            "own": {"effects": [{"visible": False, "desc": "hidden"}]},
            "candidates": [
                {"type": "buy", "source": {"area": "shop", "idx": 1, "uid": 77}},
                {"type": "buy", "source": {"area": "shop", "idx": 8, "hidden": True}},
                {"type": "ready", "hidden": True}, {"type": "refresh"},
            ],
        })
        self.assertEqual(result["candidates"], [
            {"type": "buy", "source": {"area": "shop", "idx": 1}}, {"type": "refresh"},
        ])
        self.assertEqual(result["history"], [{"round": 7, "completed": True, "lp_loss": 0}])
        self.assertEqual(result["own"]["effects"], [{"visibility": "off_page"}])
        self.assertEqual(result["intent_protocol"], 1)
        self.assertEqual(result["decision_count"], 12)
        self.assertEqual(result["failure"], "action_budget")
        self.assertNotIn("clock", result)
