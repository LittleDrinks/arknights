"""Player-visible state and position intents shared by Stronghold and MAA backends."""

from collections import defaultdict
from hashlib import sha256
from itertools import combinations, product
import json
import math
from typing import Protocol


class PlayerSession(Protocol):
    """Decision-level interface for play(). Missing keys indicate a page was not shown.

    An explicit null in a slot is observed empty. An unreadable visible slot is
    {"visibility": "unknown"}. Position references are scoped to the current observation.
    Indexed positions use area/idx and board positions use area/row/col. An
    equipment position uses area="equipment", the owner's position, and a slot.
    The observation publishes available intents in candidates, which act accepts
    as-is. History contains up to three completed rounds.
    """

    def observe(self) -> dict: ...
    def act(self, intent: dict, *, prediction: dict | float | None = None) -> dict: ...
    def wait(self) -> dict: ...
    def lookup(self, query: dict) -> dict: ...


def _fields(names, **nested):
    return dict.fromkeys(names.split()) | nested


_ITEM = _fields("id", progress=_fields("current target label value max kind text"))
_PIECE = _fields("id kind golden tier count row col dir sellPrice skin equipCapacity "
                 "allowImplicitEquipReplace", items=[_ITEM], bonds=[None])
_OFFER = _fields("id kind price sold frozen")
_CARD = _fields("idx id kind name desc descRaw tier coin payout rounds enemyKey count price "
                "team tacticKind soldOut effectId cost selected")
_BOND = _fields("bondId count active tier layers tempLayers off harmony effectId countsHand "
                "permanentLayers temporaryLayers activeTier disabled",
                thresholds=[None])
_POSITION = _fields("area row col idx")
_REPLACEMENT = _fields("area slot", owner=_POSITION)
_INTENT = _fields("type idx dir effectId bandId ready agree", source=_POSITION, to=_POSITION,
                  target=_POSITION, replace=_REPLACEMENT, slots=[None])
_INTENT_TYPES = frozenset(
    "buy move equip command commandChoice bondGroup diyBring choice band reward refresh freeze "
    "levelUp sell destroy ready confirm wait art bandSkip reroll rerollSetup rerollVote cancelReroll".split()
)
_REQUIRED_INTENT_FIELDS = {
    "buy": ("source",), "move": ("source", "to"), "equip": ("source", "target"),
    "art": ("source", "target"), "command": ("effectId", "target"),
    "commandChoice": ("idx",), "bondGroup": ("idx",), "diyBring": ("slots",),
    "choice": ("idx",), "band": ("bandId",), "reward": ("idx",),
    "sell": ("source",), "destroy": ("source",), "rerollVote": ("agree",),
}
_PREDICTION = _fields("lp_loss passed")
_BATTLE_RECORD = _fields(
    "round lp_before lp_after lp_loss passed boss_damage_ratio completed participated learner_alive "
    "team_passed", prediction=_PREDICTION
)
_SHOP = _fields("level maxLevel upgradePrice refreshPrice freeRefreshes frozen specialRefresh "
                "specialRefreshArmed", slots=[_OFFER], layout=_fields("chess item"),
                rewardOffer=_fields("tier source label queued", slots=[_OFFER]))
_COMMAND = _fields("effectId bandId iconId type baseCost currentCost availType usesLeft cooldown "
                   "reason usable unlockType next targetType targetFilterType targetTip desc descRaw",
                   targets=[_POSITION])
