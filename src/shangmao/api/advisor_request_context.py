from __future__ import annotations

import contextlib
import socket
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from typing import TypeVar, cast

import httpx

_T = TypeVar("_T")
_REQUEST_STEP_MAX_TASKS = 4
_REQUEST_STEP_EXECUTOR = ThreadPoolExecutor(
    max_workers=_REQUEST_STEP_MAX_TASKS, thread_name_prefix="advisor-request-step"
)
_REQUEST_STEP_SLOTS = threading.BoundedSemaphore(_REQUEST_STEP_MAX_TASKS)
_REQUEST_STEP_TASKS: set[Future[object]] = set()
_REQUEST_STEP_TASKS_LOCK = threading.Lock()


def _release_request_step(future: Future[object]) -> None:
    with _REQUEST_STEP_TASKS_LOCK:
        _REQUEST_STEP_TASKS.discard(future)
    _REQUEST_STEP_SLOTS.release()


def _active_request_step_count() -> int:
    with _REQUEST_STEP_TASKS_LOCK:
        return sum(not future.done() for future in _REQUEST_STEP_TASKS)


def _join_request_steps(timeout: float | None = None) -> bool:
    deadline = time.monotonic() + timeout if timeout is not None else None
    while True:
        with _REQUEST_STEP_TASKS_LOCK:
            futures = tuple(_REQUEST_STEP_TASKS)
        if not futures:
            return True
        for future in futures:
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            try:
                future.result(timeout=remaining)
            except FutureTimeoutError:
                return False
            except BaseException:
                pass


class _RequestDeadline(Exception):
    pass


class _RequestCancelled(Exception):
    pass


class _AdvisorRequestContext:
    def __init__(
        self, *, timeout_seconds: float = 45.0, deadline: float | None = None
    ) -> None:
        self._deadline = time.monotonic() + timeout_seconds if deadline is None else deadline
        self._cancelled = threading.Event()
        self._closers: set[Callable[[], None]] = set()
        self._lock = threading.Lock()
        self._submission_lock = threading.Lock()

    @property
    def cancelled(self) -> threading.Event:
        return self._cancelled

    def remaining(self) -> float:
        return max(0.0, self._deadline - time.monotonic())

    def check(self) -> None:
        if self._cancelled.is_set():
            raise _RequestCancelled
        if self.remaining() <= 0:
            self.expire()
            raise _RequestDeadline

    def cancel(self) -> None:
        self._cancelled.set()
        self._close_active_operations()

    def expire(self) -> None:
        self._close_active_operations()

    def register_closer(self, closer: Callable[[], None]) -> Callable[[], None]:
        with self._lock:
            self._closers.add(closer)

        def unregister() -> None:
            with self._lock:
                self._closers.discard(closer)

        if self._cancelled.is_set() or self.remaining() <= 0:
            closer()
        return unregister

    def _close_active_operations(self) -> None:
        with self._lock:
            closers = tuple(self._closers)
        for closer in closers:
            with contextlib.suppress(Exception):
                closer()

    def _guarded_step(self, fn: Callable[[], _T]) -> Callable[[], _T]:
        def invoke() -> _T:
            with self._submission_lock:
                self.check()
            return fn()

        return invoke

    def run(self, fn: Callable[[], _T]) -> _T:
        self.check()
        while not _REQUEST_STEP_SLOTS.acquire(timeout=min(0.05, self.remaining())):
            self.check()
        try:
            self.check()
        except _RequestDeadline:
            _REQUEST_STEP_SLOTS.release()
            self.expire()
            raise
        except _RequestCancelled:
            _REQUEST_STEP_SLOTS.release()
            self.cancel()
            raise
        try:
            with self._submission_lock:
                self.check()
                future = cast(
                    Future[object],
                    _REQUEST_STEP_EXECUTOR.submit(self._guarded_step(fn)),
                )
        except _RequestDeadline:
            _REQUEST_STEP_SLOTS.release()
            self.expire()
            raise
        except _RequestCancelled:
            _REQUEST_STEP_SLOTS.release()
            self.cancel()
            raise
        except BaseException:
            _REQUEST_STEP_SLOTS.release()
            raise
        with _REQUEST_STEP_TASKS_LOCK:
            _REQUEST_STEP_TASKS.add(future)
        future.add_done_callback(_release_request_step)
        try:
            while True:
                self.check()
                try:
                    return cast(_T, future.result(timeout=min(0.05, self.remaining())))
                except FutureTimeoutError:
                    continue
        except _RequestDeadline:
            self.expire()
            raise
        except _RequestCancelled:
            self.cancel()
            raise


def _shutdown_transport_sockets(transport: object, seen: set[int]) -> None:
    if id(transport) in seen:
        return
    seen.add(id(transport))
    pool = getattr(transport, "_pool", None)
    for connection in tuple(getattr(pool, "_connections", ()) or ()):
        protocol = getattr(connection, "_connection", None)
        stream = getattr(protocol, "_network_stream", None)
        if stream is None:
            continue
        with contextlib.suppress(Exception):
            sock = stream.get_extra_info("socket")
            if sock is not None:
                sock.shutdown(socket.SHUT_RDWR)
    inner = getattr(transport, "_inner", None)
    if inner is not None:
        _shutdown_transport_sockets(inner, seen)


def _interrupt_http_client(client: httpx.Client, *, close_client: bool = True) -> None:
    transport = getattr(client, "_transport", None)
    with contextlib.suppress(Exception):
        _shutdown_transport_sockets(transport, set())
    if close_client:
        with contextlib.suppress(Exception):
            client.close()
    elif transport is not None and not isinstance(transport, httpx.HTTPTransport):
        with contextlib.suppress(Exception):
            transport.close()


@contextlib.contextmanager
def _http_cancellation_scope(
    request_context: _AdvisorRequestContext | None,
    client: httpx.Client,
    *,
    owned_client: bool = True,
) -> Iterator[None]:
    if request_context is None:
        yield
        return
    request_context.check()
    unregister = request_context.register_closer(
        lambda: _interrupt_http_client(client, close_client=owned_client)
    )
    stop_watchdog = threading.Event()

    def watch_deadline() -> None:
        if not stop_watchdog.wait(request_context.remaining()):
            request_context.expire()

    watchdog = threading.Thread(
        target=watch_deadline, name="advisor-http-deadline", daemon=True
    )
    watchdog.start()
    try:
        yield
        request_context.check()
    except BaseException as exc:
        if request_context.cancelled.is_set() or request_context.remaining() <= 0:
            try:
                request_context.check()
            except (_RequestCancelled, _RequestDeadline) as stop:
                raise stop from exc
        raise
    finally:
        stop_watchdog.set()
        unregister()
