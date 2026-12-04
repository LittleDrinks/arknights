"""Public consequences with hand-calculated fixtures."""
import unittest

from experiments.rl_v2.features import FeatureEncoder


class ConsequenceProbe(unittest.TestCase):
    def test_restored_cache_rejects_implicit_collision_with_an_explicit_slot(self):
        version = "act2autochess"
        original = FeatureEncoder(id_map={(version, "chess", "a"): 893}).state_dict()
        incoming = FeatureEncoder()
        state = {"version": version, "own": {"hand": [{"id": "b", "kind": "chess"}]}}
        sample = incoming.encode(state, lambda query: {"entries": [{"id": query["id"]}]})
        self.assertIn(893, sample.entity_ids)
        saved = incoming.state_dict()
        self.assertEqual(saved["id_map"], {})
        for cache in ({**saved, "seen_slots": {}}, {**saved, "catalog": {}}):
            with self.subTest(catalog=bool(cache["catalog"])):
                restored = FeatureEncoder()
                restored.load_state_dict(original)
                with self.assertRaisesRegex(ValueError, "ID slot conflict at slot 893"):
                    restored.merge_state_dict(cache)
                self.assertEqual(restored.state_dict(), original)

    def test_restored_cache_rejects_another_id_at_an_implicit_slot(self):
        state = {"version": "act2autochess", "own": {"hand": [{"id": "a", "kind": "chess"}]}}
        encoder = FeatureEncoder()
        sample = encoder.encode(state, lambda query: {"entries": [{"id": query["id"]}]})
        self.assertIn(95, sample.entity_ids)
        saved = encoder.state_dict()
        cache = FeatureEncoder(id_map={("act2autochess", "chess", "b"): 95}).state_dict()
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                restored = FeatureEncoder()
                restored.load_state_dict({key: value for key, value in saved.items()
                                          if not legacy or key != "seen_slots"})
                with self.assertRaisesRegex(ValueError, "ID slot conflict"):
                    restored.merge_state_dict(cache)
                self.assertEqual(restored.encode(state), sample)

    def test_restored_cache_rejects_remapping_an_entity_seen_at_zero(self):
        identity = ("act2autochess", "chess", "a")
        state = {"version": identity[0], "own": {"hand": [{"id": "a", "kind": "chess"}]}}
        cache = FeatureEncoder(id_map={identity: 8}).state_dict()
        for empty_reply in ({"entries": []}, None):
            with self.subTest(empty_reply=empty_reply):
                encoder = FeatureEncoder()
                sample = encoder.encode(state, lambda query: empty_reply)
                self.assertEqual(set(sample.entity_ids), {0})
                restored = FeatureEncoder()
                restored.load_state_dict(encoder.state_dict())
                with self.assertRaisesRegex(ValueError, "ID slot conflict"):
                    restored.merge_state_dict(cache)
                self.assertEqual(restored.encode(state), sample)

    def test_restored_cache_rejects_moving_an_implicit_hash_slot(self):
        identity = ("act2autochess", "chess", "a")
        state = {"version": identity[0], "own": {"hand": [{"id": "a", "kind": "chess"}]}}
        encoder = FeatureEncoder()
        sample = encoder.encode(state, lambda query: {"entries": [{"id": query["id"], "desc": "public"}]})
        self.assertIn(95, sample.entity_ids)
        self.assertNotIn(identity, encoder.state_dict()["id_map"])

        restored = FeatureEncoder()
        restored.load_state_dict(encoder.state_dict())
        cache = FeatureEncoder(id_map={identity: 8})
        with self.assertRaisesRegex(ValueError, "ID slot conflict"):
            restored.merge_state_dict(cache.state_dict())
        self.assertEqual(restored.encode(state), sample)
        restored.merge_state_dict(FeatureEncoder(id_map={identity: 95}).state_dict())
        self.assertEqual(restored.encode(state), sample)

    def test_displayed_price_and_missing_recipe(self):
        state = {
            'version': 'act3autochess@V3_1',
            'round': 2,
            'own': {'funds': 7, 'shop': {
                'level': 2, 'maxLevel': 6, 'upgradePrice': 8, 'refreshPrice': 0,
                'freeRefreshes': 3, 'frozen': True,
                'slots': [{'kind': 'chess', 'id': 'a', 'price': 4}, {'visibility': 'unknown'}],
            }},
            'candidates': [
                {'type': 'buy', 'source': {'area': 'shop', 'idx': 0}},
                {'type': 'buy', 'source': {'area': 'shop', 'idx': 1}},
                {'type': 'refresh'}, {'type': 'levelUp'},
            ],
        }
        result = FeatureEncoder().encode(state)
        buy, unknown, refresh, level = result.consequences
        self.assertEqual(buy['balance'], 3)
        self.assertEqual(buy['promotion_tier'], 3)
        self.assertIsNone(buy['merge_missing'])
        self.assertIsNone(unknown['balance'])
        self.assertEqual(refresh['balance'], 7)
        self.assertEqual(refresh['free_refreshes'], 2)
        self.assertIs(refresh['will_unfreeze'], True)
        self.assertIsNone(refresh['resolved_effect'])
        self.assertEqual(level['upgrade_gap'], 1)

    def test_public_lookup_and_visible_bond_threshold(self):
        def lookup(query):
            self.assertIn(query['kind'], ('chess', 'bonds', 'items'))
            cards = {
                'a': {'id': 'a', 'goldenId': 'elite-a', 'desc': '攻击前方敌人', 'bonds': ['bond']},
                'b': {'id': 'b', 'goldenId': 'elite-b', 'desc': '治疗附近友军', 'bonds': ['bond']},
            }
            entry = cards.get(query['id'])
            return {'kind': query['kind'], 'source': 'public-card',
                    'entries': [entry] if entry else []}

        hand = {'area': 'hand', 'idx': 0}
        tile = {'area': 'board', 'row': 10, 'col': 5}
        occupied = {'area': 'board', 'row': 9, 'col': 2}
        equip = {'area': 'equipment', 'owner': occupied, 'slot': 0}
        state = {
            'version': 'act2autochess', 'round': 3, 'phase': 'PREP',
            'own': {
                'board': [{'id': 'b', 'kind': 'chess', 'row': 9, 'col': 2, 'golden': False,
                           'equipCapacity': 1,
                           'items': [{'id': 'old-equipment'}]}],
                'hand': [{'id': 'a', 'kind': 'chess', 'golden': False}], 'temp': [],
                'deployment': {'cells': [{**tile, 'kind': 'melee'}]},
                'bonds': [{'bondId': 'bond', 'count': 1, 'thresholds': [2], 'countsHand': False}],
                'shop': {'level': 6, 'slots': [{'id': 'a', 'kind': 'chess', 'price': 3}]},
                'funds': 5,
            },
            'candidates': [
                {'type': 'move', 'source': hand, 'to': tile},
                {'type': 'move', 'source': hand, 'to': occupied},
                {'type': 'equip', 'source': {'area': 'temp', 'idx': 0},
                 'target': occupied, 'replace': equip},
                {'type': 'buy', 'source': {'area': 'shop', 'idx': 0}},
            ],
        }
        encoder = FeatureEncoder(id_map={('act2autochess', 'chess', 'a'): 17})
        sample = encoder.encode(state, lookup)
        deploy, swap, replacement, buy = sample.consequences
        self.assertIs(deploy['bond_crossing'], True)
        self.assertIs(swap['bond_crossing'], False)
        self.assertEqual(deploy['target_position'], tile)
        self.assertEqual(replacement['replacement_position'], equip)
        self.assertIs(replacement['replaces_equipment'], True)
        self.assertGreaterEqual(sample.pointers[2][2], 0)
        self.assertEqual((buy['balance'], buy['merge_missing'], buy['promotion_tier']), (2, 2, 6))
        self.assertEqual(sample.entity_ids.count(17), 2)
        self.assertTrue(all(slot == 0 for slot in encoder.encode(state, lookup, drop_ids=True).entity_ids))
        loaded = FeatureEncoder()
        loaded.load_state_dict(encoder.state_dict())
        self.assertEqual(loaded.encode(state), sample)
        state['own']['stashCount'] = 1
        self.assertIsNone(encoder.encode(state, lookup).consequences[3]['merge_missing'])
        state['own']['stashCount'] = 0
        del state['own']['hand'][0]['golden']
        self.assertIsNone(encoder.encode(state, lookup).consequences[3]['merge_missing'])

    def test_projected_pages_preserve_unreadable_and_off_page_masks(self):
        from experiments.rl_v2.projection import project_state

        encoder = FeatureEncoder()

        def encode(own, public=None):
            return encoder.encode(project_state({'round': 2, 'own': own, 'public': public or {}}))

        missing = encode({})
        unreadable = encode({'hand': {'visibility': 'unknown'}})
        off_page = encode({'hand': {'visibility': 'off_page'}})
        empty_slot = encode({'hand': [None]})
        self.assertEqual(len({row.entities for row in (missing, unreadable, off_page, empty_slot)}), 4)
        hand_unit = {'kind': 'chess', 'id': 'a', 'items': {'visibility': 'off_page'}}
        partial = encode({
            'hand': [hand_unit],
            'shop': {'slots': {'visibility': 'unknown'}, 'rewardOffer': {'slots': [None]}},
            'board': {'visibility': 'off_page'},
            'deployment': {'cells': [{'visibility': 'unknown'}, None]},
            'bonds': [None, {'visibility': 'unknown'}],
            'nextEnemies': {'visibility': 'off_page'},
            'effects': [None],
            'commandDraft': {'cards': {'visibility': 'unknown'}},
            'personalChoice': {'cards': [{'visibility': 'off_page'}]},
            'diyOptions': {'visibility': 'unknown'},
        }, {'bondChoice': {'groups': [None, {'visibility': 'unknown'}]}})
        self.assertTrue(all(len(entity) == len(missing.entities[0]) for entity in partial.entities))
        self.assertTrue(all(slot == 0 for slot in partial.entity_ids))

    def test_shuffled_history_keeps_only_already_visible_rounds(self):
        encoder = FeatureEncoder()
        state = {"round": 3, "history": [{"round": 2, "lp_loss": 1}]}
        donor = [{"round": 2, "lp_loss": 8}]
        baseline = encoder.encode(state, history_mode="shuffled", shuffled_history=donor)
        expected = encoder.encode({"round": 3, "history": donor})
        self.assertEqual(baseline.history, expected.history)
        donor.extend([{"round": 1, "lp_loss": 11}, {"round": 3, "lp_loss": 12, "completed": True}])
        self.assertEqual(encoder.encode(state, history_mode="shuffled", shuffled_history=donor).history,
                         expected.history)

    def test_option_payload_controls_known_id_and_diy_pointer_features(self):
        from copy import deepcopy
        from experiments.rl_v2.features import ALIGNMENT_ID_START

        def lookup(query):
            entry = {'id': query['id'], 'desc': '初始干员'} if query['id'] in ('known', 'diy') else None
            return {'entries': [entry] if entry else [], 'source': 'public-cards'}

        state = {'version': 'act3autochess@V3_1',
                 'own': {'hand': [{'kind': 'chess', 'id': 'known'}, {'kind': 'chess', 'id': 'unknown'}],
                         'commandDraft': {'cards': [{'cost': 1}]},
                         'diyOptions': [{'id': 'diy', 'charId': 'card-a', 'skillIndex': 1,
                                         'uniEquipId': 'module-a', 'tier': 5}]},
                 'public': {'bondChoice': {'picked': 0, 'groups': [['bond-a'], ['bond-b']]}},
                 'candidates': [{'type': 'commandChoice', 'idx': 0}, {'type': 'bondGroup', 'idx': 1},
                                {'type': 'diyBring', 'slots': [0]}]}
        encoder = FeatureEncoder()
        sample = encoder.encode(state, lookup)
        learnt = sample.entity_ids[1]
        self.assertTrue(0 < learnt < ALIGNMENT_ID_START)
        self.assertEqual(sample.entity_ids[2], 0)
        self.assertEqual(FeatureEncoder().encode(state, lookup).entity_ids[1], learnt)
        without_ids = encoder.encode(state, lookup, drop_ids=True)
        self.assertFalse(any(without_ids.entity_ids))
        self.assertGreaterEqual(sample.diy_refs[2][0], 0)
        for change in ('cost', 'picked', 'charId', 'skillIndex', 'uniEquipId'):
            revised = deepcopy(state)
            if change == 'cost':
                revised['own']['commandDraft']['cards'][0]['cost'] = 2
            elif change == 'picked':
                revised['public']['bondChoice']['picked'] = 1
            elif change == 'charId':
                revised['own']['diyOptions'][0]['charId'] = 'card-b'
            elif change == 'skillIndex':
                revised['own']['diyOptions'][0]['skillIndex'] = 2
            else:
                revised['own']['diyOptions'][0]['uniEquipId'] = 'module-b'
            with self.subTest(field=change):
                self.assertNotEqual(encoder.encode(revised, lookup).entities, sample.entities)
                ablated = encoder.encode(revised, lookup, drop_ids=True)
                if change in ('charId', 'uniEquipId'):
                    self.assertEqual(ablated, without_ids)
                else:
                    self.assertNotEqual(ablated.entities, without_ids.entities)

    def test_history_uses_fixed_round_slots_and_masks_gaps(self):
        encoder = FeatureEncoder()
        state = {'round': 8, 'history': [{'round': 5, 'lp_loss': 4.},
                                         {'round': 7, 'lp_loss': 9.},
                                         {'round': 8, 'lp_loss': 99., 'completed': True}]}
        history = encoder.encode(state).history
        self.assertEqual(history[:2], (.4, 1.))
        self.assertEqual(history[14:28], (0.,) * 14)
        self.assertEqual(history[28:30], (.9, 1.))

    def test_implicit_replacement_requires_public_capacity_and_permission(self):
        target = {'area': 'hand', 'idx': 0}
        action = {'type': 'equip', 'source': {'area': 'temp', 'idx': 1}, 'target': target}
        holder = {'kind': 'chess', 'items': [{'id': 'oldest'}, {'id': 'newer'}]}
        state = {'own': {'hand': [holder]}, 'candidates': [action]}
        encoder = FeatureEncoder()
        self.assertIsNone(encoder.encode(state).consequences[0]['replaces_equipment'])
        holder['equipCapacity'] = 2
        self.assertIsNone(encoder.encode(state).consequences[0]['replaces_equipment'])
        holder['allowImplicitEquipReplace'] = True
        sample = encoder.encode(state)
        self.assertEqual(sample.consequences[0]['replacement_position'],
                         {'area': 'equipment', 'owner': target, 'slot': 0})
        self.assertGreaterEqual(sample.pointers[0][2], 0)
        holder['equipCapacity'] = 3
        self.assertIs(encoder.encode(state).consequences[0]['replaces_equipment'], False)

    def test_explicit_replacement_only_applies_when_visible_equipment_bar_is_full(self):
        target = {'area': 'hand', 'idx': 0}
        requested = {'area': 'equipment', 'owner': target, 'slot': 0}
        action = {'type': 'equip', 'source': {'area': 'temp', 'idx': 1}, 'target': target,
                  'replace': requested}
        holder = {'kind': 'chess', 'items': [{'id': 'old'}]}
        state = {'own': {'hand': [holder]}, 'candidates': [action]}
        encoder = FeatureEncoder()
        self.assertIsNone(encoder.encode(state).consequences[0]['replaces_equipment'])
        holder['equipCapacity'] = 2
        free_slot = encoder.encode(state)
        self.assertIs(free_slot.consequences[0]['replaces_equipment'], False)
        self.assertIsNone(free_slot.consequences[0]['replacement_position'])
        holder['items'].append({'id': 'new'})
        full_bar = encoder.encode(state)
        self.assertIs(full_bar.consequences[0]['replaces_equipment'], True)
        self.assertEqual(full_bar.consequences[0]['replacement_position'], requested)
