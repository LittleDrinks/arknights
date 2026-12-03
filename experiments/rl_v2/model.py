"""Set encoder and hierarchical pointer distribution shared across game versions."""
from __future__ import annotations

from dataclasses import dataclass
import math

import torch
from torch import nn
from torch.nn import functional as F

from .features import CANDIDATE_WIDTH, DIY_PICK_LIMIT, ENTITY_WIDTH, HISTORY_WIDTH, ID_SLOTS, OPERATIONS

WIDTH = 96
HEADS = 4


def _batched_joint(operation_logits, target_logits, groups, valid):
    safe_targets = target_logits.masked_fill(~valid, -torch.inf)
    group_max = torch.full_like(operation_logits, -torch.inf)
    group_max.scatter_reduce_(1, groups, safe_targets.detach(), 'amax', include_self=True)
    group_present = torch.isfinite(group_max)
    group_max = group_max.masked_fill(~group_present, 0)
    centered = safe_targets - group_max.gather(1, groups)
    masses = torch.zeros_like(operation_logits).scatter_add(1, groups, centered.exp())
    target_log_probs = centered - masses.clamp_min(1).log().gather(1, groups)
    # A value-only row can have no actions. Give its temporary softmax a finite input.
    masked_operations = operation_logits.masked_fill(~group_present, -torch.inf)
    masked_operations = masked_operations.masked_fill(~group_present.any(dim=1, keepdim=True), 0)
    operation_log_probs = masked_operations.log_softmax(dim=1)
    joint = operation_log_probs.gather(1, groups) + target_log_probs
    return joint.masked_fill(~valid, -torch.inf)


def joint_log_probs(operation_logits, target_logits, groups, valid=None):
    """Return log P(operation) + log P(target | operation) for each legal row."""
    group_tensor = torch.as_tensor(groups, device=target_logits.device, dtype=torch.long)
    valid_tensor = (torch.ones_like(group_tensor, dtype=torch.bool) if valid is None else
                    torch.as_tensor(valid, device=target_logits.device, dtype=torch.bool))
    return _batched_joint(operation_logits[None], target_logits[None],
                          group_tensor[None], valid_tensor[None])[0]


def _prefix_policy(operation_logits, leaf_scores, paths, valid):
    batch, actions, stages = leaf_scores.shape
    if not actions:
        return leaf_scores.new_empty((batch, 0)), operation_logits.new_zeros(batch)
    # Each stage assigns one score per distinct child prefix. Mean reduction gives
    # a child with many legal continuations the same mass as a singleton at zero logits.
    children = paths[..., 1:].transpose(1, 2)
    parents = paths[..., :-1].transpose(1, 2)
    enabled = valid[:, None, :].expand(-1, stages, -1)
    width = max(actions, operation_logits.shape[-1])
    scores = leaf_scores.transpose(1, 2).masked_fill(~enabled, 0.)
    shape = (batch, stages, width)
    counts = scores.new_zeros(shape).scatter_add_(2, children, enabled.to(scores.dtype))
    child_score = scores.new_zeros(shape).scatter_add_(2, children, scores)
    child_score = (child_score / counts.clamp_min(1)).masked_fill(counts == 0, -torch.inf)
    child_parent = paths.new_zeros(shape)
    child_parent.scatter_reduce_(2, children, parents.masked_fill(~enabled, 0), 'amax', include_self=True)
    parent_max = scores.new_full(shape, -torch.inf)
    parent_max.scatter_reduce_(2, child_parent, child_score.detach(), 'amax', include_self=True)
    parent_max = parent_max.masked_fill(~parent_max.isfinite(), 0.)
    centered = child_score - parent_max.gather(2, child_parent)
    parent_mass = scores.new_zeros(shape).scatter_add_(2, child_parent, centered.exp())
    conditional = centered - parent_mass.clamp_min(1).log().gather(2, child_parent)
    selected = conditional.gather(2, children).masked_fill(~enabled, 0.).sum(dim=1)
    roots = paths[..., 0]
    root_active = torch.zeros_like(operation_logits, dtype=torch.long)
    root_active.scatter_add_(1, roots, valid.long())
    operation_logits = operation_logits.masked_fill(root_active == 0, -torch.inf)
    operation_logits = operation_logits.masked_fill(~valid.any(1, keepdim=True), 0.)
    joint = operation_logits.log_softmax(dim=1).gather(1, roots) + selected
    safe_joint = joint.masked_fill(~valid, 0.)
    entropy = -(safe_joint.exp() * safe_joint).sum(dim=1)
    return joint.masked_fill(~valid, -torch.inf), entropy


