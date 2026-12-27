"""One disposable broker. Clients exchange small JSON messages over loopback."""

import hashlib
import json
import secrets
import socket
import socketserver
import threading
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field
from time import monotonic, sleep

from .coordinator import Queue, scratch_root, validate_request_id
from .recovery import exclusive_store, opening_store


_LOCAL = "127.0.0.1"
_MESSAGE_LIMIT = 16_384


def _send(sock, value):
    data = json.dumps(value, allow_nan=False).encode("ascii") + b"\n"
    if len(data) > _MESSAGE_LIMIT:
        raise ValueError("message too large")
    sock.sendall(data)


def _receive(sock):
    deadline = monotonic() + 2
    data = bytearray()
    while len(data) < _MESSAGE_LIMIT:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("message timed out")
        sock.settimeout(remaining)
        chunk = sock.recv(_MESSAGE_LIMIT - len(data))
        if not chunk:
            raise ConnectionError("queue disconnected")
        data.extend(chunk)
        if b"\n" in chunk:
            return json.loads(data.decode("ascii"))
    raise ValueError("message too large")


class SubmissionUncertain(ConnectionError):
    """The caller can repeat this submission without guessing whether it ran."""

    def __init__(self, request_id):
        # Keep args constructor-compatible across multiprocessing boundaries.
        super().__init__(request_id)
        self.request_id = request_id

    def __str__(self):
        return f"Submission outcome unknown; retry with request_id={self.request_id!r}"


@dataclass(frozen=True)
class Client:
    """Pass this private handle to trusted processes representing the same owner."""

    port: int
    _key: str = field(repr=False)
    _identity: bytes = field(repr=False)

    def _call(self, operation, *args):
        if operation not in ("tickets", "submit"):
            if type(args[0]) is not str or len(args[0]) != 32:
                raise ValueError("Unknown ticket or operation")
        try:
            with socket.create_connection((_LOCAL, self.port), timeout=2) as sock:
                _send(sock, [self._key, operation, *args])
                kind, value = _receive(sock)
        except OSError as exc:
            raise ConnectionError("Queue unavailable; request outcome unknown") from exc
        if kind == "invalid":
            raise ValueError(value)
        if kind == "stopped":
            raise RuntimeError(value)
        if kind != "ok":
            raise ConnectionError("Invalid queue reply; request outcome unknown")
        return value

    def submit(self, project, fixture, *, timeout=10, request_id=None):
        if type(project) is not str or type(fixture) is not str:
            raise ValueError("project and fixture must be strings")
        if type(timeout) not in (int, float):
            raise ValueError("execution timeout must be a number")
        if request_id is None:
            request_id = secrets.token_hex(16)
        validate_request_id(request_id)
        try:
            return self._call("submit", project, fixture, timeout, request_id)
        except ConnectionError as exc:
            raise SubmissionUncertain(request_id) from exc

    def tickets(self):
        return self._call("tickets")

    def status(self, ticket):
        return self._call("status", ticket)

    def cancel(self, ticket):
        return self._call("cancel", ticket)

    def release(self, ticket):
        return self._call("release", ticket)

    def ready(self, ticket, seconds=5):
        """Return the fixture's marker PID, not a guarantee of continued liveness."""
        return self._poll("pid", ticket, seconds)

    def wait(self, ticket, seconds=30):
        return self._poll("result", ticket, seconds)

    def _poll(self, op, ticket, seconds):
        # Never occupy a broker handler while waiting for a slot or a result.
        if type(seconds) not in (int, float) or not 0 <= seconds <= 86400:
            raise ValueError("caller wait must be between 0 and 86400 seconds")
        deadline = monotonic() + seconds
        while True:
            value = self._call(op, ticket)
            if value is not None:
                return value
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError("caller wait expired")
            sleep(min(remaining, 0.025))


class _Request(socketserver.BaseRequestHandler):
    def handle(self):
        try:
            try:
                result = self.server.dispatch(_receive(self.request))
                reply = ["ok", result]
            except (ValueError, RecursionError) as exc:
                reply = ["invalid", str(exc)]
            except RuntimeError as exc:
                reply = ["stopped", str(exc)]
            _send(self.request, reply)
        except OSError:
            # An accepted job belongs to the owner, not this short-lived connection.
            return


