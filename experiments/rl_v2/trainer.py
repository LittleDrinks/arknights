"""Self-generated rollouts, batched PPO, frozen evaluation, and policy export.

Run with python -m experiments.rl_v2.trainer --help.
"""
from collections import Counter, deque
from copy import deepcopy
from dataclasses import dataclass, field
import argparse
import json
import math
from pathlib import Path
import random
import time

from .actors import ActorPool, replay_fingerprint


class ActorFailure(RuntimeError):
    """An actor transport failed before its next state could be trusted."""


@dataclass
class Episode:
    serial: int
    config: dict
    state: dict
    reward: object
    drop_ids: bool
    donor: tuple
    replayed: bool
    initial_fingerprint: str | None = None
    trace: list = field(default_factory=list)
    anchors: dict = field(default_factory=dict)


@dataclass
class Decision:
    actor: int
    episode: int
    round: int
    sample: object
    action: int
    types: tuple
    logp: float
    value: float
    reward: float = 0.0
    boundary: str = "continue"
    next_value: float = 0.0
    aux: tuple = (math.nan, math.nan)


def _visible_noise(state, rng, probability):
    if not probability:
        return state
    visible = deepcopy(state)
    for record in visible.get("history", ()):
        for key in ("lp_loss", "passed", "prediction"):
            if key in record and rng.random() < probability:
                record[key] = None
    own = visible.get("own", {})
    for field in ("bonds",):
        if field in own and rng.random() < probability:
            del own[field]
    return visible


