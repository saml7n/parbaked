"""In-process, per-app Server-Sent Events."""

import asyncio
import json
import re
import secrets
from collections import deque
from collections.abc import AsyncIterator
from contextlib import suppress
from dataclasses import dataclass, field
from threading import Lock
from typing import Any

from fastapi import HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPBearer
from starlette.applications import Starlette
from starlette.types import Send

_CLOSE = object()
_bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class RealtimeEvent:
    id: int
    channel: str
    event: str
    data: Any
    owner_id: str | None = None

    def __post_init__(self) -> None:
        if not self.event or any(char in self.event for char in "\r\n\0"):
            raise ValueError("event must be a non-empty, single-line SSE name")


def _json_data(data: Any) -> str:
    dump = getattr(data, "model_dump", None)
    return json.dumps(dump(mode="json", by_alias=True) if callable(dump) else data, default=str)


def format_sse_event(ev: RealtimeEvent, *, boot_nonce: str | None = None) -> str:
    cursor = str(ev.id) if boot_nonce is None else f"{boot_nonce}:{ev.id}"
    return f"id: {cursor}\nevent: {ev.event}\ndata: {_json_data(ev.data)}\n\n"


@dataclass(eq=False)
class _Subscriber:
    loop: asyncio.AbstractEventLoop
    queue: asyncio.Queue[RealtimeEvent | object]
    owner_id: str | None
    pending: deque[RealtimeEvent]
    closed: bool = False


@dataclass
class _Channel:
    history: deque[RealtimeEvent]
    last_id: int = 0
    subscribers: set[_Subscriber] = field(default_factory=set)


def _visible(ev: RealtimeEvent, owner_id: str | None) -> bool:
    return ev.owner_id is None or ev.owner_id == owner_id


class RealtimeBroker:
    """Bounded history and live delivery for each channel, within one process."""

    def __init__(self, history_size: int = 100, max_queue_size: int = 100) -> None:
        if history_size < 0 or max_queue_size < 1:
            raise ValueError("history_size must be non-negative and max_queue_size positive")
        self._history_size = history_size
        self._max_queue_size = max_queue_size
        self.boot_nonce = secrets.token_hex(8)
        self._channels: dict[str, _Channel] = {}
        self._lock = Lock()

    def _channel(self, name: str) -> _Channel:
        if name not in self._channels:
            self._channels[name] = _Channel(deque(maxlen=self._history_size))
        return self._channels[name]

    def publish(
        self, channel: str, event: str, data: Any, *, owner_id: str | None = None
    ) -> RealtimeEvent:
        """Publish without waiting for any subscriber to read."""
        snapshot = json.loads(_json_data(data))
        with self._lock:
            state = self._channel(channel)
            ev = RealtimeEvent(state.last_id + 1, channel, event, snapshot, owner_id)
            state.last_id = ev.id
            state.history.append(ev)
            for subscriber in state.subscribers.copy():
                if not _visible(ev, subscriber.owner_id):
                    continue
                schedule = not subscriber.pending
                subscriber.pending.append(ev)
                if schedule:
                    # One scheduled drain, even if a producer bursts while the loop is busy.
                    try:
                        subscriber.loop.call_soon_threadsafe(self._drain, subscriber)
                    except RuntimeError:
                        state.subscribers.discard(subscriber)
            return ev

    def _drain(self, subscriber: _Subscriber) -> None:
        with self._lock:
            for ev in subscriber.pending:
                if subscriber.queue.full():
                    subscriber.queue.get_nowait()
                subscriber.queue.put_nowait(ev)
            subscriber.pending.clear()

    def close_owner(self, owner_id: str) -> int:
        """Close all subscriptions for this owner across channels."""
        return self._close_subscribers(owner_id)

    def close_all(self) -> int:
        """Close every current subscription."""
        return self._close_subscribers(None)

    def _close_subscribers(self, owner_id: str | None) -> int:
        closed = 0
        with self._lock:
            for state in self._channels.values():
                for subscriber in state.subscribers.copy():
                    if owner_id is not None and subscriber.owner_id != owner_id:
                        continue
                    subscriber.closed = True
                    subscriber.pending.clear()
                    state.subscribers.remove(subscriber)
                    closed += 1
                    with suppress(RuntimeError):
                        subscriber.loop.call_soon_threadsafe(self._signal_close, subscriber)
        return closed

    @staticmethod
    def _signal_close(subscriber: _Subscriber) -> None:
        while not subscriber.queue.empty():
            subscriber.queue.get_nowait()
        subscriber.queue.put_nowait(_CLOSE)

    def _replay(
        self, state: _Channel, last_event_id: int, owner_id: str | None
    ) -> list[RealtimeEvent]:
        return [ev for ev in state.history if ev.id > last_event_id and _visible(ev, owner_id)]

    def replay_since(
        self, channel: str, last_event_id: int, *, owner_id: str | None = None
    ) -> list[RealtimeEvent]:
        """Return visible retained events newer than the cursor."""
        with self._lock:
            state = self._channels.get(channel)
            return [] if state is None else self._replay(state, last_event_id, owner_id)

    def _subscribe(
        self, channel: str, last_event_id: int | None, owner_id: str | None
    ) -> tuple[_Subscriber, list[RealtimeEvent]]:
        subscriber = _Subscriber(
            asyncio.get_running_loop(),
            asyncio.Queue(maxsize=self._max_queue_size),
            owner_id,
            deque(maxlen=self._max_queue_size),
        )
        with self._lock:
            state = self._channel(channel)
            replay = [] if last_event_id is None else self._replay(state, last_event_id, owner_id)
            state.subscribers.add(subscriber)
        return subscriber, replay

    def _unsubscribe(self, channel: str, subscriber: _Subscriber) -> None:
        with self._lock:
            self._channels[channel].subscribers.discard(subscriber)