_OWN = _fields(
    "seat alive lp funds bandId ready canReady deployCap deployCount stashCount equipCapacity "
    "allowImplicitEquipReplace",
    shop=_SHOP, board=[_PIECE], hand=[_PIECE], temp=[_PIECE], bonds=[_BOND],
    effects=[_fields("id name desc iconKind iconId counter counterText")],
    nextEnemies=[_fields("enemyKey count gate fly elite boss")],
    deployment=_fields("field", cells=[_fields("row col kind")]),
    personalChoice=_fields("round sourceItemId", cards=[_CARD]),
    command=_COMMAND, commandDraft=_fields("", cards=[_CARD]),
    diyBring=[None], diyBanned=[None], diySelection=[None],
    diyOptions=[_fields("id charId skillIndex uniEquipId tier disabled selected")],
)
_PUBLIC = _fields(
    "phase round lastRound modeId difficulty stageId bossId bossRound hiddenRound spRound teamLp "
    "bondDraw", factions=[None], disabledBonds=[None],
    drawnDisabledBonds=[None], bannedChess=[None],
    bondChoice=_fields("picked", groups=[[None]]),
    diyCheck=_fields("untimed", limits=_fields("1 2 3 4 5 6")),
    draft=_fields("untimed"),
    sp=_fields("family name desc eventId untimed", cards=[_CARD]),
    players=[_fields("seat alive lp bandId shopLevel boardCount ready status")],
    bossHp=_fields("hp max"),
)
_STATE = _fields("version season phase round terminal can_act", own=_OWN, public=_PUBLIC,
                 outcome=_fields("", team=_fields("victory roundsPassed hiddenReached "
                                                   "hiddenCleared reason teamLp"),
                                 learner=_fields("seat alive left victory roundsPassed "
                                                 "eliminatedRound lp bandId")))
_TEXT = _fields("id chessId baseId goldenId charId skillId garrisonId bandId bossId effectId "
                "uniEquipId subProfessionId name appellation desc description text effectName "
                "unlockDesc subProfessionName profession position eventTypeDesc skillType "
                "durationType spType", bonds=[None], garrisonIds=[None])
_TEXT_CONTAINERS = "trait skill skills talents module modules abilities".split()
_UNKNOWN = {"visibility": "unknown"}
_DIY_TIERS = {
    f"chess_char_{tier}_diy{index}_a": tier
    for tier in (5, 6) for index in range(1, 7)
}
# Public catalog IDs bearing the 奇术 label in the two pinned seasons.
_ART_IDS = {
    "act2autochess": frozenset(("chess_item_6_01_m", "chess_item_6_02_m", "chess_item_6_03_m")),
    "act3autochess@V3_1": frozenset(),
}
_EQUIP_CAPACITIES = {"act2autochess": {}, "act3autochess@V3_1": {
    "chess_char_5_22_a": 4, "chess_char_5_22_b": 6,
}}
_COPY_ART = "chess_item_6_02_m"
_JESSICA_SHIELD = "token_10032_jesca2_jckshd"
_FACING = {"UP": (1, 0), "RIGHT": (0, 1), "DOWN": (-1, 0), "LEFT": (0, -1)}


def _scalar(value):
    return value is None or type(value) in (str, int, bool) or (
        type(value) is float and math.isfinite(value)
    )


def _visibility(value):
    if isinstance(value, dict):
        if value.get("visible") is False or value.get("hidden") is True or value.get("isHidden") is True:
            return "off_page"
        if value.get("visibility") in ("unknown", "off_page"):
            return value["visibility"]
    return None


def _list(value):
    return value if isinstance(value, list) else ()


def _project(value, schema):
    if value is None:
        return None
    if visibility := _visibility(value):
        return {"visibility": visibility}
    if schema is None:
        return value if _scalar(value) else dict(_UNKNOWN)
    if isinstance(schema, list):
        if isinstance(value, list):
            return [_project(element, schema[0]) for element in value]
        return dict(_UNKNOWN)
    if not isinstance(value, dict):
        return dict(_UNKNOWN)
    return {key: _project(value[key], sub) for key, sub in schema.items() if key in value}


def board(row, col):
    return {"area": "board", "row": row, "col": col}


def slot(area, idx):
    return {"area": area, "idx": idx}


def _pieces(own):
    if _visibility(own):
        return
    for piece in _list(own.get("board")):
        if isinstance(piece, dict) and not _visibility(piece) and "row" in piece and "col" in piece:
            yield board(piece["row"], piece["col"]), piece
    for area in ("hand", "temp"):
        for idx, piece in enumerate(_list(own.get(area))):
            if isinstance(piece, dict) and not _visibility(piece) and "kind" in piece:
                yield slot(area, idx), piece


