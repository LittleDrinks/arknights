"""Few-shot AWR from public decision inputs and observed battle labels."""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
from math import isfinite, log
from typing import Any

import torch
from torch.nn import functional as F


@dataclass(frozen=True)
class AlignmentStep:
    sample: Any
    action: int
    round: int
    return_: float
    lp_loss: float | None = None
    passed: bool | None = None
    state: dict | None = None
    shuffled_history: tuple | None = None


@dataclass(frozen=True)
class StageResult:
    stage: str
    updates: int
    kl: float
    rejected_kl: float | None = None


def clipped_weights(advantages, *, beta):
    """Compute min(5, exp(A/beta)) without overflowing large advantages."""
    if not isfinite(beta) or beta <= 0:
        raise ValueError("AWR beta must be finite and positive")
    return (advantages.detach() / beta).clamp(max=log(5)).exp()


def joint_kl(reference_logp, aligned_logp):
    """KL(reference || aligned) over complete operation/target intents."""
    if reference_logp.shape != aligned_logp.shape:
        raise ValueError("Joint KL requires the same candidate support")
    support = torch.isfinite(reference_logp)
    reference = reference_logp[support].double()
    aligned = aligned_logp[support].double()
    return (reference.exp() * (reference - aligned)).sum().clamp_min(0)


def _batches(rows, batch_size):
    for start in range(0, len(rows), batch_size):
        yield rows[start:start + batch_size]


def _stage_parameters(model, stage, eligible):
    by_name = dict(model.named_parameters())
    if stage == "ids":
        return [by_name["id_delta.weight"]] if eligible else []
    prefix = ("value_head.", "aux_head.") if stage == "heads" else ("lora_",)
    return [parameter for name, parameter in by_name.items() if name.startswith(prefix)]


def _loss(output, batch, advantages, stage, beta):
    terms = []
    for index, (step, scale) in enumerate(batch):
        selected = output.log_probs[index][step.action]
        if stage == "heads":
            target = output.values.new_tensor(step.return_)
            term = F.mse_loss(output.values[index], target)
            if step.lp_loss is not None:
                term = term + F.smooth_l1_loss(output.aux[index, 0], target.new_tensor(step.lp_loss))
            if step.passed is not None:
                term = term + F.binary_cross_entropy_with_logits(
                    output.aux[index, 1], target.new_tensor(float(step.passed))
                )
        else:
            term = -clipped_weights(advantages[index], beta=beta) * selected
        terms.append(scale * term)
    return torch.stack(terms).sum()


@torch.no_grad()
def _replay(model, episodes, batch_size, policy, lookup):
    """Rebuild each decision using the policy's own prior-round predictions.

    Process equal-depth decisions together. The last prediction before each
    visible settlement is held fixed for all later views of that settlement.
    """
    from .policy import battle_prediction

    if policy is None:
        samples = [step.sample for episode in episodes for step in episode]
        reference = []
        for batch in _batches(samples, batch_size):
            output = model(batch)
            reference.extend(zip(output.log_probs, output.values))
        return reference

    predictions = [{} for _ in episodes]
    settled = [{} for _ in episodes]
    donors = [policy.select_donor(episode[0].state) for episode in episodes]
    outputs = [[] for _ in episodes]
    for depth in range(max(map(len, episodes))):
        pending = []
        for index, episode in enumerate(episodes):
            if depth >= len(episode):
                continue
            step = episode[depth]
            history = []
            for record in step.state.get("history") or ():
                round_no = record["round"]
                if round_no not in settled[index]:
                    settled[index][round_no] = predictions[index].pop(round_no, record.get("prediction"))
                history.append({**record, "prediction": settled[index][round_no]})
            state = {**step.state, "history": history}
            donor = donors[index] if step.shuffled_history is None else step.shuffled_history
            pending.append((index, step.round, policy.sample(state, lookup, shuffled_history=donor)))
        for batch in _batches(pending, batch_size):
            output = model([sample for _, _, sample in batch])
            for (index, round_no, _), logp, value, aux in zip(
                batch, output.log_probs, output.values, output.aux, strict=True
            ):
                outputs[index].append((logp, value))
                if round_no not in settled[index]:
                    predictions[index][round_no] = battle_prediction(aux)
    return [output for episode in outputs for output in episode]