def hierarchical_log_probs(operation_logits, leaf_scores, paths, valid=None):
    """Return joint log probabilities and exact entropy for an operation-prefix tree.

    Each leaf path has operation, source, destination, direction, replacement
    indices. Within each stage a child id is unique to its entire prefix.
    """
    paths = torch.as_tensor(paths, device=leaf_scores.device, dtype=torch.long).reshape(-1, 5)
    valid = (torch.ones(len(paths), device=paths.device, dtype=torch.bool) if valid is None else
             torch.as_tensor(valid, device=paths.device, dtype=torch.bool))
    joint, entropy = _prefix_policy(operation_logits[None], leaf_scores[None], paths[None], valid[None])
    return joint[0], entropy[0]


@dataclass
class PolicyOutput:
    log_probs: list
    values: torch.Tensor
    aux: torch.Tensor
    logits: list
    entropy: torch.Tensor


class EntityTransformer(nn.Module):
    """Two-layer set encoder with a conditional operation/position policy."""

    def __init__(self, *, use_lora=False):
        super().__init__()
        self.use_lora = use_lora
        self.entity_input = nn.Linear(ENTITY_WIDTH, WIDTH)
        self.id_delta = nn.Embedding(ID_SLOTS, WIDTH, padding_idx=0)
        nn.init.zeros_(self.id_delta.weight)
        block = nn.TransformerEncoderLayer(
            WIDTH, HEADS, dim_feedforward=2 * WIDTH, dropout=0.,
            batch_first=True, norm_first=True, activation='gelu',
        )
        self.entities = nn.TransformerEncoder(block, 2, enable_nested_tensor=False)
        self.entity_norm = nn.LayerNorm(WIDTH)
        self.history_encoder = nn.Sequential(
            nn.Linear(HISTORY_WIDTH, WIDTH), nn.GELU(), nn.Linear(WIDTH, WIDTH),
        )
        self.context_norm = nn.LayerNorm(WIDTH)
        self.operation_emb = nn.Embedding(len(OPERATIONS), WIDTH)
        self.operation_query = nn.Linear(WIDTH, WIDTH)
        self.candidate_input = nn.Linear(CANDIDATE_WIDTH, WIDTH)
        self.pointer_roles = nn.ModuleList(nn.Linear(WIDTH, WIDTH, bias=False) for _ in range(3))
        self.target_query = nn.Linear(WIDTH, WIDTH)
        self.target_key = nn.Linear(WIDTH, WIDTH)
        self.target_value = nn.Linear(WIDTH, WIDTH)
        self.target_head = nn.Sequential(nn.LayerNorm(WIDTH), nn.Linear(WIDTH, WIDTH),
                                         nn.GELU(), nn.Linear(WIDTH, 4))
        self.value_head = nn.Linear(WIDTH, 1)
        self.aux_head = nn.Linear(WIDTH, 2)
        self.lora_a = nn.Linear(WIDTH, 2, bias=False)
        self.lora_b = nn.Linear(2, WIDTH, bias=False)
        nn.init.zeros_(self.lora_b.weight)

    def forward(self, samples):
        if not samples:
            raise ValueError('At least one sample is required')
        device = self.entity_input.weight.device
        dtype = self.entity_input.weight.dtype
        n_entities = max(len(sample.entities) for sample in samples)
        n_actions = max(len(sample.candidates) for sample in samples)

        entity_width = ENTITY_WIDTH + 2
        candidate_width = CANDIDATE_WIDTH + 9 + DIY_PICK_LIMIT
        entity_frames, action_frames = [], []
        for sample in samples:
            entity_frames.append([
                (*row, slot, 1) for row, slot in zip(sample.entities, sample.entity_ids)
            ] + [(0.,) * entity_width] * (n_entities - len(sample.entities)))
            action_frames.append([
                (*row, *refs, *path, *roster, 1) for row, refs, path, roster in
                zip(sample.candidates, sample.pointers, sample.paths, sample.diy_refs)
            ] + [(0.,) * candidate_width] * (n_actions - len(sample.candidates)))
        # Transfer a single fp32 buffer. Every ID/index fits exactly in fp32,
        # including when the network runs at a lower parameter precision.
        entities_cpu = torch.tensor(entity_frames, dtype=torch.float32)
        actions_cpu = torch.tensor(action_frames, dtype=torch.float32)
        history_cpu = torch.tensor([sample.history for sample in samples], dtype=torch.float32)
        packed = torch.cat((entities_cpu.flatten(), actions_cpu.flatten(), history_cpu.flatten())).to(device)
        entities, actions, history = packed.split((entities_cpu.numel(), actions_cpu.numel(), history_cpu.numel()))
        entities = entities.view(len(samples), n_entities, entity_width)
        actions = actions.view(len(samples), n_actions, candidate_width)
        history = history.view(len(samples), -1).to(dtype)
        entity_features, ids, entity_valid = entities.split((ENTITY_WIDTH, 1, 1), dim=-1)
        ids, entity_valid = ids.squeeze(-1).long(), entity_valid.squeeze(-1).bool()
        # Slot zero stays identically zero even when reading a foreign checkpoint.
        residual = self.id_delta(ids).masked_fill(ids[..., None] == 0, 0.)
        rows = self.entity_input(entity_features.to(dtype)) + residual
        rows = self.entity_norm(self.entities(rows, src_key_padding_mask=~entity_valid))
        context = rows.masked_fill(~entity_valid[..., None], 0.).sum(1) / entity_valid.sum(1, keepdim=True)
        context = self.context_norm(context + self.history_encoder(history))
        if self.use_lora:
            context = context + self.lora_b(self.lora_a(context))
        values, aux = self.value_head(context).squeeze(-1), self.aux_head(context)
        if not n_actions:
            empty = [values.new_empty(0) for _ in samples]
            return PolicyOutput(empty, values, aux, empty, values.new_zeros(len(samples)))

        candidate_features, pointers, paths, roster, action_valid = actions.split(
            (CANDIDATE_WIDTH, 3, 5, DIY_PICK_LIMIT, 1), dim=-1)
        pointers, paths = pointers.long(), paths.long()
        action_valid = action_valid.squeeze(-1).bool()
        queries = self.candidate_input(candidate_features.to(dtype)) + self.operation_emb(paths[..., 0]) + context[:, None]
        for role, refs in zip(self.pointer_roles, pointers.unbind(-1)):
            selected = rows.gather(1, refs.clamp_min(0)[..., None].expand(-1, -1, WIDTH))
            queries = queries + role(selected).masked_fill(refs[..., None] < 0, 0.)
        if any(sample.has_diy for sample in samples):
            roster = roster.long()
            batch_index = torch.arange(len(samples), device=device)[:, None, None]
            picked = rows[batch_index, roster.clamp_min(0)]
            picked = picked.masked_fill(roster[..., None] < 0, 0.).sum(dim=2)
            queries = queries + self.pointer_roles[0](picked)

        def heads(x):
            return x.unflatten(-1, (HEADS, WIDTH // HEADS)).transpose(1, 2)

        attended = F.scaled_dot_product_attention(
            heads(self.target_query(queries)), heads(self.target_key(rows)),
            heads(self.target_value(rows)), attn_mask=entity_valid[:, None, None, :],
        ).transpose(1, 2).flatten(-2)
        target_logits = self.target_head(queries + attended)
        operation_logits = self.operation_query(context) @ self.operation_emb.weight.T / math.sqrt(WIDTH)
        joint, entropy = _prefix_policy(operation_logits.float(), target_logits.float(), paths, action_valid)
        log_probs = [row[:len(sample.candidates)] for row, sample in zip(joint, samples)]
        # A normalized joint log probability is a canonical logit with logsumexp zero.
        return PolicyOutput(log_probs, values, aux, log_probs, entropy)