def _uids(own):
    return {piece["uid"]: position for position, piece in _pieces(own) if type(piece.get("uid")) is int}


def _diy_roster(own):
    roster = own.get("diy", {})
    if not isinstance(roster, dict) or _visibility(roster):
        return []
    return [item_id for item_id in sorted(roster) if item_id in _DIY_TIERS
            and isinstance(roster[item_id], dict) and not _visibility(roster[item_id])]


def _command_position(target, locations):
    if not isinstance(target, dict) or _visibility(target):
        return None
    if target.get("area") in ("board", "shop", "hand", "temp", "none"):
        return _project(target, _POSITION)
    if type(target.get("uid")) is int:
        return locations.get(target["uid"])
    if type(target.get("slot")) is int:
        return slot("shop", target["slot"])
    if type(target.get("row")) is int and type(target.get("col")) is int:
        return board(target["row"], target["col"])
    if not target:
        return {"area": "none"}
    return None


def project_state(raw):
    """Apply a field-by-field whitelist to each page, slot and result."""
    state = _project(raw, _STATE)
    source = raw.get("own") or {}
    own = state.get("own") or {}
    if not isinstance(source, dict) or own.get("visibility"):
        return state
    locations = _uids(source)
    if isinstance(source.get("diy"), dict):
        own["diyOptions"] = [
            {"id": item_id, "tier": _DIY_TIERS[item_id],
             **_project(source["diy"][item_id], _fields("charId skillIndex uniEquipId"))}
            for item_id in _diy_roster(source)
        ]
    for key in ("diyBanned", "diyBring"):
        if isinstance(own.get(key), list):
            own[key] = [item_id for item_id in own[key]
                        if isinstance(item_id, str) and item_id in _DIY_TIERS]
    if (isinstance(source.get("command"), dict) and
            isinstance(source["command"].get("targets"), list) and
            not own["command"].get("visibility")):
        targets = (_command_position(target, locations) for target in source["command"]["targets"])
        own["command"]["targets"] = [target for target in targets if target is not None]
    return state


def _readable_intent(value):
    if isinstance(value, dict):
        return not _visibility(value) and all(map(_readable_intent, value.values()))
    if isinstance(value, list):
        return all(map(_readable_intent, value))
    return _scalar(value)


def _valid_position(reference):
    if not isinstance(reference, dict):
        return False
    area = reference.get("area")
    if area in ("board", "tile"):
        return type(reference.get("row")) is int and type(reference.get("col")) is int
    if area in ("shop", "hand", "temp", "reward"):
        return type(reference.get("idx")) is int and reference["idx"] >= 0
    return area == "none"


def _valid_intent(row):
    if not isinstance(row, dict) or not isinstance(row.get("type"), str) or not _readable_intent(row):
        return False
    kind = row["type"]
    required = _REQUIRED_INTENT_FIELDS.get(kind, ())
    if kind not in _INTENT_TYPES or any(row.get(key) is None for key in required):
        return False
    if any(key in row and not _valid_position(row[key]) for key in ("source", "to", "target")):
        return False
    replace = row.get("replace")
    if replace is not None and (
        not isinstance(replace, dict) or replace.get("area") != "equipment"
        or not _valid_position(replace.get("owner")) or type(replace.get("slot")) is not int
        or replace["slot"] < 0
    ):
        return False
    return all(type(index) is int and index >= 0 for index in _list(row.get("slots")))


def sanitize_intent_state(raw):
    """Restrict an intent backend to the shared player-visible schema."""
    state = project_state(raw)
    if _visibility(state):
        return state
    meta = _fields("intent_protocol decision_count failure policy_failure budget_exhausted r15_entered",
                   candidates=[_INTENT])
    metadata = _project(raw, meta)
    if "candidates" in metadata:
        metadata["candidates"] = [
            row for row in _list(metadata["candidates"]) if _valid_intent(row)
        ]
    for key in ("history", "battle_records"):
        if key not in raw:
            continue
        records = []
        for original in _list(raw[key]):
            record = _project(original, _BATTLE_RECORD)
            if not isinstance(record, dict) or type(record.get("round")) is not int:
                continue
            prediction = original.get("prediction")
            if type(prediction) in (int, float) and math.isfinite(prediction):
                record["prediction"] = prediction
            records.append(record)
        metadata[key] = records
    return state | metadata


