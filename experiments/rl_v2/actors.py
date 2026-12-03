"""Persistent, isolated workers over the adapter's public player protocol."""
import contextlib
from hashlib import sha256
import multiprocessing as mp
import os
from pathlib import Path
import shutil
import signal
import tempfile
import threading
import time

from arknights.adapter import RULES
from arknights.evaluate import process as protocol


def replay_fingerprint(state):
    """Hash the published decision, settled results and legal action support."""
    from .projection import fingerprint, intent_key

    visible = {
        "state": fingerprint(state),
        "history": state.get("history"),
        "battle_records": state.get("battle_records"),
        "r15_entered": state.get("r15_entered"),
        "failure": state.get("failure"),
    }
    return sha256(intent_key(visible).encode()).hexdigest()


class PlayerTransport:
    """The existing JSONL backend supports resetting a match in the same process."""

    def __init__(self):
        root = Path(__file__).resolve().parents[2]
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("ARK_", "COOP_", "STRONGHOLD_"))
               and k not in {"NODE_OPTIONS", "NODE_PATH"}}
        self.child = protocol.JsonlProcess(
            [shutil.which("node") or "node", str(root / "arknights/adapter/backend.mjs"),
             "--root", str(root)], cwd=root, env=env, max_bytes=1 << 50,
        )

    def request(self, command, **fields):
        reply = self.child.request({"cmd": command, **fields})
        if not reply.get("ok"):
            raise RuntimeError(reply.get("error", "Backend request failed"))
        if reply.get("result", {}).get("error") == "ADAPTER_ERROR":
            raise RuntimeError("Adapter execution failed")
        state = reply.get("state")
        if state is not None and (state.get("apiVersion"), state.get("rules")) != (1, RULES):
            raise RuntimeError("Unsupported adapter protocol or rules")
        return reply

    def reset(self, config):
        return self.request("reset", **config)["state"]

    def observe(self):
        return self.request("observe")["state"]

    def act(self, action):
        return self.request("act", action=action)

    def wait(self):
        return self.request("wait")["state"]

    def lookup(self, query):
        return self.request("lookup", query=query)["result"]

    def close(self):
        self.child.close()


def _replay_prefix(session, state, prefix, initial):
    from .projection import intent_key

    if replay_fingerprint(state) != initial:
        return None
    for action, expected, prediction, expected_state in prefix:
        if intent_key(action) not in {intent_key(a) for a in state["candidates"]}:
            return None
        reply = session.act(action, prediction=prediction)
        state = reply["state"]
        if state["terminal"] or reply["accepted"] != expected or replay_fingerprint(state) != expected_state:
            return None
    return state


def _serve(conn, directory, max_actions):
    from .projection import StrongholdSession

    os.setsid()
    signal.signal(signal.SIGTERM, _exit_on_signal)
    protocol._IN_WORKER = True
    os.environ["TMPDIR"] = directory
    backend = session = None
    try:
        with conn:
            while True:
                command, payload = conn.recv()
                try:
                    if command == "close":
                        break
                    if command == "reset":
                        config, prefix, *restart = payload
                        if backend is None or backend.child.closed:
                            backend = PlayerTransport()
                        backend.reset(config)
                        session = StrongholdSession(backend, max_actions=max_actions)
                        state = session.observe()
                        replayed = False
                        if prefix:
                            fallback = restart[0] if restart else config
                            initial = restart[1] if len(restart) > 1 else None
                            state = _replay_prefix(session, state, prefix, initial)
                            replayed = state is not None
                            if not replayed:
                                backend.reset(fallback)
                                session = StrongholdSession(backend, max_actions=max_actions)
                                state = session.observe()
                        result = state, replayed
                    elif command == "act":
                        intent, prediction = payload
                        result = session.act(intent, prediction=prediction)
                    elif command == "lookup":
                        result = session.lookup(payload)
                    else:
                        raise ValueError("Unknown worker command")
                    conn.send((True, result))
                except Exception as exc:
                    conn.send((False, f"{type(exc).__name__}: {exc}"))
    except (EOFError, BrokenPipeError):
        pass
    finally:
        if backend is not None:
            with contextlib.suppress(Exception):
                backend.close()