class Rollouts:
    def __init__(self, pool, policy, config, *, seed=1, reward_mode="staged",
                 restart_ratio=0.0, observation_noise=0.0, domain_modes=(),
                 replay_strategy="failure", anneal_wins=0.0, evaluation=False):
        self.pool, self.policy, self.config = pool, policy, config
        self.rng = random.Random(seed)
        self.seed = seed
        self.reward_mode, self.restart_ratio = reward_mode, restart_ratio
        self.observation_noise, self.domain_modes = observation_noise, tuple(domain_modes)
        self.replay_strategy, self.evaluation = replay_strategy, evaluation
        self.anneal_wins = anneal_wins
        self.active = {}
        self.results = []
        self.completed_history = deque(maxlen=64)
        self.completed_history.extend(policy.history_bank)
        self.prefixes = deque(maxlen=256)
        self.serial = 0
        self.decisions = 0
        self.flows = Counter()
        self.openings = Counter()

    def _lookup(self, actor):
        def lookup(query):
            success, result = self.pool.exchange("lookup", {actor: query})[actor]
            if not success:
                raise ActorFailure(result)
            return result
        return lookup

    def _reset(self, actors):
        from .rewards import RewardTracker

        requests = {}
        for offset, actor in enumerate(actors):
            config = dict(self.config)
            if self.evaluation:
                config["seed"] = 90001 + (self.seed + self.serial + offset) % 10000
            else:
                # Development seeds stay entirely below the sealed range.
                config["seed"] = self.rng.randrange(1, 90001)
            if self.domain_modes:
                config["modeId"] = self.rng.choice(self.domain_modes)
                config.pop("difficulty", None)
            prefix = ()
            if self.prefixes and self.rng.random() < self.restart_ratio:
                replay_config, prefix, initial = self.rng.choice(self.prefixes)
                requests[actor] = replay_config, prefix, config, initial
            else:
                requests[actor] = config, prefix, config, None
        natural = [result for result in self.results[-64:] if not result.get("restart")]
        rate = sum(bool(result.get("full_clear")) for result in natural) / max(1, len(natural))
        anneal = max(0.0, 1.0 - rate / self.anneal_wins) if self.anneal_wins else 1.0
        for actor, (ok, reply) in self.pool.exchange("reset", requests).items():
            replay_config, prefix, natural_config, _ = requests[actor]
            self.serial += 1
            if not ok:
                self.results.append({"technical_failure": True, "restart": bool(prefix),
                                     "error": reply, "seed": replay_config["seed"]})
                continue
            state, replayed = reply
            config = replay_config if replayed else natural_config
            reward = RewardTracker(mode=self.reward_mode, anneal=anneal)
            reward.step(state, replay=True)
            if self.evaluation:
                donor = self.policy.select_donor(state)
            else:
                donor = self.rng.choice(tuple(self.completed_history)) if self.completed_history else ()
            episode = Episode(self.serial, config, state, reward,
                              not self.evaluation and self.rng.random() < 0.5, donor, replayed)
            if self.restart_ratio and not replayed and not state["terminal"]:
                episode.initial_fingerprint = replay_fingerprint(state)
            self.active[actor] = episode
            if state["terminal"]:
                self._finish(actor)

    def _finish(self, actor, *, error=None):
        episode = self.active.pop(actor)
        stats = dict(episode.reward.stats)
        stats["restart"] = episode.replayed
        stats["seed"] = episode.config["seed"]
        stats["round_reached"] = episode.state.get("round", 0)
        if error is not None:
            stats.update(technical_failure=True, error=error)
        self.results.append(stats)
        if stats["technical_failure"]:
            return
        own = episode.state.get("own") or {}
        band = own.get("bandId")
        bonds = own.get("bonds")
        if band and not episode.replayed:
            active = tuple(sorted(bond["bondId"] for bond in bonds or ()
                                  if isinstance(bond, dict) and bond.get("active")
                                  and not bond.get("off") and "bondId" in bond))
            self.flows[json.dumps([band, active], ensure_ascii=False)] += 1
        history = tuple(episode.state.get("battle_records", ()))
        if history and not self.evaluation:
            self.completed_history.append(history)
        if not self.evaluation and not episode.replayed and self.restart_ratio:
            failed = not stats.get("full_clear")
            if self.replay_strategy == "uniform" and len(episode.trace) > 1:
                cut = self.rng.randrange(1, len(episode.trace))
            elif self.replay_strategy == "failure" and failed and episode.anchors:
                cut = episode.anchors[max(episode.anchors)]
            else:
                cut = 0
            if cut:
                self.prefixes.append((episode.config, tuple(episode.trace[:cut]), episode.initial_fingerprint))

    def _sample(self, actor, episode):
        visible = _visible_noise(episode.state, self.rng, self.observation_noise)
        return self.policy.sample(visible, self._lookup(actor), drop_ids=episode.drop_ids,
                                  shuffled_history=episode.donor)

    def _fail(self, actor, error, failed):
        episode = self.active[actor]
        failed.add((actor, episode.serial))
        episode.reward.step(episode.state, failure=True)
        self._finish(actor, error=error)

    def _sample_batch(self, actors, failed):
        samples = {}
        for actor in actors:
            try:
                samples[actor] = self._sample(actor, self.active[actor])
            except ActorFailure as exc:
                self._fail(actor, str(exc), failed)
        return samples

    def _wave(self, actors, failed, *, greedy=False):
        import torch
        from .policy import battle_prediction

        batch = self._sample_batch(actors, failed)
        if not batch:
            return [], {}
        actors = list(batch)
        samples = list(batch.values())
        current = [self.active[actor] for actor in actors]
        with torch.no_grad():
            out = self.policy.model(samples)
        picks = [int(row.argmax() if greedy else torch.multinomial(row.exp(), 1).item())
                 for row in out.log_probs]
        actions = {actor: ep.state["candidates"][pick]
                   for actor, ep, pick in zip(actors, current, picks, strict=True)}
        predictions = dict(zip(actors, map(battle_prediction, out.aux), strict=True))
        replies = self.pool.exchange("act", {i: (a, predictions[i]) for i, a in actions.items()})
        decisions, completed = [], {}
        for row, (actor, episode, pick) in enumerate(zip(actors, current, picks, strict=True)):
            ok, reply = replies[actor]
            if not ok:
                self._fail(actor, reply, failed)
                continue
            state = episode.state
            episode.state = after = reply["state"]
            reward = episode.reward.step(after)
            if episode.reward.stats["technical_failure"]:
                self._fail(actor, "Engine reported an error", failed)
                continue
            round_no = state.get("round") or 0
            decision = Decision(actor, episode.serial, round_no, samples[row], pick,
                                tuple(a["type"] for a in state["candidates"]),
                                float(out.log_probs[row][pick]), float(out.values[row]), reward=reward)
            if round_no in {3, 6, 9, 13, 14}:
                episode.anchors.setdefault(round_no, len(episode.trace))
            intent = actions[actor]
            if self.restart_ratio and not episode.replayed:
                episode.trace.append((intent, reply["accepted"], predictions[actor], replay_fingerprint(after)))
            if intent["type"] in {"band", "bondGroup"} and reply["accepted"] and not episode.replayed:
                key = json.dumps(intent, sort_keys=True)
                self.openings[key] += 1
            for record in after.get("battle_records", after.get("history", ())):
                completed[episode.serial, record.get("round")] = record
            if after["terminal"]:
                decision.boundary = "terminal"
                self._finish(actor)
            decisions.append(decision)
        self.decisions += len(decisions)
        return decisions, completed

    def collect(self, steps_per_actor):
        import torch

        self.policy.model.eval()
        items, labels, failed = [], {}, set()
        actors = range(self.pool.size)
        last = {}
        for _ in range(steps_per_actor):
            self._reset([actor for actor in actors if actor not in self.active])
            wave, completed = self._wave(sorted(self.active), failed)
            labels.update(completed)
            for item in wave:
                previous = last.get(item.actor)
                if previous and previous.episode == item.episode and previous.boundary == "continue":
                    previous.next_value = item.value
                last[item.actor] = item
            items.extend(wave)
        live = sorted(self.active)
        if live:
            # Bootstrap a visible continuation without advancing the episode RNG.
            rng_state = self.rng.getstate()
            try:
                samples = self._sample_batch(live, failed)
                if samples:
                    with torch.no_grad():
                        out = self.policy.model(list(samples.values()))
                    for actor, value in zip(samples, out.values, strict=True):
                        last[actor].next_value = float(value)
                        last[actor].boundary = "truncated"
            finally:
                self.rng.setstate(rng_state)
        items = [item for item in items if (item.actor, item.episode) not in failed]
        for item in items:
            record = labels.get((item.episode, item.round))
            if record and record.get("participated", True) is True:
                item.aux = tuple(math.nan if record.get(key) is None else float(record[key])
                                 for key in ("lp_loss", "passed"))
        return items

    def evaluate(self, games):
        self.policy.model.eval()
        while len(self.results) < games:
            free = [actor for actor in range(self.pool.size) if actor not in self.active]
            self._reset(free[:max(0, games - len(self.results) - len(self.active))])
            if self.active:
                self._wave(sorted(self.active), set(), greedy=True)
        return self.metrics()

    def metrics(self):
        total = len(self.results)
        natural = [stats for stats in self.results if not stats.get("restart")]
        restarts = [stats for stats in self.results if stats.get("restart")]
        natural_wins = sum(bool(stats.get("full_clear")) for stats in natural)
        restart_successes = sum(bool(stats.get("full_clear")) for stats in restarts)
        keys = ("team_victory", "full_clear", "learner_alive", "r14_win", "r15_entered",
                "r15_cleared", "technical_failure", "policy_failure", "restart")
        counts = {key: sum(bool(stats.get(key)) for stats in self.results) for key in keys}
        natural_counts = {key: sum(bool(stats.get(key)) for stats in natural) for key in keys}
        denominator = max(1, len(natural))
        rounds = Counter()
        for stats in natural:
            passes = stats.get("round_passes", ())
            rounds.update(int(r) for r in (passes if not isinstance(passes, dict) else
                                           [r for r, passed in passes.items() if passed]))
        reached = Counter(stats.get("round_reached", 0) for stats in natural)
        reach_rates = {r: sum(n for highest, n in reached.items() if highest >= r) / denominator
                       for r in range(1, 16)}
        n = sum(self.flows.values())
        diversity = math.exp(-sum(x / n * math.log(x / n) for x in self.flows.values())) if n else 0.0
        return {"games": total, "decisions": self.decisions, "counts": counts,
                "natural_wins": natural_wins, "natural_games": len(natural),
                "natural_win_rate": natural_wins / denominator,
                "restart_successes": restart_successes, "restart_games": len(restarts),
                "restart_success_rate": restart_successes / max(1, len(restarts)),
                "natural_counts": natural_counts,
                "rates": {key: value / denominator for key, value in natural_counts.items()},
                "no_loss_round_rates": {r: rounds[r] / denominator for r in range(1, 14)},
                "round_reach_rates": reach_rates,
                "stage_pass_rates": {3: reach_rates[4], 6: reach_rates[7], 9: reach_rates[10],
                                     13: reach_rates[14], 14: natural_counts["r14_win"] / denominator,
                                     15: natural_counts["r15_cleared"] / denominator},
                "effective_archetypes": diversity, "archetypes": dict(self.flows),
                "opening_choices": dict(self.openings)}