def intent_key(intent):
    return json.dumps(intent, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _decision_fingerprint(state, candidate_keys):
    visible = project_state(state)
    own = visible.get("own") or {}
    for key in ("board", "bonds", "effects", "diyOptions"):
        if isinstance(own.get(key), list):
            own[key].sort(key=intent_key)
    cells = (own.get("deployment") or {}).get("cells")
    if isinstance(cells, list):
        cells.sort(key=intent_key)
    visible["candidates"] = sorted(candidate_keys)
    return sha256(intent_key(visible).encode()).hexdigest()


def fingerprint(state):
    return _decision_fingerprint(state, map(intent_key, state.get("candidates", ())))


def _contains_high_ground_trait(value):
    if isinstance(value, str):
        return "可以放置于远程位" in value
    if isinstance(value, dict):
        return any(_contains_high_ground_trait(child) for child in value.values())
    return isinstance(value, list) and any(_contains_high_ground_trait(child) for child in value)


def _tile_allows(position, terrain):
    if terrain not in ("melee", "ranged"):
        return False
    return ((position != "MELEE" or terrain == "melee") and
            (position != "HIGH" or terrain == "ranged"))


def _shield_allows(piece, destination, owner_positions, *, swap_owner=None):
    if piece.get("id") != _JESSICA_SHIELD or piece.get("kind") != "token":
        return True
    owner = swap_owner or owner_positions.get(piece.get("ownerUid"))
    return owner is not None and (
        abs(destination["row"] - owner["row"]) + abs(destination["col"] - owner["col"]) == 1
    )


def _move_intents(own, pieces, domains, placement):
    occupied = {intent_key(position): piece for position, piece in pieces}
    owner_positions = {piece.get("uid"): position for position, piece in pieces
                       if position["area"] == "board" and piece.get("kind") == "chess"}
    deployment = own.get("deployment") or {}
    cells = _list(deployment.get("cells")) if not _visibility(deployment) else ()
    cells = {(cell["row"], cell["col"]): cell["kind"] for cell in cells
             if isinstance(cell, dict) and not _visibility(cell)
             and {"row", "col", "kind"} <= cell.keys()}
    placements = {piece.get("uid"): placement(piece) for _, piece in pieces
                  if piece.get("kind") in ("chess", "token") and cells}
    for source, piece in pieces:
        if piece.get("uid") not in domains.get("uid", []):
            continue
        if piece["kind"] != "item":
            for (row, col), terrain in cells.items():
                target = board(row, col)
                other = occupied.get(intent_key(target))
                if not _tile_allows(placements.get(piece.get("uid")), terrain):
                    continue
                owner_swap = (source if source["area"] == "board" and other
                              and piece.get("ownerUid") == other.get("uid") else None)
                if not _shield_allows(piece, target, owner_positions, swap_owner=owner_swap):
                    continue
                if source["area"] == "board" and other and source != target:
                    own_token = other.get("kind") == "token" and other.get("ownerUid") == piece.get("uid")
                    source_terrain = cells.get((source["row"], source["col"]))
                    if not own_token and (
                        not _tile_allows(placements.get(other.get("uid")), source_terrain)
                        or not _shield_allows(other, source, owner_positions)
                    ):
                        continue
                if source["area"] != "board":
                    if piece["kind"] == "token" and (other or piece.get("ownerUid") not in owner_positions):
                        continue
                    if (piece["kind"] == "chess" and
                            own.get("deployCount", 0) >= own.get("deployCap", math.inf) and
                            (other or {}).get("kind") != "chess"):
                        continue
                for direction in domains.get("dir", []):
                    if source != target or direction != piece.get("dir"):
                        yield {"type": "move", "source": source, "to": target, "dir": direction}
        area = "temp" if piece["kind"] == "item" and "temp" in domains else "hand"
        for idx in domains.get(area, []):
            target = slot(area, idx)
            other = occupied.get(intent_key(target))
            if source["area"] == "board" and other and other.get("kind") == "chess":
                source_terrain = cells.get((source["row"], source["col"]))
                if source_terrain and not _tile_allows(placements.get(other.get("uid")), source_terrain):
                    continue
            if source != target and (source["area"] != "board" or other is None
                                     or other.get("kind") != "item"):
                yield {"type": "move", "source": source, "to": target}


def _equipment_capacity(piece, own, version):
    public_capacity = piece.get("equipCapacity", own.get("equipCapacity"))
    if type(public_capacity) is int and public_capacity > 0:
        return public_capacity
    if public_capacity is None and version in _EQUIP_CAPACITIES:
        return _EQUIP_CAPACITIES[version].get(piece.get("id"), 2)
    return None


def _replacement_slots(holder, own, pieces, source, version):
    capacity = _equipment_capacity(holder, own, version)
    equipped = _list(holder.get("items"))
    visible = [(idx, item) for idx, item in enumerate(equipped)
               if isinstance(item, dict) and not _visibility(item) and isinstance(item.get("id"), str)]
    if capacity is None or len(visible) < capacity or any(_visibility(item) for item in equipped):
        return ()
    if source.get("golden") is True:
        return visible
    # A same-name current copy can combine before the selected item is removed.
    # If only a partial equipment page is visible, the replacement is unknown.
    source_id = source.get("id")
    if not isinstance(source_id, str):
        return ()
    for _, piece in pieces:
        if piece is not source and piece.get("kind") == "item" and piece.get("id") == source_id:
            return ()
        items = piece.get("items")
        if _visibility(items) or any(
            _visibility(item) or (isinstance(item, dict) and item.get("id") == source_id)
            for item in _list(items)
        ):
            return ()
    return visible


def _bindings(raw, state, placement):
    """Enumerate position intents with private native parameters held locally."""
    own = raw.get("own") or {}
    public = raw.get("public") or {}
    pieces = list(_pieces(own))
    locations = _uids(own)
    native_pieces = {intent_key(position): piece for position, piece in pieces}
    by_uid = {piece["uid"]: piece for _, piece in pieces if type(piece.get("uid")) is int}
    art_ids = _ART_IDS.get(state.get("version"), ())
    art_uids = {uid for uid, piece in by_uid.items() if piece.get("kind") == "item"
                and (piece.get("itemType") == "MAGIC" or piece.get("id") in art_ids)}
    draft = own.get("commandDraft") or {}
    descriptors = [descriptor for descriptor in _list(raw.get("actions"))
                   if isinstance(descriptor, dict) and not _visibility(descriptor)]
    for descriptor in descriptors:
        kind = descriptor.get("type")
        targets = descriptor.get("targets") or {}
        if _visibility(targets):
            continue
        if kind in ("freeze", "refresh", "levelUp", "bandSkip"):
            yield {"type": kind}, {"type": kind}
        elif kind == "infoReady":
            yield {"type": "confirm"}, {"type": "confirm"}
        elif kind == "ready" and True in targets.get("ready", []):
            yield {"type": "ready"}, {"type": "ready"}
        elif kind == "buy":
            for idx in targets.get("slot", []):
                yield {"type": kind, "source": slot("shop", idx)}, {"type": kind, "slot": idx}
        elif kind in ("bondGroup", "choice", "commandChoice", "reward"):
            for idx in targets.get("idx", []):
                intent = {"type": kind, "idx": idx}
                native = dict(intent)
                if kind == "commandChoice":
                    ids = targets.get("choiceId", [draft.get("id")])
                    if not ids or ids[0] is None:
                        continue
                    native["choiceId"] = ids[0]
                yield intent, native
        elif kind == "band":
            for band_id in targets.get("bandId", []):
                intent = {"type": kind, "bandId": band_id}
                yield intent, dict(intent)
        elif kind == "diyBring":
            options = state.get("own", {}).get("diyOptions", [])
            limits = targets.get("limits") or {}
            allowed = set(targets.get("slots", ()))
            by_tier = defaultdict(list)
            for idx, option in enumerate(options):
                tier = option["tier"]
                option["disabled"] = option["id"] not in allowed or not limits.get(str(tier), 0)
                if not option["disabled"]:
                    by_tier[tier].append(idx)
            per_tier = [
                [subset for size in range(min(len(indices), limits[str(tier)]) + 1)
                 for subset in combinations(indices, size)]
                for tier, indices in sorted(by_tier.items())
            ]
            for groups in product(*per_tier):
                selected = [idx for subset in groups for idx in subset]
                yield ({"type": kind, "slots": selected},
                       {"type": kind, "slots": [options[idx]["id"] for idx in selected]})
        elif kind in ("sell", "destroy"):
            for uid in targets.get("uid", []):
                if uid in locations:
                    yield {"type": kind, "source": locations[uid]}, {"type": kind, "uid": uid}
        elif kind == "command":
            if _visibility(own.get("command")):
                continue
            for effect_id in targets.get("effectId", []):
                for native_target in targets.get("target", []):
                    position = _command_position(native_target, locations)
                    if position is not None:
                        yield ({"type": kind, "effectId": effect_id, "target": position},
                               {"type": kind, "effectId": effect_id, "target": native_target})
        elif kind == "move":
            for intent in _move_intents(own, pieces, targets, placement):
                native = {"type": kind, "uid": native_pieces[intent_key(intent["source"])]["uid"],
                          "to": intent["to"]}
                if "dir" in intent:
                    native["dir"] = intent["dir"]
                yield intent, native
        elif kind == "equip":
            for item_uid in targets.get("itemUid", []):
                if item_uid not in locations or item_uid in art_uids:
                    continue
                for target_uid in targets.get("targetUid", []):
                    if target_uid not in locations:
                        continue
                    target = locations[target_uid]
                    source = locations[item_uid]
                    target_piece = native_pieces[intent_key(target)]
                    intent = {"type": kind, "source": source, "target": target}
                    native = {"type": kind, "itemUid": item_uid, "targetUid": target_uid}
                    yield intent, native
                    for idx, item in _replacement_slots(
                        target_piece, own, pieces, by_uid[item_uid], state.get("version")
                    ):
                        if item.get("uid") in targets.get("replaceUid", []):
                            replace = {"area": "equipment", "owner": target, "slot": idx}
                            yield ({**intent, "replace": replace},
                                   {**native, "replaceUid": item["uid"]})
        elif kind == "art":
            bounds = next((action.get("targets", {}).get("board") for action in descriptors
                           if action.get("type") == "move"), None)
            if not bounds:
                continue
            operators = {(position["row"], position["col"]) for position, piece in pieces
                         if position["area"] == "board" and piece.get("kind") == "chess"}
            for item_uid in targets.get("itemUid", []):
                if item_uid not in art_uids:
                    continue
                for row in range(bounds["rows"][0], bounds["rows"][1] + 1):
                    for col in range(bounds["cols"][0], bounds["cols"][1] + 1):
                        for direction in targets.get("dir", []):
                            if direction not in _FACING:
                                continue
                            if by_uid[item_uid].get("id") == _COPY_ART:
                                dr, dc = _FACING[direction]
                                if (row, col) not in operators and (row + dr, col + dc) not in operators:
                                    continue
                            yield ({"type": kind, "source": locations[item_uid],
                                    "target": board(row, col), "dir": direction},
                                   {"type": kind, "itemUid": item_uid, "row": row,
                                    "col": col, "dir": direction})
    # Untimed solo decisions have no meaningful wait action.
    if (public.get("deadline") or 0) > 0:
        yield {"type": "wait"}, {"type": "wait"}


def _text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return [_text(element) for element in value]
    if not isinstance(value, dict) or _visibility(value):
        return None
    text = _project(value, _TEXT)
    for key in _TEXT_CONTAINERS:
        if key in value:
            text[key] = _text(value[key])
    return text


def sanitize_lookup(raw):
    """Apply the public text schema without opening unreadable result pages."""
    visible = _project(raw, _fields("kind version season source"))
    if visible is None:
        return {"entries": []}
    entries = () if _visibility(visible) else _list(raw.get("entries"))
    visible["entries"] = [entry for value in entries if isinstance(entry := _text(value), dict)]
    return visible


_COMBAT = {"COMBAT", "UNITE", "FINAL_ASSAULT", "HIDDEN_CORE"}


def _public_lp(state, boss=False):
    if boss:
        pool = state.get("public", {}).get("teamLp")
        if type(pool) in (int, float):
            return pool
    lp = state.get("own", {}).get("lp")
    return lp if type(lp) in (int, float) else None


class StrongholdSession:
    """Adapt the native four-method game interface to one transition per decision."""

    def __init__(self, game, max_actions=512, *, max_waits=4096, initial_state=None):
        if max_actions < 1 or max_waits < 1:
            raise ValueError("Action and wait limits must be positive")
        self._game = game
        self._raw = initial_state
        self._placements = {}
        self.max_actions, self.max_waits = max_actions, max_waits
        self._attempts = 0
        self._state = None
        self._bindings = {}
        self._fingerprint = None
        self._previous_edge = None
        self._blocked = defaultdict(set)
        self._active_battle = None
        self._records = []
        self._predictions = {}
        self._r15_entered = False

    def _settle(self, state):
        battle = self._active_battle
        number = battle["round"]
        new_round = state.get("round", number) > number
        team = (state.get("outcome") or {}).get("team") or {}
        boss = battle["boss"]
        before = battle["lp_before"]
        after = _public_lp(state, boss)
        if new_round and boss and battle["boss_lp"] is not None:
            after = battle["boss_lp"]
        lost = max(0, before - after) if before is not None and after is not None else None
        if boss:
            hidden = number == battle["hidden_round"]
            passed = team.get("hiddenCleared") if hidden else (True if new_round else team.get("victory"))
        else:
            passed = lost == 0 if lost is not None else None
        progress = battle["boss_damage_ratio"]
        team_passed = passed if boss else None
        if team_passed is True:
            progress = 1.0
        prediction = self._predictions.pop(number, None)
        participated = battle["participated"]
        learner_alive = state.get("own", {}).get("alive")
        if not participated:
            before = after = lost = passed = prediction = None
        self._records.append({
            "round": number, "lp_before": before, "lp_after": after, "lp_loss": lost,
            "passed": passed, "prediction": prediction,
            "boss_damage_ratio": progress, "completed": True,
            "participated": participated, "learner_alive": learner_alive, "team_passed": team_passed,
        })
        self._active_battle = None

    def _capture(self, state):
        phase = state.get("phase")
        number = state.get("round", 0)
        public = state.get("public") or {}
        self._r15_entered |= number == public.get("hiddenRound", 15)
        battle = self._active_battle
        if battle and (state.get("terminal") or phase == "SETTLE" or number > battle["round"]):
            if state.get("terminal"):
                self._sample_boss(state, battle)
            self._settle(state)
            battle = None
        if phase in _COMBAT and number > 0:
            if battle is None:
                boss = phase in ("FINAL_ASSAULT", "HIDDEN_CORE")
                battle = {"round": number, "boss": boss,
                          "hidden_round": public.get("hiddenRound", 15),
                          "lp_before": _public_lp(state, boss),
                          "participated": state.get("own", {}).get("alive") is not False,
                          "boss_lp": None, "boss_damage_ratio": None}
                self._active_battle = battle
            self._sample_boss(state, battle)

    @staticmethod
    def _sample_boss(state, battle):
        if not battle["boss"]:
            return
        hp = (state.get("public") or {}).get("bossHp") or {}
        current, maximum = hp.get("hp"), hp.get("max")
        if type(current) in (int, float) and type(maximum) in (int, float) and maximum > 0:
            battle["boss_damage_ratio"] = min(1.0, max(0.0, 1 - current / maximum))
        battle["boss_lp"] = _public_lp(state, boss=True)

    def _advance(self, raw):
        for _ in range(self.max_waits):
            state = project_state(raw)
            self._capture(state)
            if state.get("terminal") or state.get("can_act"):
                return raw, state
            raw = self._game.wait()
        state = project_state(raw)
        self._capture(state)
        if state.get("terminal") or state.get("can_act"):
            return raw, state
        raise TimeoutError("No player decision after forced waits")

    def _placement(self, piece):
        piece_id = piece.get("id")
        if piece.get("kind") == "token" and piece_id == _JESSICA_SHIELD:
            return "MELEE"
        if piece.get("kind") == "token" and piece_id == "token_10068_kalts2_mtship":
            # The visible 战术锚点 talent describes this as high-ground only.
            return "HIGH"
        if piece.get("kind") != "chess" or not isinstance(piece_id, str):
            return None
        if piece_id in _DIY_TIERS or piece_id in (self._raw.get("own") or {}).get("standIns", ()):
            return None
        if piece_id not in self._placements:
            entry = next(iter(self.lookup({"kind": "chess", "id": piece_id})["entries"]), {})
            position = entry.get("position")
            if position == "MELEE" and _contains_high_ground_trait(entry.get("trait")):
                position = "ALL"
            self._placements[piece_id] = position
        return self._placements[piece_id]

    def _publish(self, raw, state, *, source=None, action=None, accepted=True, time_passage=False):
        self._raw = raw
        available = {}
        if not state.get("terminal"):
            available = {intent_key(intent): (intent, native)
                         for intent, native in _bindings(raw, state, self._placement)}
            own = state.get("own") or {}
            for _, piece in _pieces(own):
                if piece.get("kind") == "chess" and "equipCapacity" not in piece:
                    capacity = _equipment_capacity(piece, own, state.get("version"))
                    if capacity is not None:
                        piece["equipCapacity"] = capacity
        current = _decision_fingerprint(state, available)
        if time_passage:
            self._previous_edge = None
        elif source is not None:
            if not accepted or current == source:
                self._blocked[source].add(action)
            if accepted and current != source:
                if self._previous_edge and self._previous_edge[0] == current and self._previous_edge[2] == source:
                    self._blocked[source].add(action)
                    self._blocked[current].add(self._previous_edge[1])
                self._previous_edge = (source, action, current)

        self._bindings = {}
        if not state.get("terminal"):
            if self._attempts >= self.max_actions:
                state.update(terminal=True, can_act=False, failure="action_budget")
            else:
                self._bindings = {key: binding for key, binding in available.items()
                                  if key not in self._blocked[current]}
                if not self._bindings:
                    state.update(terminal=True, can_act=False, failure="no_candidates")
        if state.get("failure"):
            state["decision_count"] = self._attempts

        state["candidates"] = [intent for intent, _ in self._bindings.values()]
        state["history"] = self._records[-3:]
        state["battle_records"] = list(self._records)
        state["r15_entered"] = self._r15_entered
        self._state, self._fingerprint = state, current
        return state

    def observe(self):
        if self._state is None:
            raw = self._raw if self._raw is not None else self._game.observe()
            return self._publish(*self._advance(raw))
        return self._state

    def act(self, intent, *, prediction=None):
        self.observe()
        key = intent_key(intent)
        binding = self._bindings.get(key)
        if binding is None:
            return {"accepted": False, "state": self._state}
        if isinstance(prediction, dict):
            self._predictions[self._state["round"]] = _project(prediction, _fields("lp_loss passed"))
        elif type(prediction) in (int, float) and math.isfinite(prediction):
            self._predictions[self._state["round"]] = prediction
        self._attempts += 1
        _, native = binding
        if native["type"] == "wait":
            raw, accepted = self._game.wait(), True
        else:
            response = self._game.act(native)
            if (response.get("result") or {}).get("error") == "ADAPTER_ERROR":
                raise RuntimeError("Adapter execution failed")
            raw, accepted = response["state"], response["accepted"] is True
        state = self._publish(*self._advance(raw), source=self._fingerprint,
                              action=key, accepted=accepted, time_passage=intent["type"] == "wait")
        return {"accepted": accepted, "state": state}

    def wait(self):
        return self.act({"type": "wait"})["state"]

    def lookup(self, query):
        return sanitize_lookup(self._game.lookup(query))
