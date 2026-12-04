"""Persistent, isolated workers over the adapter's public player protocol."""
import contextlib
from dataclasses import dataclass, field
from hashlib import sha256
import multiprocessing as mp
import os
from pathlib import Path
import pickle
from selectors import DefaultSelector, EVENT_READ, EVENT_WRITE
import shutil
import signal
import socket
from struct import Struct
import tempfile
import threading
import time

from arknights.adapter import RULES
from arknights.evaluate import process as protocol


FRAME_SIZE = Struct("!I")
IO_CHUNK = 65536


def _frame(message):
    payload = pickle.dumps(message, protocol=pickle.HIGHEST_PROTOCOL)
    return FRAME_SIZE.pack(len(payload)) + payload


def _read_exact(conn, length):
    data = bytearray()
    while len(data) < length:
        chunk = conn.recv(min(IO_CHUNK, length - len(data)))
        if not chunk:
            raise EOFError("Actor socket closed")
        data.extend(chunk)
    return data


@dataclass
class _Request:
    outgoing: memoryview
    incoming: bytearray = field(default_factory=bytearray)
    reply: tuple | None = None

    def write(self, conn):
        try:
            sent = conn.send(self.outgoing[:IO_CHUNK])
        except BlockingIOError:
            return
        self.outgoing = self.outgoing[sent:]

    def read(self, conn):
        try:
            chunk = conn.recv(IO_CHUNK)
        except BlockingIOError:
            return
        if not chunk:
            raise EOFError("Actor socket closed")
        self.incoming.extend(chunk)
        if len(self.incoming) >= FRAME_SIZE.size:
            length, = FRAME_SIZE.unpack_from(self.incoming)
            if len(self.incoming) == FRAME_SIZE.size + length:
                self.reply = pickle.loads(memoryview(self.incoming)[FRAME_SIZE.size:])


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
                length, = FRAME_SIZE.unpack(_read_exact(conn, FRAME_SIZE.size))
                command, payload = pickle.loads(_read_exact(conn, length))
                try:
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
                    reply = True, result
                except Exception as exc:
                    reply = False, f"{type(exc).__name__}: {exc}"
                conn.sendall(_frame(reply))
    except (EOFError, OSError):
        pass
    finally:
        if backend is not None:
            with contextlib.suppress(Exception):
                backend.close()


def _exit_on_signal(signum, _frame):
    raise SystemExit(128 + signum)


class ActorPool:
    def __init__(self, size, tmp_dir=None, max_actions=512):
        if not 1 <= size <= 128:
            raise ValueError("Actor count must be in 1..128")
        self.size, self.tmp_dir, self.max_actions = size, tmp_dir, max_actions

    def __enter__(self):
        self.directory = None
        self.workers = {}
        self.pending = {}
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
            parent, child = socket.socketpair()
            parent.setblocking(False)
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

    def submit(self, command, payloads):
        """Send one request per idle actor, without waiting for a response."""
        if self.pending.keys() & payloads.keys():
            raise ValueError("Actor already has a pending request")
        for actor, payload in payloads.items():
            try:
                current = self.workers.get(actor)
                if command == "reset" and (current is None or not current[1].is_alive()):
                    if current is not None:
                        self._stop(actor)
                    self._start(actor)
                conn, _ = self.workers[actor]
                request = _Request(memoryview(_frame((command, payload))))
                request.write(conn)
                self.pending[actor] = request
            except (OSError, KeyError) as exc:
                self.pending[actor] = _Request(memoryview(b""), reply=(False, str(exc)))

    def receive(self, actors=None, *, min_batch=1, batch_window=0.002, timeout=None):
        """Receive ready replies, coalescing briefly after the first reply."""
        selected = set(self.pending) if actors is None else self.pending.keys() & set(actors)
        if not selected:
            return {}
        target = min(min_batch, len(selected))
        replies = {actor: self.pending[actor].reply for actor in selected if self.pending[actor].reply is not None}
        first_deadline = None if timeout is None else time.monotonic() + timeout
        deadline = time.monotonic() + batch_window if replies else None
        with DefaultSelector() as selector:
            for actor, request in self.pending.items():
                if request.reply is None and (request.outgoing or actor in selected):
                    mask = EVENT_WRITE if request.outgoing else EVENT_READ
                    selector.register(self.workers[actor][0], mask, actor)
            while selector.get_map():
                limit = first_deadline if deadline is None else deadline
                delay = None if limit is None else max(0, limit - time.monotonic())
                events = selector.select(0 if len(replies) >= target else delay)
                if not events:
                    break
                for key, mask in events:
                    actor, conn = key.data, key.fileobj
                    request = self.pending[actor]
                    try:
                        if mask == EVENT_WRITE:
                            request.write(conn)
                            if not request.outgoing:
                                if actor in selected:
                                    selector.modify(conn, EVENT_READ, actor)
                                else:
                                    selector.unregister(conn)
                        else:
                            request.read(conn)
                    except (EOFError, OSError) as exc:
                        request.reply = False, f"Actor disconnected: {exc}"
                    if request.reply is not None:
                        selector.unregister(conn)
                        if actor in selected:
                            replies[actor] = request.reply
                            if deadline is None:
                                deadline = time.monotonic() + batch_window
                if len(replies) >= target or (limit is not None and time.monotonic() >= limit):
                    break
        for actor in replies:
            del self.pending[actor]
        return replies

    def exchange(self, command, payloads):
        """Synchronously exchange requests with just the specified actors."""
        self.submit(command, payloads)
        replies = {}
        while len(replies) < len(payloads):
            replies.update(self.receive(payloads.keys() - replies.keys()))
        return replies

    def _stop(self, actor, *, deadline=None):
        conn, worker = self.workers[actor]
        if deadline is None:
            self._terminate(worker)
            deadline = time.monotonic() + 0.75
        worker.join(max(0, deadline - time.monotonic()))
        if worker.is_alive():
            with contextlib.suppress(ProcessLookupError):
                os.killpg(worker.pid, signal.SIGKILL)
            if worker.is_alive():
                worker.kill()
            worker.join()
        # Also reap a backend left behind when the Python worker died first.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(worker.pid, signal.SIGKILL)
        conn.close()
        worker.close()
        del self.workers[actor]

    @staticmethod
    def _terminate(worker):
        if worker.is_alive():
            with contextlib.suppress(ProcessLookupError):
                worker.terminate()
                os.kill(worker.pid, signal.SIGCONT)

    def __exit__(self, *_):
        self._closing = True
        try:
            for _, worker in self.workers.values():
                self._terminate(worker)
            deadline = time.monotonic() + 0.75
            for actor in list(self.workers):
                self._stop(actor, deadline=deadline)
        finally:
            if self.directory is not None:
                self.directory.cleanup()
            for signum, handler in self._handlers.items():
                signal.signal(signum, handler)