def _mean_kl(rows, reference, updated):
    return sum(scale * float(joint_kl(old, new))
               for (_, scale), (old, _), (new, _) in zip(rows, reference, updated, strict=True))


def _round_weights(episodes):
    groups = [Counter(step.round for step in episode) for episode in episodes]
    rounds = sum(map(len, groups))
    return [(step, 1.0 / (rounds * counts[step.round]))
            for episode, counts in zip(episodes, groups) for step in episode]


def align(
    model, episodes, *, stages=("heads", "ids"), steps=8, lr=1e-3, beta=0.5,
    kl_limit=0.02, batch_size=32, new_id_rows=None, min_id_episodes=2, policy=None, lookup=None, reference_policy=None,
):
    """Update allowed parameters in place and return one report per stage.

    Each observed round has equal weight, with decisions averaged within the
    round. Advantages use the original frozen value prediction. KL also uses
    the original policy for every stage and restores the last accepted update
    before stopping when it exceeds the limit.
    """
    if not 0 < kl_limit <= 0.02 or not isfinite(lr) or lr <= 0 or not isfinite(beta) or beta <= 0:
        raise ValueError("Expected positive finite learning rate, beta and KL limit up to 0.02")
    if steps < 1 or batch_size < 1 or min_id_episodes < 2:
        raise ValueError("Expected positive step and batch counts, and at least two games per new ID")
    stages = tuple(stages)
    order = ("heads", "ids", "lora")
    if not stages or stages != tuple(stage for stage in order if stage in stages):
        raise ValueError("Stages are an ordered subset of heads, ids, lora")
    episodes = [tuple(episode) for episode in episodes]
    if not 10 <= len(episodes) <= 50 or any(not episode for episode in episodes):
        raise ValueError("AWR expects 10–50 nonempty episodes")

    if policy is None and any(len({step.round for step in ep}) > 1 for ep in episodes):
        raise ValueError("Multi-round AWR requires a policy and public decision states for feedback KL")
    if policy is not None:
        if policy.model is not model or any(step.state is None for ep in episodes for step in ep):
            raise ValueError("AWR replay requires the aligned policy and all public decision states")
        if any([step.round for step in ep] != sorted(step.round for step in ep) for ep in episodes):
            raise ValueError("AWR decision states must be in chronological order")

    rows = _round_weights(episodes)
    for step, _ in rows:
        invalid_action = type(step.action) is not int or step.action < 0
        invalid_loss = step.lp_loss is not None and (not isfinite(step.lp_loss) or step.lp_loss < 0)
        invalid_pass = step.passed is not None and type(step.passed) is not bool
        if invalid_action or not isfinite(step.return_) or invalid_loss or invalid_pass:
            raise ValueError("Invalid alignment action or return/battle target")

    covered = Counter()
    if "ids" in stages:
        for episode in episodes:
            covered.update({slot for step in episode for slot in step.sample.entity_ids if slot})
        table = model.id_delta.weight.detach()
        proposed = covered.keys() if new_id_rows is None else new_id_rows
        eligible = {
            slot for slot in proposed if 0 < slot < len(table)
            and covered[slot] >= min_id_episodes and not torch.any(table[slot])
        }
        keep_rows = torch.zeros(len(table), dtype=torch.bool, device=table.device)
        keep_rows[list(eligible)] = True
    else:
        eligible = set()

    training = model.training
    trainability = [(parameter, parameter.requires_grad) for parameter in model.parameters()]
    model.eval()
    reports = []
    try:
        reference = _replay(reference_policy.model if reference_policy else model, episodes, batch_size,
                            reference_policy or policy, lookup)
        for (step, _), (logp, _) in zip(rows, reference):
            if step.action >= len(logp) or not torch.isfinite(logp[step.action]):
                raise ValueError("Selected alignment action is outside the legal candidate support")
        advantages = torch.stack([value.new_tensor(step.return_) - value for (step, _), (_, value) in zip(rows, reference)])
        kl = 0.0
        if reference_policy is not None:
            kl = _mean_kl(rows, reference, _replay(model, episodes, batch_size, policy, lookup))
            if not isfinite(kl) or kl > kl_limit:
                return [StageResult("checkpoint", 0, 0.0, kl)]
        for stage in stages:
            parameters = _stage_parameters(model, stage, eligible)
            if not parameters:
                reports.append(StageResult(stage, 0, kl))
                continue
            selected = {id(parameter) for parameter in parameters}
            for parameter, _ in trainability:
                parameter.requires_grad_(id(parameter) in selected)
            optimizer = torch.optim.Adam(parameters, lr=lr)
            updates = 0
            rejected = None
            for _ in range(steps):
                prior = [parameter.detach().clone() for parameter in parameters]
                prior_lora = model.use_lora
                if stage == "lora":
                    model.use_lora = True
                optimizer.zero_grad(set_to_none=True)
                try:
                    for index, batch in enumerate(_batches(rows, batch_size)):
                        start = index * batch_size
                        output = model([step.sample for step, _ in batch])
                        _loss(output, batch, advantages[start:start + len(batch)], stage, beta).backward()
                    if stage == "ids":
                        parameters[0].grad[~keep_rows] = 0
                    optimizer.step()
                    updated = _replay(model, episodes, batch_size, policy, lookup)
                    candidate_kl = _mean_kl(rows, reference, updated)
                except BaseException:
                    with torch.no_grad():
                        for parameter, value in zip(parameters, prior):
                            parameter.copy_(value)
                    model.use_lora = prior_lora
                    raise
                if not isfinite(candidate_kl) or candidate_kl > kl_limit:
                    with torch.no_grad():
                        for parameter, value in zip(parameters, prior):
                            parameter.copy_(value)
                    model.use_lora = prior_lora
                    rejected = candidate_kl
                    break
                kl = candidate_kl
                updates += 1
            reports.append(StageResult(stage, updates, kl, rejected))
            if rejected is not None:
                break
    finally:
        model.train(training)
        for parameter, required in trainability:
            parameter.requires_grad_(required)
    return reports