def update(model, optimizer, items, *, epochs=1, minibatch=32, entropy=0.01,
           floor=0.0, gamma=1.0, lam=1.0):
    import torch
    from torch.nn import functional as F
    from .ppo import GAEItem, auxiliary_loss, clipped_policy_loss, entropy_floor, gae

    failed = {(item.actor, item.episode) for item in items if item.boundary == "failure"}
    items = [item for item in items if (item.actor, item.episode) not in failed]
    if not items:
        return None
    # Undiscounted returns keep delayed budget failure below any natural loss.
    advantages = gae([GAEItem(i.actor, i.episode, i.reward, i.value, i.next_value, i.boundary)
                      for i in items], gamma, lam)
    device = next(model.parameters()).device
    advantage = torch.tensor(advantages, device=device)
    returns = advantage + torch.tensor([i.value for i in items], device=device)
    old = torch.tensor([i.logp for i in items], device=device)
    aux = torch.tensor([i.aux for i in items], device=device)
    if advantage.std(unbiased=False) > 1e-8:
        advantage = (advantage - advantage.mean()) / advantage.std(unbiased=False)
    model.train()
    losses = []
    for _ in range(epochs):
        for indices in torch.randperm(len(items)).split(minibatch):
            batch = [items[j] for j in indices.tolist()]
            out = model([item.sample for item in batch])
            logp = torch.stack([row[item.action] for row, item in zip(out.log_probs, batch, strict=True)])
            loss = (
                clipped_policy_loss(logp, old[indices], advantage[indices])
                + 0.5 * F.mse_loss(out.values, returns[indices])
                - entropy * out.entropy.mean()
                + 0.1 * auxiliary_loss(out.aux, aux[indices])
            )
            if floor:
                loss = loss + 0.1 * entropy_floor(out.log_probs, [item.types for item in batch], floor)
            optimizer.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0, error_if_nonfinite=True)
            optimizer.step()
            losses.append(float(loss.detach()))
    return sum(losses) / len(losses)


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--version", default="act3autochess@V3_1",
                        choices=("act2autochess", "act3autochess@V3_1"))
    result.add_argument("--mode", default="solo", type=str.lower, choices=("solo", "coop"))
    result.add_argument("--difficulty", type=str.upper, choices=("NORMAL", "HARD", "ABYSS", "FUNNY"))
    result.add_argument("--mode-id")
    result.add_argument("--num-actors", type=int, default=4)
    result.add_argument("--device", choices=("cpu", "cuda"), default="cpu")
    result.add_argument("--tmp-dir", default="/tmp")
    result.add_argument("--reward-mode", choices=("sparse", "staged"), default="staged")
    result.add_argument("--anneal-wins", type=float, default=0.0,
                        help="Optional full-clear rate at which staged shaping reaches zero")
    result.add_argument("--feature-cache", type=Path,
                        help="Local torch file containing FeatureEncoder.state_dict()")
    result.add_argument("--history-mode", choices=("true", "none", "shuffled"), default="true")
    result.add_argument("--resume-ckpt", type=Path)
    result.add_argument("--entropy-floor", type=float, default=0.4)
    result.add_argument("--restart-ratio", type=float, default=0.0)
    result.add_argument("--restart-strategy", choices=("failure", "uniform"), default="failure")
    result.add_argument("--domain-rand", action="append", default=[], metavar="MODE_ID",
                        help="Repeat for explicit alternate adapter reset configurations")
    result.add_argument("--observation-noise", type=float, default=0.0)
    result.add_argument("--updates", type=int, default=10)
    result.add_argument("--steps-per-actor", type=int, default=32)
    result.add_argument("--ppo-epochs", type=int, default=2)
    result.add_argument("--minibatch", type=int, default=32)
    result.add_argument("--lr", type=float, default=3e-4)
    result.add_argument("--max-actions", type=int, default=512)
    result.add_argument("--eval-games", type=int, default=4)
    result.add_argument("--seed", type=int, default=1)
    result.add_argument("--output", type=Path, required=True)
    return result


