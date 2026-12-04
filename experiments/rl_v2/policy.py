"""Checkpoint I/O and the shared Stronghold/MAA inference entry point."""
from dataclasses import dataclass, field
from hashlib import sha256
import os
from pathlib import Path
import shutil
import tempfile

import torch

from .features import FeatureEncoder
from .model import EntityTransformer
from .projection import StrongholdSession, fingerprint, sanitize_intent_state, sanitize_lookup


TRAIN_CONFIG_DEFAULTS = {"reward_mode": "staged", "ppo_epochs": 2, "entropy_floor": 0.4}


class PolicyFailure(RuntimeError):
    """A decision-level failure with the public action and round counters."""


@dataclass
class PortablePolicy:
    model: EntityTransformer
    encoder: FeatureEncoder
    history_mode: str = "true"
    max_actions: int = 512
    history_bank: tuple = ()
    recent_natural_wins: tuple = ()
    lam: float = 0.95
    anneal_wins: float = 0.0
    optimizer_state: dict | None = None
    train_config: dict = field(default_factory=TRAIN_CONFIG_DEFAULTS.copy)

    def sample(self, state, lookup, *, drop_ids=False, shuffled_history=None):
        return self.encoder.encode(
            state, lookup, drop_ids=drop_ids, history_mode=self.history_mode,
            shuffled_history=shuffled_history,
        )

    @torch.no_grad()
    def forward(self, state, lookup, *, shuffled_history=None):
        return self.model([self.sample(state, lookup, shuffled_history=shuffled_history)])

    def select_donor(self, opening):
        if self.history_mode == "shuffled" and self.history_bank:
            return self.history_bank[int(fingerprint(opening), 16) % len(self.history_bank)]
        return ()

    def play_session(self, session, *, initial_state=None):
        """Play the public intent protocol, using an optional already-read state."""
        state = session.observe() if initial_state is None else initial_state
        native = isinstance(session, StrongholdSession)
        lookup = session.lookup
        if not native:
            state = sanitize_intent_state(state)
            lookup = lambda query: sanitize_lookup(session.lookup(query))
        shuffled = self.select_donor(state)
        decisions = 0
        while not state["terminal"]:
            if not state["can_act"]:
                state = session.wait()
                if not native:
                    state = sanitize_intent_state(state)
                continue
            candidates = state.get("candidates") or []
            if not candidates:
                raise PolicyFailure(f"no_candidates at round={state.get('round')} actions={decisions}")
            if decisions >= self.max_actions:
                raise PolicyFailure(f"action_budget at round={state.get('round')} actions={decisions}")
            out = self.forward(state, lookup, shuffled_history=shuffled)
            intent = candidates[int(out.log_probs[0].argmax())]
            state = session.act(intent, prediction=battle_prediction(out.aux[0]))["state"]
            if not native:
                state = sanitize_intent_state(state)
            decisions += 1
        failure = state.get("failure")
        if failure or state.get("policy_failure") or state.get("budget_exhausted"):
            reason = failure or ("budget_exhausted" if state.get("budget_exhausted") else "policy_failure")
            count = state.get("decision_count", decisions)
            raise PolicyFailure(f"{reason} at round={state.get('round')} actions={count}")
        return state.get("outcome")

    def play(self, game):
        state = game.observe()
        if state.get("intent_protocol") == 1 or ("candidates" in state and "actions" not in state):
            return self.play_session(game, initial_state=state)
        return self.play_session(StrongholdSession(game, max_actions=self.max_actions, initial_state=state))


def battle_prediction(aux):
    return {"lp_loss": max(0.0, float(aux[0])), "passed": float(aux[1].sigmoid())}