class _Broker(socketserver.ThreadingTCPServer):
    client_type = Client
    # Join in-flight handlers before removing the queue's workspaces.
    daemon_threads = False
    request_queue_size = 32

    def __init__(self, queue):
        self.queue = queue
        self.owners = {}
        self.lock = threading.Lock()
        super().__init__((_LOCAL, 0), _Request)

    def client(self, previous=None):
        key = secrets.token_urlsafe(32)
        # Registration can write to disk. Never hold the session lock while
        # calling into the queue, even when issuing a new client.
        identity = secrets.token_bytes(32) if previous is None else previous._identity
        owner = hashlib.sha256(identity).hexdigest()
        if previous is None:
            self.queue.register(owner)
        else:
            self.queue.tickets_for(owner)
        with self.lock:
            self.owners[key] = owner
        return self.client_type(self.server_address[1], key, identity)

    def dispatch(self, request):
        match request:
            case [str(key), *args]:
                pass
            case _:
                raise ValueError("Unknown client")
        with self.lock:
            owner = self.owners.get(key)
        if owner is None:
            raise ValueError("Unknown client")
        match args:
            case ["tickets"]:
                return list(self.queue.tickets_for(owner))
            case ["submit", project, fixture, timeout, str(request_id)]:
                if not isinstance(project, str) or len(project) > 128:
                    raise ValueError("Use a project label of 1 to 128 characters")
                return self.queue._submit(
                    owner, project, fixture, timeout, request_id
                ).ticket
            case [op, str(ticket)]:
                job = self.queue.tickets_for(owner).get(ticket)
                if job is None:
                    raise ValueError("Unknown ticket or operation")
            case _:
                raise ValueError("Unknown ticket or operation")
        return self._ticket(op, job)

    def _ticket(self, op, job):
        if op == "cancel":
            return self.queue.cancel(job)
        if op == "release":
            return job.release()
        if op == "pid":
            return job.pid(allow_pending=True)
        if op in ("status", "result"):
            state = self.queue.status(job)
            pending = state in ("queued", "running", "finishing")
            if op == "result" and pending:
                return None
            row = dict(
                project=job.project,
                fixture=job.fixture,
                state=state,
                submitted=job.submitted,
            )
            if not pending:
                row.update(asdict(self.queue.wait(job, 0)))
            return row
        raise ValueError("Unknown ticket or operation")


class SharedQueue:
    """The host owns the lifetime; a client process can come and go."""

    _queue_type = Queue
    _broker_type = _Broker

    def __init__(self, *, recovery=None):
        self._recovery = recovery
        self._broker = None
        self._stack = None

    def __enter__(self):
        if self._stack is not None:
            raise RuntimeError("use a new SharedQueue for each run")
        with ExitStack() as stack:
            journal = None
            if self._recovery is not None:
                with opening_store():
                    journal = stack.enter_context(
                        exclusive_store(scratch_root(), self._recovery)
                    )
            queue = self._queue_type(journal=journal)
            queue._restart_hint = "Restart the SharedQueue host."
            # Bind first: a failed listener must not consume restored work.
            # No client keys exist until the host has finished opening.
            with ExitStack() as listener:
                broker = listener.enter_context(self._broker_type(queue))
                thread = threading.Thread(target=broker.serve_forever, args=(0.05,))
                thread.start()
                listener.callback(thread.join)
                listener.callback(broker.shutdown)
                stack.enter_context(queue)
                stack.callback(listener.pop_all().close)
            # LIFO: close admissions and cancel work before shutdown can block.
            stack.callback(queue._request_stop)
            self._stack = stack.pop_all()
            self._broker = broker
        return self

    def client(self):
        broker = self._broker
        if broker is None:
            raise RuntimeError("shared queue is not running")
        return broker.client()

    def reconnect(self, previous):
        broker = self._broker
        if broker is None:
            raise RuntimeError("shared queue is not running")
        if self._recovery is None or type(previous) is not Client:
            raise ValueError("Expected an existing recovery client")
        return broker.client(previous)

    def __exit__(self, *exc):
        self._broker = None
        self._stack.close()