_app_state_lock = Lock()


def get_realtime_broker(request: Request) -> RealtimeBroker:
    state = request.app.state
    with _app_state_lock:
        if not hasattr(state, "_parbaked_realtime"):
            state._parbaked_realtime = RealtimeBroker()
        return state._parbaked_realtime


def close_realtime_owner(app: Starlette, owner_id: str) -> None:
    broker = getattr(app.state, "_parbaked_realtime", None)
    if broker is not None:
        broker.close_owner(owner_id)


def close_realtime(app: Starlette) -> None:
    broker = getattr(app.state, "_parbaked_realtime", None)
    if broker is not None:
        broker.close_all()


def publish_event(
    request: Request, channel: str, event: str, data: Any, *, owner_id: str | None = None
) -> RealtimeEvent:
    """Publish a row snapshot after a successful write."""
    return get_realtime_broker(request).publish(channel, event, data, owner_id=owner_id)


class _SSEResponse(StreamingResponse):
    def __init__(self, body: AsyncIterator[str]) -> None:
        super().__init__(
            body,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    async def stream_response(self, send: Send) -> None:
        try:
            await super().stream_response(send)
        finally:
            await self.body_iterator.aclose()


def _parse_last_event_id(cursor: str | int | None, boot_nonce: str) -> int | None:
    if cursor is None:
        return None
    if isinstance(cursor, str) and (match := re.fullmatch(r"([0-9a-f]{16}):([0-9]+)", cursor)):
        nonce, cursor = match.groups()
        if nonce != boot_nonce:
            return 0
    try:
        return int(cursor)
    except ValueError:
        return None


def sse_response(
    request: Request,
    channel: str,
    *,
    owner_id: str | None = None,
    last_event_id: str | int | None = None,
    heartbeat_seconds: float = 15.0,
) -> StreamingResponse:
    """Stream live events, optionally replaying retained events on reconnect."""
    if heartbeat_seconds <= 0:
        raise ValueError("heartbeat_seconds must be positive")
    cursor = last_event_id if last_event_id is not None else request.headers.get("last-event-id")
    broker = get_realtime_broker(request)
    after = _parse_last_event_id(cursor, broker.boot_nonce)
    resolve_user = getattr(request.app.state, "_parbaked_realtime_user", None)
    revalidate = (
        owner_id is not None
        and resolve_user is not None
        and ("authorization" in request.headers or "x-api-key" in request.headers)
    )

    async def owner_is_authorized() -> bool:
        if not revalidate:
            return True
        try:
            user = await run_in_threadpool(resolve_user, request, await _bearer(request))
        except HTTPException:
            return False
        return str(user.id) == owner_id

    async def stream() -> AsyncIterator[str]:
        subscriber, replay = broker._subscribe(channel, after, owner_id)
        try:
            for ev in replay:
                if not await owner_is_authorized() or subscriber.closed:
                    return
                yield format_sse_event(ev, boot_nonce=broker.boot_nonce)
            while not subscriber.closed:
                try:
                    ev = await asyncio.wait_for(subscriber.queue.get(), heartbeat_seconds)
                except TimeoutError:
                    if not await owner_is_authorized() or subscriber.closed:
                        break
                    yield ": keepalive\n\n"
                else:
                    if ev is _CLOSE or not await owner_is_authorized() or subscriber.closed:
                        break
                    yield format_sse_event(ev, boot_nonce=broker.boot_nonce)
        finally:
            broker._unsubscribe(channel, subscriber)

    return _SSEResponse(stream())
