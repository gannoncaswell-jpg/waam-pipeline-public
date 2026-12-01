from __future__ import annotations

import threading

MAX_STREAMS = 16
MAX_PER_ACCOUNT = 4
STREAM_LIFETIME_S = 300.0
KEEPALIVE_S = 15.0


CELL_TOPICS = frozenset({"cell-live", "cell-status"})
WORKSPACE_TOPICS = frozenset({"build"})


class Busy(Exception):
    pass


class Stream:
    __slots__ = ("account", "workspace", "pending", "closed")

    def __init__(self, account: str, workspace: str):
        self.account = account
        self.workspace = workspace
        self.pending: dict[tuple, dict] = {}
        self.closed = False


_COND = threading.Condition()
_STREAMS: set[Stream] = set()
_CLOSING = False


def open_stream(account: str, workspace: str) -> Stream:
    with _COND:
        if _CLOSING:
            raise Busy("reloading")
        if len(_STREAMS) >= MAX_STREAMS:
            raise Busy("too many streams")
        if sum(1 for stream in _STREAMS if stream.account == account) >= MAX_PER_ACCOUNT:
            raise Busy("too many streams for this account")
        stream = Stream(account, workspace)
        _STREAMS.add(stream)
        return stream


def close_stream(stream: Stream) -> None:
    with _COND:
        _STREAMS.discard(stream)
        stream.closed = True
        _COND.notify_all()


def publish(topic: str, *, workspace: str | None = None, key: str = "", data: dict | None = None) -> int:


    if topic in WORKSPACE_TOPICS:
        if not workspace:
            return 0
    elif topic not in CELL_TOPICS:
        raise ValueError("unknown topic")
    notice = {"topic": topic, "data": dict(data or {})}
    sent = 0
    with _COND:
        for stream in _STREAMS:
            if topic in WORKSPACE_TOPICS and stream.workspace != workspace:
                continue

            stream.pending[(topic, key)] = notice
            sent += 1
        if sent:
            _COND.notify_all()
    return sent


def wait(stream: Stream, timeout: float) -> list[dict] | None:

    with _COND:
        _COND.wait_for(lambda: stream.pending or stream.closed or _CLOSING, max(0.0, timeout))
        if stream.closed or _CLOSING:
            return None
        notices = list(stream.pending.values())
        stream.pending.clear()
        return notices


def close_all() -> int:

    global _CLOSING
    with _COND:
        _CLOSING = True
        count = len(_STREAMS)
        for stream in _STREAMS:
            stream.closed = True
        _COND.notify_all()
        return count


def open_count() -> int:
    with _COND:
        return len(_STREAMS)


def _reset_for_tests() -> None:
    global _CLOSING
    with _COND:
        for stream in _STREAMS:
            stream.closed = True
        _STREAMS.clear()
        _CLOSING = False
        _COND.notify_all()