def run(args):
    import torch
    from .features import FeatureEncoder
    from .model import EntityTransformer
    from .policy import PortablePolicy, export_policy, load_checkpoint, save_checkpoint

    if args.device == "cuda" and not torch.cuda.is_available():
        raise RuntimeError("CUDA requested but PyTorch cannot initialize CUDA in this environment")
    if not all(0 <= x <= 1 for x in (args.restart_ratio, args.observation_noise, args.entropy_floor, args.anneal_wins)):
        raise ValueError("Restart, noise and entropy floor must be in 0..1")
    if min(args.updates, args.steps_per_actor, args.ppo_epochs, args.minibatch, args.max_actions) < 1:
        raise ValueError("Update, batch and action counts must be positive")
    torch.set_num_threads(1)
    torch.manual_seed(args.seed)
    args.output.mkdir(parents=True, exist_ok=False)
    config = {"version": args.version, "mode": args.mode}
    if args.difficulty or not args.mode_id:
        config["difficulty"] = args.difficulty or "NORMAL"
    if args.mode_id:
        config["modeId"] = args.mode_id
    if args.resume_ckpt:
        policy = load_checkpoint(args.resume_ckpt, args.device)
        policy.history_mode, policy.max_actions = args.history_mode, args.max_actions
    else:
        policy = PortablePolicy(EntityTransformer().to(args.device), FeatureEncoder(),
                                args.history_mode, args.max_actions)
    if args.feature_cache:
        policy.encoder.load_state_dict(torch.load(args.feature_cache, map_location="cpu", weights_only=True))
    optimizer = torch.optim.AdamW(policy.model.parameters(), lr=args.lr)
    started = time.monotonic()
    with ActorPool(args.num_actors, args.tmp_dir, args.max_actions) as pool:
        rollout = Rollouts(pool, policy, config, seed=args.seed, reward_mode=args.reward_mode,
                           restart_ratio=args.restart_ratio, observation_noise=args.observation_noise,
                           domain_modes=args.domain_rand, replay_strategy=args.restart_strategy,
                           anneal_wins=args.anneal_wins)
        for iteration in range(args.updates):
            items = rollout.collect(args.steps_per_actor)
            loss = update(policy.model, optimizer, items, epochs=args.ppo_epochs,
                          minibatch=args.minibatch, floor=args.entropy_floor)
            print(json.dumps({"update": iteration + 1, "loss": loss, **rollout.metrics()}), flush=True)
        metrics = rollout.metrics()
        policy.history_bank = tuple(rollout.completed_history)
    elapsed = time.monotonic() - started
    metrics.update(decisions_s=metrics["decisions"] / elapsed, games_h=3600 * metrics["games"] / elapsed)
    checkpoint = args.output / "checkpoint.pt"
    save_checkpoint(checkpoint, policy.model, policy.encoder, history_mode=args.history_mode,
                    max_actions=args.max_actions, history_bank=policy.history_bank)
    export_policy(args.output / "export", checkpoint)
    if args.eval_games > 0:
        frozen = load_checkpoint(checkpoint, args.device)
        with ActorPool(min(args.num_actors, args.eval_games), args.tmp_dir, args.max_actions) as pool:
            evaluation = Rollouts(pool, frozen, config, seed=90001, reward_mode="sparse", evaluation=True)
            start_eval = time.monotonic()
            summary = evaluation.evaluate(args.eval_games)
            eval_seconds = time.monotonic() - start_eval
            summary.update(decisions_s=summary["decisions"] / eval_seconds,
                           games_h=3600 * summary["games"] / eval_seconds)
            metrics["frozen_eval"] = summary
    (args.output / "metrics.json").write_text(json.dumps(metrics, indent=2) + "\n")
    print(json.dumps(metrics), flush=True)
    return metrics


if __name__ == "__main__":
    run(parser().parse_args())
