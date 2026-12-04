"""Fixed-width records of public state and position-based candidate consequences."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
import re
import unicodedata

SEMANTIC_WIDTH = 48
ID_SLOTS = 2048
ALIGNMENT_ID_START = 1536
DIY_PICK_LIMIT = 4
ENTITY_KINDS = ('state', 'unit', 'shop', 'equipment', 'cell', 'bond', 'command', 'option', 'enemy', 'slot')
OPERATIONS = ('buy', 'move', 'equip', 'command', 'commandChoice', 'bondGroup', 'diyBring',
              'choice', 'band', 'reward', 'refresh', 'freeze', 'levelUp', 'sell', 'destroy',
              'ready', 'confirm', 'wait', 'art', 'bandSkip', 'reroll', 'rerollSetup',
              'rerollVote', 'cancelReroll')
OP_INDEX = {name: index for index, name in enumerate(OPERATIONS)}
PHASES = ('INFO_CHECK', 'BAND_DRAFT', 'CUSTOM_CHECK', 'SP_DRAFT', 'PREP')
AREAS = ('board', 'hand', 'temp', 'shop', 'equipment', 'reward', 'tile', 'none')
DIRS = ('LEFT', 'RIGHT', 'UP', 'DOWN')
TARGETS = ('NO_TARGET', 'COMMON_CHESS', 'SHOP_SLOT', 'MAP_TILE')
VISIBILITY = ('visible', 'empty', 'unknown', 'off_page')
RULES = {'act2autochess': ('chess_char_2_11_a', 6),
         'act3autochess@V3_1': ('chess_char_2_19_a', 6)}
TEXT_FIELDS = frozenset(('name', 'effectName', 'desc', 'description', 'text', 'unlockDesc',
                        'targetTip', 'profession', 'subProfessionName', 'label'))
TEXT_CONTAINERS = frozenset(('trait', 'skill', 'skills', 'talents', 'module', 'modules',
                            'abilities', 'cards'))
CHAR_ENCODER = 'nfkc-char-bigram-v1'
ZERO_SEMANTIC = (0.,) * SEMANTIC_WIDTH


def _number(value):
    return isinstance(value, (int, float)) and math.isfinite(value)


def _pairs(values):
    result = []
    for value, scale in values:
        known = _number(value)
        result.extend((max(-8., min(8., float(value) / scale)) if known else 0., float(known)))
    return tuple(result)


def _one_hot(value, options):
    return tuple(float(value == option) for option in options)


ENTITY_NUMERIC_WIDTH = 24
ENTITY_WIDTH = (len(ENTITY_KINDS) + len(AREAS) + len(DIRS) + len(VISIBILITY)
                + ENTITY_NUMERIC_WIDTH + SEMANTIC_WIDTH)
CONSEQUENCE_FIELDS = ('balance', 'upgrade_gap', 'free_refreshes', 'will_unfreeze',
                      'merge_missing', 'promotion_tier', 'bond_crossing', 'replaces_equipment',
                      'resolved_effect')
CONSEQUENCE_SCALES = (20, 15, 5, 1, 3, 6, 1, 1, 1)
CANDIDATE_WIDTH = (len(DIRS) + 2 * len(AREAS) + len(TARGETS)
                   + 2 * len(CONSEQUENCE_FIELDS) + 14)
HISTORY_WIDTH = 3 * 14


def _text_parts(value):
    if isinstance(value, dict):
        for key, field in sorted(value.items()):
            if key in TEXT_FIELDS and isinstance(field, str):
                yield field
            elif key in TEXT_CONTAINERS:
                yield from _text_parts(field)
    elif isinstance(value, list):
        for entry in value:
            yield from _text_parts(entry)


def public_text(record):
    text = '\n'.join(dict.fromkeys(_text_parts(record)))
    return unicodedata.normalize('NFKC', re.sub(r'<[^>]*>', '', text)).strip()


def _project_tokens(tokens):
    result = [0.] * SEMANTIC_WIDTH
    for token in tokens:
        digest = hashlib.blake2b(token.encode(), digest_size=8, person=b'ark-rl2-text').digest()
        result[int.from_bytes(digest[:4], 'little') % SEMANTIC_WIDTH] += 1. if digest[-1] & 1 else -1.
    norm = math.sqrt(sum(value * value for value in result)) or 1.
    return tuple(value / norm for value in result)


def _char_embedding(text):
    chars = tuple(char for char in text if not char.isspace())
    return _project_tokens((*chars, *(a + b for a, b in zip(chars, chars[1:]))))


class SemanticCache:
    """Cache content by public source and encoder. Optional HF vectors are built in advance."""

    def __init__(self, encoder_id=CHAR_ENCODER):
        self.encoder_id = encoder_id
        self.vectors = {}

    def key(self, version, source, text):
        return version, source, hashlib.sha256(text.encode()).hexdigest(), self.encoder_id

    def vector(self, version, source, text):
        if not text:
            return ZERO_SEMANTIC
        key = self.key(version, source, text)
        if key not in self.vectors and self.encoder_id == CHAR_ENCODER:
            self.vectors[key] = _char_embedding(text)
        return self.vectors.get(key, ZERO_SEMANTIC)

    def precompute_hf(self, texts, model_path, *, batch_size=16, device='cpu'):
        """Precompute iterable (version, public source, normalized text) entirely offline."""
        import torch
        from transformers import AutoModel, AutoTokenizer

        if self.encoder_id == CHAR_ENCODER:
            raise ValueError('Choose an encoder_id identifying the local HF snapshot')
        if batch_size < 1:
            raise ValueError('batch_size must be positive')
        pending = {
            self.key(version, source, text): text for version, source, text in texts if text
        }
        work = [(key, text) for key, text in pending.items() if key not in self.vectors]
        if not work:
            return
        tokenizer = AutoTokenizer.from_pretrained(model_path, local_files_only=True)
        model = AutoModel.from_pretrained(model_path, local_files_only=True).to(device).eval()
        generator = torch.Generator().manual_seed(1729)
        projection = torch.randn(model.config.hidden_size, SEMANTIC_WIDTH, generator=generator)
        projection = projection.to(device) / math.sqrt(SEMANTIC_WIDTH)
        with torch.inference_mode():
            for start in range(0, len(work), batch_size):
                batch = work[start:start + batch_size]
                inputs = tokenizer([text for _, text in batch], padding=True, truncation=True,
                                   max_length=512, return_tensors='pt').to(device)
                hidden = model(**inputs, use_cache=False).last_hidden_state.float()
                mask = inputs.attention_mask.unsqueeze(-1)
                pooled = (hidden * mask).sum(1) / mask.sum(1).clamp_min(1)
                vectors = torch.nn.functional.normalize(pooled @ projection).cpu().tolist()
                self.vectors.update((key, tuple(vec)) for (key, _), vec in zip(batch, vectors))


@dataclass(frozen=True)
class Sample:
    entities: tuple
    entity_ids: tuple[int, ...]
    candidates: tuple
    operations: tuple[int, ...]
    pointers: tuple
    history: tuple
    consequences: tuple
    paths: tuple
    diy_refs: tuple
    has_diy: bool


def _position(area, *, idx=None, row=None, col=None):
    return {'area': area, 'idx': idx} if idx is not None else {'area': area, 'row': row, 'col': col}


def _position_key(position):
    if not isinstance(position, dict):
        return None
    # Equipment uses an index within a visible owner's equipment bar.
    area = position.get('area')
    if area is None:
        return None
    owner = position.get('owner', position.get('holder'))
    if isinstance(owner, dict):
        owner = _position_key(owner)
    return ('equipment' if area == 'equipped' else area,
            position.get('idx', position.get('slot')), position.get('row'),
            position.get('col'), owner)


def _visibility(entry):
    if entry is None:
        return 'empty'
    return entry.get('visibility', 'visible') if isinstance(entry, dict) else 'unknown'


def _record(value):
    return value if isinstance(value, dict) else {}


def _entries(value):
    return value if isinstance(value, (list, tuple)) else ()


def _identifier(value):
    return value if isinstance(value, str) else None


def _history(state, mode, shuffled):
    if mode not in ('true', 'none', 'shuffled'):
        raise ValueError(f'Unknown history mode: {mode}')
    current_round = state.get('round')
    if type(current_round) is not int:
        return (0.,) * HISTORY_WIDTH
    records = {rec['round']: rec for rec in _entries(state.get('history'))
               if isinstance(rec, dict) and type(rec.get('round')) is int} if mode != 'none' else {}
    if mode == 'shuffled':
        donor = {row['round']: row for row in _entries(shuffled)
                 if isinstance(row, dict) and type(row.get('round')) is int}
        records = {number: donor.get(number, {}) for number in records}
    output = []
    for previous in range(current_round - 3, current_round):
        record = records.get(previous, {})
        loss = record.get('lp_loss')
        prediction = record.get('prediction')
        predicted_loss = prediction.get('lp_loss') if isinstance(prediction, dict) else prediction
        predicted_pass = prediction.get('passed') if isinstance(prediction, dict) else None
        residual = loss - predicted_loss if _number(loss) and _number(predicted_loss) else None
        values = ((loss, 10), (record.get('passed'), 1), (predicted_loss, 10), (predicted_pass, 1),
                  (residual, 10), (record.get('boss_damage_ratio'), 1),
                  (record.get('lp_after'), 30))
        output.extend(_pairs(values))
    return tuple(output)


class FeatureEncoder:
    """Encode current projected state. An ID slot is reused only by explicit mapping."""

    def __init__(self, *, id_map=None, semantics=None):
        self.id_map = dict(id_map or {})
        if any(type(slot) is not int or not 0 < slot < ID_SLOTS for slot in self.id_map.values()):
            raise ValueError(f'ID slots must be in 1..{ID_SLOTS - 1}')
        self.semantics = semantics if semantics is not None else SemanticCache()
        self.catalog = {}
        self.seen_slots = {}

    def state_dict(self):
        return {'id_map': dict(self.id_map), 'encoder_id': self.semantics.encoder_id,
                'vectors': dict(self.semantics.vectors), 'catalog': dict(self.catalog),
                'seen_slots': {identity: tuple(sorted(slots)) for identity, slots in self.seen_slots.items()}}

    def load_state_dict(self, state):
        semantics = SemanticCache(state['encoder_id'])
        semantics.vectors.update(state['vectors'])
        self.__init__(id_map=state['id_map'], semantics=semantics)
        self.catalog.update(state['catalog'])
        if 'seen_slots' in state:
            self.seen_slots.update({identity: set(slots) for identity, slots in state['seen_slots'].items()})
        else:
            self.seen_slots.update({identity: {self.entity_slot(identity)} for identity in self.catalog})

    def merge_state_dict(self, state):
        """Add cache entries without changing features already used by the checkpoint."""
        incoming = FeatureEncoder()
        incoming.load_state_dict(state)
        known = {identity: set(slots) for identity, slots in self.seen_slots.items()}
        for identity in self.catalog.keys() | self.id_map.keys():
            known.setdefault(identity, set()).add(self.entity_slot(identity))
        occupied = {slot for slots in known.values() for slot in slots if slot}
        additions = {}
        for identity, slot in incoming.id_map.items():
            current = known.get(identity)
            if current is not None and current != {slot}:
                raise ValueError(f'ID slot conflict for {identity!r}: {sorted(current)} != [{slot}]')
            if identity not in self.id_map:
                if current is None and slot in occupied:
                    raise ValueError(f'ID slot conflict at slot {slot} for {identity!r}')
                additions[identity] = slot
                occupied.add(slot)
        implicit = incoming.catalog.keys() | incoming.seen_slots.keys()
        for identity in implicit - self.catalog.keys() - self.id_map.keys() - additions.keys():
            if identity in incoming.catalog:
                slot = incoming.entity_slot(identity)
                if identity in known and known[identity] != {slot}:
                    raise ValueError(f'ID slot conflict for {identity!r}: {sorted(known[identity])} != [{slot}]')
                slots = {slot}
            else:
                slots = incoming.seen_slots[identity]
            if identity not in known and (conflicts := occupied & slots):
                raise ValueError(f'ID slot conflict at slot {min(conflicts)} for {identity!r}')
        if incoming.semantics.encoder_id != self.semantics.encoder_id:
            raise ValueError('Feature cache and checkpoint use different semantic encoders')
        self.id_map.update(additions)
        for key, value in incoming.semantics.vectors.items():
            self.semantics.vectors.setdefault(key, value)
        for key, value in incoming.catalog.items():
            self.catalog.setdefault(key, value)

    def entity_slot(self, identity, *, has_catalog=None):
        if identity in self.id_map:
            return self.id_map[identity]
        if has_catalog is None:
            entry, _ = self.catalog.get(identity, ({}, None))
            has_catalog = bool(entry)
        if not has_catalog:
            return 0
        digest = hashlib.blake2b('\0'.join(identity).encode(), digest_size=4, person=b'ark-id2').digest()
        return 1 + int.from_bytes(digest, 'little') % (ALIGNMENT_ID_START - 1)

    def _catalog_entry(self, lookup, version, kind, visible_id):
        if not isinstance(visible_id, str) or not kind:
            return {}, kind or 'visible'
        key = version, kind, visible_id
        if key not in self.catalog and lookup is not None:
            response = lookup({'kind': kind, 'id': visible_id, 'limit': 1})
            if response:
                entries = response.get('entries', ())
                if entries:
                    self.catalog[key] = entries[0], response.get('source', kind)
                else:
                    self.catalog[key] = {}, response.get('source', kind)
        return self.catalog.get(key, ({}, kind))

    def precompute_hf(self, lookup_replies, model_path, *, visible_texts=(), batch_size=16, device='cpu'):
        """Populate an offline encoder using public lookup replies and visible tooltips.

        Each optional tooltip is supplied as (version, source, normalized text).
        """
        texts = list(visible_texts)
        for reply in lookup_replies:
            kind = reply['kind']
            version = reply['version']
            source = reply.get('source', kind)
            for entry in reply['entries']:
                self.catalog[version, kind, entry['id']] = entry, source
                texts.append((version, source, public_text(entry)))
        self.semantics.precompute_hf(texts, model_path, batch_size=batch_size, device=device)

    def encode(self, state, lookup=None, *, drop_ids=False, history_mode='true', shuffled_history=None):
        frame = _Frame(self, state, lookup, drop_ids)
        frame.add_entities()
        return frame.sample(history_mode, shuffled_history)


class _Frame:
    def __init__(self, encoder, state, lookup, drop_ids):
        self.encoder, self.state, self.lookup, self.drop_ids = encoder, state, lookup, drop_ids
        self.version = _identifier(state.get('version')) or ''
        self.own = _record(state.get('own'))
        self.public = _record(state.get('public'))
        self.shop = _record(self.own.get('shop'))
        self.entities, self.ids = [], []
        self.by_position, self.position_records, self.option_refs = {}, {}, {}
        self.chess_bases = {}
        self.bond_crossings = {}

    def catalog_entry(self, kind, visible_id):
        return self.encoder._catalog_entry(self.lookup, self.version, kind, visible_id)

    def add(self, kind, record=None, *, position=None, area=None, values=(), lookup_kind=None, visible_id=None):
        visible = _visibility(record)
        record = _record(record)
        visible_id = _identifier(visible_id) or _identifier(record.get('id'))
        content, source = self.catalog_entry(lookup_kind, visible_id)
        # Stable static text and current tooltip text share the same deterministic cache.
        text = public_text(record) or public_text(content)
        embedding = self.encoder.semantics.vector(self.version, source, text)
        area = position.get('area') if position else area
        numeric = _pairs(values)
        self.entities.append(_one_hot(kind, ENTITY_KINDS) + _one_hot(area, AREAS)
                             + _one_hot(record.get('dir'), DIRS) + _one_hot(visible, VISIBILITY)
                             + numeric + (0.,) * (ENTITY_NUMERIC_WIDTH - len(numeric)) + embedding)
        identity = (self.version, lookup_kind or kind, visible_id)
        slot = self.encoder.entity_slot(identity, has_catalog=bool(content))
        if visible_id is not None:
            self.encoder.seen_slots.setdefault(identity, set()).add(slot)
        self.ids.append(0 if self.drop_ids else slot)
        index = len(self.entities) - 1
        if position:
            key = _position_key(position)
            self.by_position[key] = index
            self.position_records[key] = {**record, 'visibility': visible}
        return index

    def page_entries(self, page, kind, *, area=None, unavailable=None):
        if isinstance(page, (list, tuple)):
            return page
        if _visibility(page) in ('unknown', 'off_page'):
            self.add(kind, page, area=area)
        elif page is None and _visibility(unavailable) in ('unknown', 'off_page'):
            self.add(kind, unavailable, area=area)
        return ()

    def add_piece(self, piece, position):
        record = _record(piece)
        kind = _identifier(record.get('kind'))
        lookup_kind = {'chess': 'chess', 'item': 'items'}.get(kind)
        details, _ = self.catalog_entry(lookup_kind, record.get('id'))
        values = ((record.get('tier'), 6), (record.get('golden'), 1), (record.get('count'), 5),
                  (position.get('row'), 15), (position.get('col'), 15), (record.get('sellPrice'), 15),
                  (details.get('position') == 'RANGED' if details.get('position') else None, 1))
        entity_kind = {'chess': 'unit', 'token': 'unit', 'item': 'equipment'}.get(kind, 'slot')
        self.add(entity_kind, piece, position=position, values=values, lookup_kind=lookup_kind)
        if kind == 'chess':
            base = _identifier(details.get('baseId')) or _identifier(record.get('id'))
            bonds = record.get('bonds', details.get('bonds'))
            self.chess_bases[_position_key(position)] = (
                base, tuple(filter(None, map(_identifier, bonds))) if isinstance(bonds, list) else None,
                record.get('golden'))
        for index, item in enumerate(self.page_entries(record.get('items'), 'equipment', area=position['area'])):
            ref = {'area': 'equipment', 'owner': position, 'idx': index}
            self.add('equipment', item, position=ref, lookup_kind='items',
                     values=((position.get('row'), 15), (position.get('col'), 15)))

    def add_entities(self):
        own, shop = self.own, self.shop
        phase = self.state.get('phase')
        self.add('state', self.state.get('own', {}), values=((self.state.get('round'), 15), (own.get('lp'), 30),
                 (own.get('funds'), 20), (shop.get('level'), 6), (shop.get('upgradePrice'), 15),
                 (shop.get('freeRefreshes'), 5), (shop.get('frozen'), 1), (own.get('deployCount'), 8),
                 (own.get('deployCap'), 8), (shop.get('refreshPrice'), 5),
                 (PHASES.index(phase) if phase in PHASES else None, 4), (own.get('ready'), 1)))
        for area in ('hand', 'temp'):
            for index, piece in enumerate(self.page_entries(own.get(area), 'slot', area=area)):
                self.add_piece(piece, _position(area, idx=index))
        board = own.get('board')
        for piece in self.page_entries(board, 'unit', area='board'):
            piece_record = _record(piece)
            if not (_number(piece_record.get('row')) and _number(piece_record.get('col'))):
                self.add('unit', piece, area='board')
                continue
            self.add_piece(piece, _position('board', row=piece['row'], col=piece['col']))
        deployment = _record(own.get('deployment'))
        board_visible = self.board_visible()
        for cell in self.page_entries(deployment.get('cells'), 'cell', area='tile', unavailable=deployment):
            cell_record = _record(cell)
            if not (_number(cell_record.get('row')) and _number(cell_record.get('col'))):
                self.add('cell', cell, area='tile')
                continue
            row, col = cell['row'], cell['col']
            ref = _position('board', row=row, col=col)
            key = _position_key(ref)
            occupied = key in self.position_records if board_visible else None
            if occupied:
                visibility = _visibility(self.position_records[key])
                occupied = True if visibility == 'visible' else False if visibility == 'empty' else None
            tile_ref = _position('tile', row=row, col=col)
            self.add('cell', cell, position=tile_ref,
                     values=((row, 15), (col, 15), (occupied, 1),
                             (cell.get('kind') in ('high', 'RANGED', 'HIGH', 'ranged') if 'kind' in cell else None, 1),
                             (cell.get('kind') in ('low', 'MELEE', 'LOW', 'melee') if 'kind' in cell else None, 1)))
        for index, slot in enumerate(self.page_entries(shop.get('slots'), 'shop', area='shop', unavailable=shop)):
            record = _record(slot)
            self.add('shop', slot, position=_position('shop', idx=index),
                     values=((record.get('price'), 15), (record.get('sold'), 1),
                             (record.get('frozen'), 1)),
                     lookup_kind={'chess': 'chess', 'item': 'items'}.get(_identifier(record.get('kind'))))
        for bond in self.page_entries(own.get('bonds'), 'bond'):
            record = _record(bond)
            known = _visibility(bond) == 'visible'
            self.add('bond', bond, lookup_kind='bonds', visible_id=record.get('bondId'),
                     values=((record.get('permanentLayers', record.get('layers')), 100),
                             (record.get('temporaryLayers', record.get('tempLayers', 0 if known else None)), 100),
                             (record.get('activeTier', record.get('tier')), 6),
                             (record.get('disabled', record.get('off', False if known else None)), 1),
                             (record.get('count'), 10), (record.get('active'), 1)))
        command = _record(own.get('command'))
        if command:
            target_type = command.get('targetType')
            self.option_refs['command', None] = self.add(
                'command', command, visible_id=command.get('effectId'),
                values=((command.get('currentCost'), 15), (command.get('usesLeft'), 5),
                        (command.get('cooldown'), 5), (command.get('usable'), 1),
                        *tuple((target_type == target if target_type else None, 1) for target in TARGETS)))
        for enemy in self.page_entries(own.get('nextEnemies'), 'enemy'):
            record = _record(enemy)
            gate = record.get('gate')
            tag = _identifier(record.get('tag'))
            self.add('enemy', enemy, values=((record.get('fly'), 1), (record.get('elite'), 1),
                     (record.get('count'), 20), (gate == 'upper' if gate in ('upper', 'lower') else None, 1),
                     (record.get('boss'), 1), (None, 1), (tag == 'bounty' if tag else None, 1)))
        if _identifier(self.public.get('bossId')):
            self.add('enemy', {}, lookup_kind='bosses', visible_id=self.public['bossId'])
        for effect in self.page_entries(own.get('effects'), 'option'):
            self.add('option', effect, values=((_record(effect).get('counter'), 10),))
        self.add_options()

    def board_visible(self):
        board = self.own.get('board')
        return isinstance(board, list) and all(
            _visibility(piece) == 'visible' and _number(piece.get('row')) and _number(piece.get('col'))
            for piece in board
        )

    def add_options(self):
        own, public = self.own, self.public
        offer = _record(self.shop.get('rewardOffer'))
        option_sets = {
            'reward': (offer, 'slots'),
            'commandChoice': (_record(own.get('commandDraft')), 'cards'),
            'choice': (_record(own.get('personalChoice') or public.get('sp')), 'cards'),
            'bondGroup': (_record(public.get('bondChoice')), 'groups'),
        }
        for action, (page, field) in option_sets.items():
            area = 'reward' if action == 'reward' else None
            for index, option in enumerate(self.page_entries(page.get(field), 'option', area=area, unavailable=page)):
                if action == 'bondGroup' and isinstance(option, list):
                    descriptions = []
                    for bond in option:
                        bond_id = _identifier(bond) or _record(bond).get('bondId')
                        entry, _ = self.catalog_entry('bonds', bond_id)
                        descriptions.append(public_text(entry))
                    picked = public['bondChoice'].get('picked')
                    option = {'desc': '\n'.join(sorted(descriptions)),
                              'selected': picked == index if type(picked) is int else None}
                record = _record(option)
                kind = {'chess': 'chess', 'item': 'items'}.get(_identifier(record.get('kind')))
                self.option_refs[action, index] = self.add(
                    'option', option, area=area, lookup_kind=kind,
                    values=((record.get('price'), 15), (record.get('sold', record.get('soldOut')), 1),
                            (record.get('tier', offer.get('tier') if action == 'reward' else None), 6),
                            (record.get('cost'), 15), (record.get('selected'), 1)))
        roster = self.page_entries(own.get('diyOptions'), 'option')
        selected_slots = _entries(own.get('diySelection'))
        for index, card in enumerate(roster):
            record = _record(card)
            identity_values = []
            for field in ('charId', 'uniEquipId'):
                identifier = _identifier(record.get(field))
                code = None
                if identifier and not self.drop_ids:
                    digest = hashlib.blake2b(identifier.encode(), digest_size=3).digest()
                    code = int.from_bytes(digest, 'little')
                identity_values.append((code, 2**24))
            self.option_refs['diyBring', index] = self.add(
                'option', card, lookup_kind='chess', values=(
                    (record.get('tier'), 6), (record.get('selected', index in selected_slots), 1),
                    (record.get('disabled'), 1), (record.get('skillIndex'), 3), *identity_values))
        if any(action.get('type') == 'diyBring' and 'slots' in action
               for action in self.state.get('candidates') or ()):
            self.option_refs['diyBring', 'confirm'] = self.add(
                'option', {}, values=((len(selected_slots), 4),))
        # Candidate order is never embedded as an ordinal for interchangeable options.
        for action in self.state.get('candidates') or ():
            if action.get('type') == 'band':
                band_id = action.get('bandId')
                key = 'band', band_id
                if key not in self.option_refs:
                    self.option_refs[key] = self.add('option', {}, lookup_kind='bands', visible_id=band_id)

    def _bond_crossing(self, source, target):
        source_key, target_key = _position_key(source), _position_key(target)
        if (source_key, target_key) in self.bond_crossings:
            return self.bond_crossings[source_key, target_key]
        if not source_key or not target_key:
            return None
        from_area, to_area = source_key[0], target_key[0]
        if from_area == to_area:
            return False
        if not (isinstance(self.own.get('bonds'), list) and self.board_visible()):
            return None
        if any(record.get('visibility') in ('unknown', 'off_page')
               for key, record in self.position_records.items() if key[0] in ('board', 'hand')):
            return None
        moved = (self.chess_bases.get(source_key), self.chess_bases.get(target_key))
        if any(details and (details[0] is None or details[1] is None) for details in moved):
            return None
        possible = {bond for details in moved if details for bond in details[1]}
        visible_bonds = {_identifier(_record(row).get('bondId')): _record(row) for row in self.own['bonds']}
        disabled = set(filter(None, map(_identifier, _entries(self.public.get('disabledBonds')))))
        uncertain = False
        for bond in possible:
            row = visible_bonds.get(bond)
            if bond in disabled or (row and (row.get('off') or row.get('disabled'))):
                continue
            if not row or not isinstance(row.get('thresholds'), list) or not _number(row.get('count')):
                uncertain = True
                continue
            if not isinstance(row.get('countsHand'), bool):
                uncertain = True
                continue
            areas = {'board', 'hand'} if row['countsHand'] else {'board'}
            before, after = set(), set()
            for key, (base, bonds, _) in self.chess_bases.items():
                new_key = target_key if key == source_key else source_key if key == target_key else key
                if (key[0] in areas or new_key[0] in areas) and (base is None or bonds is None):
                    uncertain = True
                if bonds is not None and bond in bonds:
                    if key[0] in areas:
                        before.add(base)
                    if new_key[0] in areas:
                        after.add(base)
            count = row['count']
            projected = count + len(after) - len(before)
            if row.get('harmony') or count != len(before):
                uncertain = True
                continue
            if any((count >= threshold) != (projected >= threshold)
                   for threshold in row['thresholds'] if _number(threshold)):
                return True
        result = None if uncertain else False
        self.bond_crossings[source_key, target_key] = result
        return result

    def consequences(self, action):
        kind = action['type']
        source = action.get('source')
        target = action.get('to', action.get('target'))
        replacement = action.get('replace')
        result = dict.fromkeys(CONSEQUENCE_FIELDS)
        if kind in ('move', 'art', 'command', 'equip'):
            result.update(target_position=target, replacement_position=None)
        funds = self.own.get('funds')
        if kind == 'buy':
            slot = self.position_records.get(_position_key(source), {})
            price = slot.get('price')
            if _number(funds) and _number(price):
                result['balance'] = funds - price
            if slot.get('kind') == 'chess':
                public_rules = RULES.get(self.version)
                level = self.shop.get('level')
                if public_rules and _number(level):
                    result['promotion_tier'] = min(level + 1, public_rules[1])
                chess_id = slot.get('id')
                entry, _ = self.catalog_entry('chess', chess_id)
                if public_rules and entry.get('goldenId') and all(
                    isinstance(self.own.get(area), list) and all(_visibility(piece) in ('visible', 'empty')
                        for piece in self.own[area]) for area in ('hand', 'temp', 'board')
                ):
                    base = entry.get('baseId') or chess_id
                    stash = self.own.get('stashCount')
                    visible_stash = sum(piece is not None for piece in self.own['temp'])
                    known = all(ident is not None and (ident != base or golden is not None)
                                for ident, _, golden in self.chess_bases.values())
                    if known and (not _number(stash) or stash <= visible_stash):
                        copies = sum(1 for ident, _, golden in self.chess_bases.values()
                                     if ident == base and golden is False)
                        recipe = 2 if base == public_rules[0] else 3
                        result['merge_missing'] = max(0, recipe - copies)
        elif kind == 'levelUp':
            price = self.shop.get('upgradePrice')
            if _number(funds) and _number(price):
                result['balance'] = funds - price
                result['upgrade_gap'] = max(0, price - funds)
        elif kind == 'refresh':
            price = self.shop.get('refreshPrice')
            charges = self.shop.get('freeRefreshes')
            result['will_unfreeze'] = self.shop.get('frozen')
            if _number(funds) and _number(price):
                result['balance'] = funds - price
            if _number(charges):
                result['free_refreshes'] = max(0, charges - 1)
        elif kind == 'move':
            result['bond_crossing'] = self._bond_crossing(source, target)
        elif kind == 'equip':
            target_piece = self.position_records.get(_position_key(target), {})
            capacity = target_piece.get('equipCapacity', self.own.get('equipCapacity'))
            occupied = target_piece.get('items')
            allowed = target_piece.get('allowImplicitEquipReplace', self.own.get('allowImplicitEquipReplace'))
            if (type(capacity) is int and capacity > 0 and isinstance(occupied, list)
                    and all(_visibility(item) in ('visible', 'empty') for item in occupied)):
                used = [index for index, item in enumerate(occupied) if item is not None]
                if len(used) < capacity:
                    result['replaces_equipment'] = False
                elif replacement is not None:
                    key = _position_key(replacement)
                    if key is not None and key[1] in used and key[-1] == _position_key(target):
                        result.update(replaces_equipment=True, replacement_position=replacement)
                elif allowed is True:
                    position = {'area': 'equipment', 'owner': target, 'slot': used[0]}
                    result.update(replaces_equipment=True, replacement_position=position)
        return result

    def sample(self, history_mode, shuffled):
        rows, operations, pointers, all_consequences = [], [], [], []
        paths, diy_refs = [], []
        prefixes = [{}, {}, {}, {}]
        shared_diy_row = shared_diy_consequence = None
        board_visible = self.board_visible()
        for action in self.state.get('candidates') or ():
            kind = action['type']
            if kind == 'diyBring':
                if shared_diy_consequence is None:
                    shared_diy_consequence = self.consequences(action)
                consequence = shared_diy_consequence
            else:
                consequence = self.consequences(action)
            source = action.get('source') or {}
            target = action.get('to') or action.get('target') or {}
            source_key, target_key = _position_key(source), _position_key(target)
            option = action.get('bandId', action.get('idx'))
            if kind == 'diyBring' and 'slots' in action:
                option = 'confirm'
            slots = _entries(action.get('slots')) if kind == 'diyBring' else ()
            roster_refs = tuple(self.option_refs.get(('diyBring', i), -1) for i in slots)
            diy_refs.append(roster_refs + (-1,) * (DIY_PICK_LIMIT - len(roster_refs)))
            command = self.own.get('command') or {}
            target_type = command.get('targetType') if kind == 'command' else None
            terrain = _position_key(_position('tile', row=target.get('row'), col=target.get('col')))
            replacement = _position_key(action.get('replace') or consequence.get('replacement_position'))
            pointers.append((
                self.by_position.get(source_key, self.option_refs.get((kind, option), -1)),
                self.by_position.get(target_key, self.by_position.get(terrain, -1)),
                self.by_position.get(replacement, -1),
            ))
            scales = zip((consequence[key] for key in CONSEQUENCE_FIELDS), CONSEQUENCE_SCALES)
            source_visibility = self.position_records.get(source_key, {}).get('visibility')
            target_visibility = self.position_records.get(target_key, {}).get('visibility')
            source_occupied = source_visibility == 'visible' if source_visibility in ('visible', 'empty') else None
            target_occupied = target_visibility == 'visible' if target_visibility in ('visible', 'empty') else None
            if target_key and target_key[0] == 'board' and board_visible:
                if target_key not in self.position_records:
                    target_occupied = False
            if kind != 'diyBring' or shared_diy_row is None:
                row = (_one_hot(action.get('dir'), DIRS) + _one_hot(source.get('area'), AREAS)
                       + _one_hot(target.get('area'), AREAS) + _one_hot(target_type, TARGETS)
                       + _pairs(scales)
                       + _pairs(((source.get('row'), 15), (source.get('col'), 15),
                                 (target.get('row'), 15), (target.get('col'), 15),
                                 (source_occupied, 1), (target_occupied, 1),
                                 (action.get('ready', True) if kind == 'ready' else None, 1))))
                if kind == 'diyBring':
                    shared_diy_row = row
            else:
                row = shared_diy_row
            rows.append(row)
            operation = OP_INDEX[kind]
            operations.append(operation)
            path = [operation]
            source_branch = source_key if source_key is not None else (option, action.get('effectId'), action.get('ready'))
            if kind == 'diyBring' and option == 'confirm':
                source_branch = (option, tuple(sorted(action['slots'])))
            explicit_replacement = _position_key(action.get('replace'))
            for groups, branch in zip(prefixes, (source_branch, target_key, action.get('dir'), explicit_replacement)):
                key = (path[-1], branch)
                path.append(groups.setdefault(key, len(groups)))
            paths.append(tuple(path))
            all_consequences.append(consequence)
        return Sample(tuple(self.entities), tuple(self.ids), tuple(rows), tuple(operations),
                      tuple(pointers), _history(self.state, history_mode, shuffled),
                      tuple(all_consequences), tuple(paths), tuple(diy_refs),
                      any(operation == OP_INDEX['diyBring'] for operation in operations))
