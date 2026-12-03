"""Decision-time GAE and PPO objectives shared by training and probes."""
from dataclasses import dataclass
import math

import torch
from torch.nn import functional as F


@dataclass(frozen=True)
class GAEItem:
    actor: int
    episode: int
    reward: float
    value: float
    next_value: float
    boundary: str = "continue"


def gae(items, gamma=0.99, lam=0.95):
    """Time limits bootstrap the same episode; terminal/failure states are absorbing."""
    advantages = [0.0] * len(items)
    following = {}
    for index in reversed(range(len(items))):
        item = items[index]
        key = item.actor, item.episode
        bootstrap = 0.0 if item.boundary in {"terminal", "failure"} else item.next_value
        carry = following.get(key, 0.0) if item.boundary == "continue" else 0.0
        advantages[index] = item.reward + gamma * bootstrap - item.value + gamma * lam * carry
        following[key] = advantages[index]
    return advantages


def clipped_policy_loss(logp, old_logp, advantages, clip=0.2):
    ratio = (logp - old_logp).exp()
    return -torch.minimum(ratio * advantages, ratio.clamp(1 - clip, 1 + clip) * advantages).mean()


def entropy_floor(log_probs, candidate_types, floor):
    groups = {"buy", "band", "bondGroup", "command", "commandChoice"}
    penalties = []
    for row, kinds in zip(log_probs, candidate_types, strict=True):
        for kind in sorted(groups.intersection(kinds)):
            logits = row[[value == kind for value in kinds]]
            logits = logits[torch.isfinite(logits)]
            if logits.numel() > 1:
                conditional = logits.log_softmax(dim=0)
                entropy = -(conditional.exp() * conditional).sum() / math.log(len(logits))
                penalties.append((floor - entropy).relu())
    return torch.stack(penalties).mean() if penalties else log_probs[0].new_zeros(())


def auxiliary_loss(prediction, target):
    """Missing LP or passed labels mask their respective terms independently."""
    lp = target[:, 0].isfinite()
    passed = target[:, 1].isfinite()
    loss = prediction.new_zeros(())
    if lp.any():
        loss = loss + F.smooth_l1_loss(prediction[lp, 0], target[lp, 0])
    if passed.any():
        loss = loss + F.binary_cross_entropy_with_logits(prediction[passed, 1], target[passed, 1])
    return loss