def _exit_on_signal(signum, _frame):
    raise SystemExit(128 + signum)


class ActorPool:
    def __init__(self, size, tmp_dir="/tmp", max_actions=512):
        if not 1 <= size <= 128:
            raise ValueError("Actor count must be in 1..128")
        self.size, self.tmp_dir, self.max_actions = size, tmp_dir, max_actions

    def __enter__(self):
        self.directory = None
        self.workers = {}
        self._handlers = {}
        self._starting = True
        self._closing = False
        self._pending_signal = None
        try:
            if threading.current_thread() is threading.main_thread():
                for signum in (signal.SIGTERM, signal.SIGINT):
                    self._handlers[signum] = signal.signal(signum, self._interrupt)
            self.directory = tempfile.TemporaryDirectory(prefix="ark-rl2-", dir=self.tmp_dir)
            self.context = mp.get_context("spawn")
            for actor in range(self.size):
                self._start(actor)
            self._starting = False
            if self._pending_signal is not None:
                self._interrupt(self._pending_signal, None)
        except BaseException:
            self.__exit__()
            raise
        return self

    def _interrupt(self, signum, _frame):
        if self._closing:
            return
        if self._starting:
            self._pending_signal = signum
            return
        _exit_on_signal(signum, _frame)

    def _start(self, actor):
        starting = self._starting
        self._starting = True
        try:
            parent, child = self.context.Pipe()
            try:
                worker = self.context.Process(target=_serve, args=(child, self.directory.name, self.max_actions))
                worker.start()
                self.workers[actor] = parent, worker
            except BaseException:
                parent.close()
                raise
            finally:
                child.close()
        finally:
            self._starting = starting
            if not starting and self._pending_signal is not None:
                self._interrupt(self._pending_signal, None)

    def exchange(self, command, payloads):
        """Dispatch all requests before receiving any; per-actor faults stay local."""
        replies = {}
        pending = {}
        for actor, payload in payloads.items():
            try:
                current = self.workers.get(actor)
                if command == "reset" and (current is None or not current[1].is_alive()):
                    if current is not None:
                        self._stop(actor)
                    self._start(actor)
                conn, _ = self.workers[actor]
                conn.send((command, payload))
                pending[actor] = conn
            except (OSError, KeyError) as exc:
                replies[actor] = False, str(exc)
        for actor, conn in pending.items():
            try:
                replies[actor] = conn.recv()
            except (EOFError, OSError) as exc:
                replies[actor] = False, f"Actor disconnected: {exc}"
        return replies

    def _request_close(self, actor):
        conn, _ = self.workers[actor]
        with contextlib.suppress(OSError):
            conn.send(("close", None))
        conn.close()

    def _stop(self, actor, *, deadline=None):
        if deadline is None:
            self._request_close(actor)
            deadline = time.monotonic() + 2
        _, worker = self.workers[actor]
        worker.join(max(0, deadline - time.monotonic()))
        if worker.is_alive():
            # Give the worker's finally block a turn to reap its Node process
            # even when the ordinary close command is stuck behind an RPC.
            worker.terminate()
            worker.join(0.5)
        if worker.is_alive():
            with contextlib.suppress(ProcessLookupError):
                os.killpg(worker.pid, signal.SIGKILL)
            if worker.is_alive():
                worker.kill()
            worker.join()
        # Also reap a backend left behind when the Python worker died first.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(worker.pid, signal.SIGKILL)
        worker.close()
        del self.workers[actor]

    def __exit__(self, *_):
        self._closing = True
        try:
            for actor in self.workers:
                self._request_close(actor)
            deadline = time.monotonic() + 2
            for actor in list(self.workers):
                self._stop(actor, deadline=deadline)
        finally:
            if self.directory is not None:
                self.directory.cleanup()
            for signum, handler in self._handlers.items():
                signal.signal(signum, handler)