def align_checkpoint(source, destination, episodes, *, lookup=None, new_ids=(), device="cpu", **options):
    """Align a portable checkpoint on projected decision records.

    A record has `state`, `action` (position intent or candidate index),
    `return_` and optionally `lp_loss`, `passed` and `shuffled_history`.
    New IDs are (version, lookup kind, ID) triples assigned to free residual
    rows. Only registered rows with cross-episode coverage are optimized.
    """
    from .features import ALIGNMENT_ID_START
    from .policy import load_checkpoint, save_checkpoint

    policy = load_checkpoint(source, device)
    id_map = policy.encoder.id_map
    used = set(id_map.values())
    free = iter(row for row in range(ALIGNMENT_ID_START, policy.model.id_delta.num_embeddings) if row not in used)
    additions = {}
    for entity in new_ids:
        key = tuple(entity)
        if len(key) != 3 or not all(isinstance(part, str) for part in key):
            raise ValueError("New entity IDs require (version, kind, ID) strings")
        if key not in id_map and key not in additions:
            row = next(free, None)
            if row is None:
                raise ValueError("No free ID residual slots")
            additions[key] = row
    reference = deepcopy(policy) if additions else None
    id_map.update(additions)
    encoded = []
    for episode in episodes:
        decisions = []
        for row in episode:
            state, action = row["state"], row["action"]
            if isinstance(action, dict):
                action = state["candidates"].index(action)
            sample = policy.sample(state, lookup, shuffled_history=row.get("shuffled_history"))
            participated = row.get("participated") is not False
            decisions.append(AlignmentStep(
                sample, action, state["round"], row["return_"],
                row.get("lp_loss") if participated else None, row.get("passed") if participated else None,
                state, row.get("shuffled_history"),
            ))
        encoded.append(decisions)
    options.setdefault("new_id_rows", additions.values())
    reports = align(policy.model, encoded, policy=policy, lookup=lookup,
                    reference_policy=reference, **options)
    residuals = policy.model.id_delta.weight.detach()
    for key, row in additions.items():
        if not torch.any(residuals[row]):
            del id_map[key]
    if reference is not None:
        batch = options.get("batch_size", 32)
        final_kl = _mean_kl(
            _round_weights(encoded),
            _replay(reference.model, encoded, batch, reference, lookup),
            _replay(policy.model, encoded, batch, policy, lookup),
        )
        if not isfinite(final_kl) or final_kl > options.get("kl_limit", 0.02):
            reports = [StageResult("checkpoint", 0, 0.0, final_kl)]
            policy = reference
    save_checkpoint(
        destination, policy.model, policy.encoder, history_mode=policy.history_mode,
        max_actions=policy.max_actions, history_bank=policy.history_bank,
    )
    return reports