def save_checkpoint(path, model, encoder, *, history_mode="true", max_actions=512, history_bank=(),
                    recent_natural_wins=(), lam=0.95, anneal_wins=0.0, optimizer_state=None, train_config=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".rl2-")
    try:
        with os.fdopen(fd, "wb") as stream:
            checkpoint = {
                "format": 2, "model": model.state_dict(), "encoder": encoder.state_dict(),
                "use_lora": bool(model.use_lora),
                "history_mode": history_mode, "max_actions": max_actions,
                "history_bank": list(history_bank),
                "recent_natural_wins": list(recent_natural_wins)[-64:],
                "lam": lam, "anneal_wins": anneal_wins,
            }
            if optimizer_state is not None:
                checkpoint["optimizer"] = optimizer_state
            if train_config is not None:
                checkpoint["train_config"] = dict(train_config)
            torch.save(checkpoint, stream)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def load_checkpoint(path, device="cpu", *, load_optimizer=False):
    checkpoint = torch.load(path, map_location="cpu", weights_only=True)
    if checkpoint["format"] not in (1, 2):
        raise ValueError("Unsupported RL v2 checkpoint format")
    model = EntityTransformer(use_lora=checkpoint.get("use_lora", False))
    weights = checkpoint["model"]
    if checkpoint["format"] == 1:
        # Initialize each conditional stage from the former shared target score.
        for key in ("target_head.3.weight", "target_head.3.bias"):
            old, new = weights[key], model.state_dict()[key]
            if old.shape[0] == 1 and new.shape[1:] == old.shape[1:]:
                weights[key] = old.expand_as(new).clone()
    model.load_state_dict(weights, strict=True)
    encoder = FeatureEncoder()
    encoder.load_state_dict(checkpoint["encoder"])
    return PortablePolicy(model.to(device).eval(), encoder,
                          history_mode=checkpoint.get("history_mode", "true"),
                          max_actions=checkpoint.get("max_actions", 512),
                          history_bank=tuple(checkpoint.get("history_bank", ())),
                          recent_natural_wins=tuple(checkpoint.get("recent_natural_wins", ())),
                          lam=checkpoint.get("lam", 0.95), anneal_wins=checkpoint.get("anneal_wins", 0.0),
                          optimizer_state=checkpoint.get("optimizer") if load_optimizer else None,
                          train_config=TRAIN_CONFIG_DEFAULTS | checkpoint.get("train_config", {}))


def export_policy(directory, checkpoint):
    """Bundle inference source and weights beside an evaluator-loadable policy.py."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=False)
    runtime = directory / "rl2_runtime"
    runtime.mkdir()
    source = Path(__file__).resolve().parent
    for name in ("__init__.py", "features.py", "model.py", "projection.py", "policy.py"):
        shutil.copyfile(source / name, runtime / name)
    shutil.copyfile(checkpoint, directory / "weights.pt")
    digests = {str(path.relative_to(directory)): sha256(path.read_bytes()).hexdigest()
               for path in sorted(runtime.glob("*.py"))}
    digests["weights.pt"] = sha256((directory / "weights.pt").read_bytes()).hexdigest()
    entry = directory / "policy.py"
    entry.write_text(
        '"""Portable RL v2 strategy. Requires PyTorch."""\n'
        "from hashlib import sha256\n"
        "import importlib.util\n"
        "from pathlib import Path\n"
        "import sys\n"
        "import torch\n\n"
        "ROOT = Path(__file__).resolve().parent\n"
        f"DIGESTS = {digests!r}\n\n"
        "def _verify():\n"
        "    for name, digest in DIGESTS.items():\n"
        "        if sha256((ROOT / name).read_bytes()).hexdigest() != digest:\n"
        "            raise RuntimeError(f'Export file changed: {name}')\n\n"
        "_verify()\n"
        "PACKAGE = ROOT / 'rl2_runtime' / '__init__.py'\n"
        "NAME = '_ark_rl2_' + str(abs(hash(ROOT)))\n"
        "SPEC = importlib.util.spec_from_file_location(NAME, PACKAGE, "
        "submodule_search_locations=[str(PACKAGE.parent)])\n"
        "MODULE = importlib.util.module_from_spec(SPEC)\n"
        "sys.modules[NAME] = MODULE\n"
        "SPEC.loader.exec_module(MODULE)\n"
        "load_checkpoint = __import__(NAME + '.policy', fromlist=['load_checkpoint']).load_checkpoint\n\n"
        "def load_policy(device='cpu'):\n"
        "    _verify()\n"
        "    return load_checkpoint(ROOT / 'weights.pt', device)\n\n"
        "def play(game):\n"
        "    torch.set_num_threads(1)\n"
        "    return load_policy().play(game)\n",
        encoding="utf-8",
    )
    return entry
