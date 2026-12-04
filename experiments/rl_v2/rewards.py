"""Episode reward from completed, publicly observable battles and terminal results."""
from math import isfinite


SHAPING_CAP = 0.30
BOSS_CAP = 0.15
EARLY_SURVIVAL = {1: 0.003, 2: 0.004, 3: 0.005, 4: 0.007, 5: 0.009, 6: 0.012}
WAVE_WEIGHT = {7: 0.006, 8: 0.008, 9: 0.010, 10: 0.012, 11: 0.014, 12: 0.025, 13: 0.025}
EARLY_CAP = 0.05


def _numeric(value):
    return type(value) in (int, float) and isfinite(value)


def _flag(value):
    return value if isinstance(value, bool) else None


class RewardTracker:
    """One idempotent reward ledger per episode.

    `replay` consumes prefix settlements and updates metrics without awarding
    rewards. An action budget failure has a return of -1.30 in staged mode,
    including shaping previously paid, and -1 in sparse mode.
    """

    def __init__(self, mode="staged", *, lp_safe=10, anneal=1.0, early_until=6):
        if mode not in {"sparse", "staged"}:
            raise ValueError(f"Unknown reward mode: {mode}")
        if not _numeric(lp_safe) or lp_safe <= 0 or not _numeric(anneal) or not 0 <= anneal <= 1:
            raise ValueError("Expected positive LP safety threshold and an annealing multiplier in [0, 1]")
        if early_until not in (5, 6):
            raise ValueError("Early LP safety period must end at round 5 or 6")
        self.mode = mode
        self.lp_safe = lp_safe
        self.anneal = anneal
        self.early_until = early_until
        self.seen = set()
        self.early_spent = 0.0
        self.intermediate_spent = 0.0
        self.intermediate_return = 0.0
        self.finished = False
        self.stats = {
            "r14_win": False, "r15_entered": False, "r15_cleared": False,
            "team_victory": False, "full_clear": False, "learner_alive": None,
            "policy_failure": False, "technical_failure": False, "round_passes": {},
        }

    def _battle(self, number, record):
        if number == 14 and record.get("team_passed") is True:
            self.stats["r14_win"] = True
        if number == 15:
            self.stats["r15_entered"] = True
        if record.get("participated") is False:
            return 0.0
        before, after = record.get("lp_before"), record.get("lp_after")
        lost = record.get("lp_loss")
        passed = _flag(record.get("passed"))
        if passed is not None:
            self.stats["round_passes"][number] = passed
            if number == 14 and passed:
                self.stats["r14_win"] = True
        survival = (EARLY_SURVIVAL.get(number, 0.0)
                    if record.get("participated") is True and _numeric(after) and after > 0 else 0.0)
        if number <= self.early_until and _numeric(after):
            if not _numeric(before) and _numeric(lost):
                before = after + max(0, lost)
            if _numeric(before):
                added_deficit = max(0, max(0, self.lp_safe - after) - max(0, self.lp_safe - before))
                penalty = min(EARLY_CAP - self.early_spent, EARLY_CAP * added_deficit / self.lp_safe)
                self.early_spent += penalty
                return survival - penalty
        if number in EARLY_SURVIVAL:
            return survival
        if number in WAVE_WEIGHT:
            weight = WAVE_WEIGHT[number]
            if passed is True:
                return weight
            if _numeric(lost) and lost > 0:
                return -weight * min(1, lost / self.lp_safe)
        if number in (14, 15):
            ratio = record.get("boss_damage_ratio")
            if _numeric(ratio):
                return (BOSS_CAP / 2) * min(1, max(0, ratio))
        return 0.0

    def step(self, state, *, failure=False, replay=False):
        """Consume newly settled rounds, then apply a terminal outcome once."""
        if self.finished:
            return 0.0
        policy_failure = bool(
            state.get("policy_failure") or state.get("budget_exhausted")
            or state.get("failure") in ("action_budget", "no_candidates")
        )
        if state.get("round") == 15 or state.get("r15_entered"):
            self.stats["r15_entered"] = True
        reward = 0.0
        records = state.get("battle_records", state.get("history", ()))
        for record in records:
            number = record.get("round")
            if type(number) is not int or number < 1 or number in self.seen or record.get("completed") is False:
                continue
            self.seen.add(number)
            # Prefixes also consume capped early deficit credit, so restarting
            # cannot earn the same early shaping budget twice.
            raw = self._battle(number, record)
            if self.mode == "staged" and not replay:
                scaled = raw * self.anneal
                magnitude = min(SHAPING_CAP - self.intermediate_spent, abs(scaled))
                self.intermediate_spent += magnitude
                reward += magnitude if scaled > 0 else -magnitude
        self.intermediate_return += reward
        if not (state.get("terminal") or failure or policy_failure):
            return reward

        self.finished = True
        outcome = state.get("outcome") or {}
        team = outcome.get("team") or {}
        learner = outcome.get("learner") or {}
        victory = team.get("victory") is True
        entered = self.stats["r15_entered"] or team.get("hiddenReached") is True
        cleared = team.get("hiddenCleared") is True
        rounds_passed = team.get("roundsPassed", 0)
        r14_win = self.stats["r14_win"] or (victory and _numeric(rounds_passed) and rounds_passed >= 14)
        failed = bool(failure or policy_failure or team.get("reason") == "error")
        full_clear = victory and (not entered or cleared) and not failed
        self.stats.update(
            r14_win=r14_win,
            r15_entered=entered or cleared,
            r15_cleared=cleared,
            team_victory=victory,
            full_clear=full_clear,
            learner_alive=_flag(learner.get("alive", (state.get("own") or {}).get("alive"))),
            policy_failure=policy_failure,
            technical_failure=failed and not policy_failure,
        )
        if replay:
            return 0.0
        if failed and self.mode == "staged":
            return reward - 1.0 - SHAPING_CAP - self.intermediate_return
        if full_clear:
            return reward + 1.0 - min(0.0, self.intermediate_return)
        return reward - 1.0
