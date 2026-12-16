"""Unit tests for SysvarValueChangeListener (ValueChange.* long polling) with fakes, no network."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
import logging
from types import SimpleNamespace
from typing import Any, cast

from pydantic import ValidationError
import pytest

from aiohomematic.central import sysvar_value_change as svc
from aiohomematic.central.sysvar_value_change import SysvarValueChangeListener
from aiohomematic.const import CentralState, ScheduleTimerConfig, SysvarValueChange, SysvarValueChanges
from aiohomematic.exceptions import NoConnectionException, ValueChangeException
from aiohomematic.interfaces import (
    CentralInfoProtocol,
    ConfigProviderProtocol,
    HubDataFetcherProtocol,
    HubDataPointManagerProtocol,
    PrimaryClientProviderProtocol,
    SysvarValueChangeClientProtocol,
    SysvarValueChangeSinkProtocol,
)

_RETRY_INITIAL = 0.01
_RETRY_MAX = 0.08
_NO_FREE_CLIENT_RETRY = 0.05
_READY_CHECK_INTERVAL = 0.003
_UNSUBSCRIBE_TIMEOUT = 0.5
_LOGGER_NAME = "aiohomematic.central.sysvar_value_change"

_EMPTY = SysvarValueChanges(changes=(), lost=0)


def _changes(*items: tuple[str, Any], lost: int = 0) -> SysvarValueChanges:
    return SysvarValueChanges(changes=tuple(SysvarValueChange(vid=vid, value=value) for vid, value in items), lost=lost)


class _FakeValueChangeClient(SysvarValueChangeClientProtocol):
    """Scripted ValueChange client; records every call in a shared log."""

    def __init__(self, *, log: list[tuple[Any, ...]]) -> None:
        self.log = log
        self.supported = True
        self.subscribe_errors: list[Exception | None] = []  # None: succeed
        self.get_values_results: list[SysvarValueChanges | Exception] = []
        self.poll_queue: asyncio.Queue[SysvarValueChanges | Exception] = asyncio.Queue()
        self.polls_waiting = 0
        self.unsubscribe_error: Exception | None = None
        self._next_id = 0

    async def get_subscribed_values(self, *, client_id: str) -> SysvarValueChanges:
        self.log.append(("get_values", client_id))
        item = self.get_values_results.pop(0) if self.get_values_results else _EMPTY
        if isinstance(item, Exception):
            raise item
        return item

    async def is_value_change_supported(self) -> bool:
        self.log.append(("supported",))
        return self.supported

    async def poll_value_changes(self, *, client_id: str, max_wait_ms: int) -> SysvarValueChanges:
        self.log.append(("poll", client_id))
        self.polls_waiting += 1
        try:
            item = await self.poll_queue.get()
        except asyncio.CancelledError:
            self.log.append(("poll_cancelled", client_id))
            raise
        finally:
            self.polls_waiting -= 1
        if isinstance(item, Exception):
            raise item
        return item

    async def subscribe_value_changes(self, *, max_wait_ms: int, min_wait_ms: int) -> str:
        if self.subscribe_errors and (error := self.subscribe_errors.pop(0)) is not None:
            self.log.append(("subscribe", None))
            raise error
        self._next_id += 1
        client_id = f"c{self._next_id}"
        self.log.append(("subscribe", client_id))
        return client_id

    async def unsubscribe_value_changes(self, *, client_id: str) -> bool:
        self.log.append(("unsubscribe", client_id))
        if self.unsubscribe_error is not None:
            raise self.unsubscribe_error
        return True


class _FakeSink:
    """Sink with a scan generation; ids in `known` have a data point."""

    def __init__(self, *, log: list[tuple[Any, ...]]) -> None:
        self.log = log
        self.sysvar_scan_generation = 1
        self.known: set[str] = set()

    def apply_sysvar_value_changes(self, *, changes: tuple[SysvarValueChange, ...]) -> set[str]:
        self.log.append(("apply", tuple((c.vid, c.value) for c in changes)))
        return {c.vid for c in changes if c.vid not in self.known}


class _FakeHubDataFetcher:
    def __init__(self, *, log: list[tuple[Any, ...]], sink: _FakeSink) -> None:
        self.log = log
        self.sink = sink
        self.increments_generation = True
        self.creates: set[str] = set()

    async def fetch_sysvar_data(self, *, scheduled: bool) -> None:
        self.log.append(("fetch_sysvar_data", scheduled))
        if self.increments_generation:
            self.sink.sysvar_scan_generation += 1
        self.sink.known.update(self.creates)


class _FakeHubDataPointManager:
    def __init__(self, *, sink: _FakeSink) -> None:
        self.sink = sink

    def get_sysvar_data_point(self, *, vid: str | None = None, **_: Any) -> object | None:
        return object() if vid in self.sink.known else None


class _Harness:
    def __init__(self) -> None:
        self.log: list[tuple[Any, ...]] = []
        self.client = _FakeValueChangeClient(log=self.log)
        self.sink = _FakeSink(log=self.log)
        self.fetcher = _FakeHubDataFetcher(log=self.log, sink=self.sink)
        self.dpm = _FakeHubDataPointManager(sink=self.sink)
        self.central_info = SimpleNamespace(name="test-central", state=CentralState.RUNNING)
        self.primary_client = SimpleNamespace(available=True)
        self.listener = SysvarValueChangeListener(
            central_info=cast(CentralInfoProtocol, self.central_info),
            config_provider=cast(
                ConfigProviderProtocol,
                SimpleNamespace(config=SimpleNamespace(schedule_timer_config=ScheduleTimerConfig())),
            ),
            primary_client_provider=cast(
                PrimaryClientProviderProtocol, SimpleNamespace(primary_client=self.primary_client)
            ),
            value_change_client=self.client,
            sysvar_sink=cast(SysvarValueChangeSinkProtocol, self.sink),
            hub_data_fetcher=cast(HubDataFetcherProtocol, self.fetcher),
            hub_data_point_manager=cast(HubDataPointManagerProtocol, self.dpm),
        )

    def calls(self, name: str) -> list[tuple[Any, ...]]:
        return [entry for entry in self.log if entry[0] == name]


class _AsyncioProxy:
    """Stand-in for the asyncio module inside the listener module; records sleep delays."""

    def __init__(self, *, sleeps: list[float]) -> None:
        self._sleeps = sleeps
        self._real_sleep = asyncio.sleep

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)

    async def sleep(self, delay: float) -> None:
        self._sleeps.append(delay)
        await self._real_sleep(delay)


async def _wait_until(predicate: Callable[[], bool], *, timeout: float = 2.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.001)


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Patch the listener constants to small values and record the listener's sleeps."""
    monkeypatch.setattr(svc, "VALUE_CHANGE_RETRY_INITIAL", _RETRY_INITIAL)
    monkeypatch.setattr(svc, "VALUE_CHANGE_RETRY_MAX", _RETRY_MAX)
    monkeypatch.setattr(svc, "VALUE_CHANGE_NO_FREE_CLIENT_RETRY", _NO_FREE_CLIENT_RETRY)
    monkeypatch.setattr(svc, "VALUE_CHANGE_READY_CHECK_INTERVAL", _READY_CHECK_INTERVAL)
    monkeypatch.setattr(svc, "VALUE_CHANGE_STRUCTURE_SCAN_MIN_INTERVAL", 0.0)
    monkeypatch.setattr(svc, "VALUE_CHANGE_UNSUBSCRIBE_TIMEOUT", _UNSUBSCRIBE_TIMEOUT)
    recorded: list[float] = []
    monkeypatch.setattr(svc, "asyncio", _AsyncioProxy(sleeps=recorded))
    return recorded


@pytest.fixture
async def harness(sleeps: list[float]) -> AsyncGenerator[_Harness]:
    """Return a harness; the listener is stopped on teardown."""
    h = _Harness()
    yield h
    await h.listener.stop()


def _backoff_sleeps(sleeps: list[float]) -> list[float]:
    return [s for s in sleeps if s != _READY_CHECK_INTERVAL]


def _records(caplog: pytest.LogCaptureFixture, level: int) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == _LOGGER_NAME and r.levelno == level]


async def test_no_subscribe_before_first_scan(harness: _Harness, sleeps: list[float]) -> None:
    """Generation 0 blocks the subscribe; generation 1 lets it happen once."""
    harness.sink.sysvar_scan_generation = 0
    await harness.listener.start()
    await _wait_until(lambda: sleeps.count(_READY_CHECK_INTERVAL) >= 5)
    assert harness.calls("subscribe") == []
    assert harness.calls("supported") == []

    harness.sink.sysvar_scan_generation = 1
    await _wait_until(lambda: harness.client.polls_waiting == 1)
    assert harness.calls("subscribe") == [("subscribe", "c1")]


async def test_unsupported_backend_ends_task(harness: _Harness, caplog: pytest.LogCaptureFixture) -> None:
    """is_value_change_supported False ends the task with one INFO log and no subscribe."""
    caplog.set_level(logging.INFO, logger=_LOGGER_NAME)
    harness.client.supported = False
    assert harness.listener.value_change_supported is None
    await harness.listener.start()
    task = harness.listener._task
    assert task is not None
    await asyncio.wait_for(task, timeout=2.0)
    assert harness.log == [("supported",)]
    assert harness.listener.value_change_supported is False
    assert len(_records(caplog, logging.INFO)) == 1
    assert _records(caplog, logging.WARNING) == []


async def test_resync_before_first_poll(harness: _Harness) -> None:
    """After subscribe, getValues runs before the first poll and its changes are applied."""
    harness.sink.known.add("1")
    harness.client.get_values_results.append(_changes(("1", 5)))
    await harness.listener.start()
    await _wait_until(lambda: harness.client.polls_waiting == 1)
    assert harness.listener.value_change_supported is True
    assert harness.log == [
        ("supported",),
        ("subscribe", "c1"),
        ("get_values", "c1"),
        ("apply", (("1", 5),)),
        ("poll", "c1"),
    ]


async def test_poll_changes_applied(harness: _Harness) -> None:
    """Changes returned by a poll are written to the sink."""
    harness.sink.known.update({"1", "2"})
    await harness.listener.start()
    await _wait_until(lambda: harness.client.polls_waiting == 1)
    harness.client.poll_queue.put_nowait(_changes(("1", True), ("2", 3.5)))
    await _wait_until(lambda: len(harness.calls("poll")) == 2)
    assert harness.log[-2:] == [("apply", (("1", True), ("2", 3.5))), ("poll", "c1")]


async def test_lost_triggers_resync_after_apply(harness: _Harness) -> None:
    """Lost > 0: the changes are applied first, then getValues is called."""
    harness.sink.known.update({"1", "2"})
    await harness.listener.start()
    await _wait_until(lambda: harness.client.polls_waiting == 1)
    harness.client.get_values_results.append(_changes(("2", "x")))
    harness.client.poll_queue.put_nowait(_changes(("1", 1), lost=3))
    await _wait_until(lambda: len(harness.calls("poll")) == 2)
    assert harness.log[-4:] == [
        ("apply", (("1", 1),)),
        ("get_values", "c1"),
        ("apply", (("2", "x"),)),
        ("poll", "c1"),
    ]


async def test_no_connection_discard_backoff_resubscribe(
    harness: _Harness, sleeps: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    """NoConnection on poll: old client discarded, backoff, new subscribe + resync; one WARNING; INFO on recovery."""
    caplog.set_level(logging.INFO, logger=_LOGGER_NAME)
    harness.client.poll_queue.put_nowait(NoConnectionException("down"))
    harness.client.subscribe_errors.extend([None, NoConnectionException("down")])
    await harness.listener.start()
    await _wait_until(lambda: harness.client.polls_waiting == 1 and len(harness.calls("subscribe")) == 3)
    assert harness.log == [
        ("supported",),
        ("subscribe", "c1"),
        ("get_values", "c1"),
        ("poll", "c1"),
        ("unsubscribe", "c1"),
        ("supported",),
        ("subscribe", None),
        ("supported",),
        ("subscribe", "c2"),
        ("get_values", "c2"),
        ("poll", "c2"),
    ]
    assert _backoff_sleeps(sleeps) == [_RETRY_INITIAL, _RETRY_INITIAL * 2]
    warnings = _records(caplog, logging.WARNING)
    assert len(warnings) == 1
    # subscribe + resync alone do not count as recovered; the first completed poll does
    assert _records(caplog, logging.INFO) == []
    harness.client.poll_queue.put_nowait(_EMPTY)
    await _wait_until(lambda: harness.client.polls_waiting == 1 and len(harness.calls("poll")) == 3)
    infos = _records(caplog, logging.INFO)
    assert len(infos) == 1  # recovered
    assert infos[0].created >= warnings[0].created


async def test_repeated_poll_failures_warn_once(harness: _Harness, caplog: pytest.LogCaptureFixture) -> None:
    """Repeated poll failures (subscribe succeeds each time) log exactly one WARNING."""
    caplog.set_level(logging.INFO, logger=_LOGGER_NAME)
    harness.client.poll_queue.put_nowait(NoConnectionException("down"))
    harness.client.poll_queue.put_nowait(NoConnectionException("down"))
    await harness.listener.start()
    await _wait_until(lambda: harness.client.polls_waiting == 1 and len(harness.calls("subscribe")) == 3)
    assert [e for e in harness.log if e[0] == "unsubscribe"] == [("unsubscribe", "c1"), ("unsubscribe", "c2")]
    assert len(_records(caplog, logging.WARNING)) == 1


async def test_unknown_client_resubscribes_then_backs_off(
    harness: _Harness, sleeps: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    """404 on poll: immediate resubscribe + resync without WARNING; a second 404 in a row: WARNING + backoff."""
    caplog.set_level(logging.INFO, logger=_LOGGER_NAME)
    harness.client.poll_queue.put_nowait(ValueChangeException("unknown client", code=404))
    await harness.listener.start()
    await _wait_until(lambda: harness.client.polls_waiting == 1 and len(harness.calls("subscribe")) == 2)
    assert [e for e in harness.log if e[0] != "apply"] == [
        ("supported",),
        ("subscribe", "c1"),
        ("get_values", "c1"),
        ("poll", "c1"),
        ("supported",),
        ("subscribe", "c2"),
        ("get_values", "c2"),
        ("poll", "c2"),
    ]
    assert _backoff_sleeps(sleeps) == []
    assert _records(caplog, logging.WARNING) == []

    harness.client.poll_queue.put_nowait(ValueChangeException("unknown client", code=404))
    await _wait_until(lambda: harness.client.polls_waiting == 1 and len(harness.calls("subscribe")) == 3)
    assert [e for e in harness.log if e[0] != "apply"][8:] == [
        ("unsubscribe", "c2"),
        ("supported",),
        ("subscribe", "c3"),
        ("get_values", "c3"),
        ("poll", "c3"),
    ]
    assert _backoff_sleeps(sleeps) == [_RETRY_INITIAL]
    assert len(_records(caplog, logging.WARNING)) == 1


async def test_no_free_client_on_subscribe(
    harness: _Harness, sleeps: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    """409 on subscribe: one WARNING, retry after the NO_FREE_CLIENT delay."""
    caplog.set_level(logging.INFO, logger=_LOGGER_NAME)
    harness.client.subscribe_errors.extend(
        [ValueChangeException("no free client", code=409), ValueChangeException("no free client", code=409)]
    )
    await harness.listener.start()
    await _wait_until(lambda: harness.client.polls_waiting == 1)
    assert [e for e in harness.log if e[0] != "apply"] == [
        ("supported",),
        ("subscribe", None),
        ("supported",),
        ("subscribe", None),
        ("supported",),
        ("subscribe", "c1"),
        ("get_values", "c1"),
        ("poll", "c1"),
    ]
    assert harness.calls("unsubscribe") == []
    assert _backoff_sleeps(sleeps) == [_NO_FREE_CLIENT_RETRY, _NO_FREE_CLIENT_RETRY]
    assert len(_records(caplog, logging.WARNING)) == 1


async def test_backoff_doubles_and_resets(harness: _Harness, sleeps: list[float]) -> None:
    """Backoff doubles up to RETRY_MAX and resets after a successful poll."""
    for _ in range(5):
        harness.client.poll_queue.put_nowait(NoConnectionException("down"))
    harness.client.poll_queue.put_nowait(_EMPTY)  # successful poll on c6
    harness.client.poll_queue.put_nowait(NoConnectionException("down"))  # second poll on c6 fails
    await harness.listener.start()
    await _wait_until(lambda: harness.client.polls_waiting == 1 and len(harness.calls("subscribe")) == 7)
    assert _backoff_sleeps(sleeps) == [0.01, 0.02, 0.04, 0.08, 0.08, 0.01]


async def test_stop_cancels_poll_and_unsubscribes(harness: _Harness) -> None:
    """stop() during a waiting poll cancels it and unsubscribes the current client."""
    await harness.listener.start()
    await _wait_until(lambda: harness.client.polls_waiting == 1)
    task = harness.listener._task
    await harness.listener.stop()
    assert task is not None
    assert task.done()
    assert harness.log[-2:] == [("poll_cancelled", "c1"), ("unsubscribe", "c1")]
    assert not harness.listener.is_active
    # a second stop is a no-op
    await harness.listener.stop()
    assert harness.calls("unsubscribe") == [("unsubscribe", "c1")]


async def test_stop_never_started_is_noop(harness: _Harness) -> None:
    """stop() without start() does nothing."""
    await harness.listener.stop()
    assert harness.log == []
    assert harness.listener._task is None


@pytest.mark.parametrize("not_ready", ["client_unavailable", "state_stopped"])
async def test_not_ready_discards_client(harness: _Harness, not_ready: str) -> None:
    """Not ready while polling: client discarded, no further polls until ready again."""
    await harness.listener.start()
    await _wait_until(lambda: harness.client.polls_waiting == 1)
    if not_ready == "client_unavailable":
        harness.primary_client.available = False
    else:
        harness.central_info.state = CentralState.STOPPED
    harness.client.poll_queue.put_nowait(_EMPTY)
    await _wait_until(lambda: harness.calls("unsubscribe") == [("unsubscribe", "c1")])
    await asyncio.sleep(0.05)
    assert harness.calls("poll") == [("poll", "c1")]
    assert harness.calls("subscribe") == [("subscribe", "c1")]

    harness.primary_client.available = True
    harness.central_info.state = CentralState.DEGRADED
    await _wait_until(lambda: harness.client.polls_waiting == 1 and len(harness.calls("subscribe")) == 2)
    assert harness.calls("poll") == [("poll", "c1"), ("poll", "c2")]


async def test_unknown_id_triggers_one_scan_then_remembered(harness: _Harness) -> None:
    """Unknown id: one scan; still unknown after the scan -> remembered; ignored ids never scan."""
    await harness.listener.start()
    await _wait_until(lambda: harness.client.polls_waiting == 1)
    harness.client.poll_queue.put_nowait(_changes(("99", 1)))
    await _wait_until(lambda: len(harness.calls("poll")) == 2)
    assert harness.calls("fetch_sysvar_data") == [("fetch_sysvar_data", False)]
    assert harness.sink.sysvar_scan_generation == 2

    harness.client.poll_queue.put_nowait(_changes(("99", 2)))
    harness.client.poll_queue.put_nowait(_changes(("40", 1), ("41", 2)))
    await _wait_until(lambda: len(harness.calls("poll")) == 4)
    assert harness.calls("fetch_sysvar_data") == [("fetch_sysvar_data", False)]


async def test_unknown_id_resolved_by_scan_not_remembered(harness: _Harness) -> None:
    """An id that gets a data point by the scan is not remembered; a later unknown id scans again."""
    harness.fetcher.creates.add("50")
    await harness.listener.start()
    await _wait_until(lambda: harness.client.polls_waiting == 1)
    harness.client.poll_queue.put_nowait(_changes(("50", 1)))
    await _wait_until(lambda: len(harness.calls("poll")) == 2)
    assert harness.listener._foreign_vids == {"40", "41"}
    harness.client.poll_queue.put_nowait(_changes(("51", 1)))
    await _wait_until(lambda: len(harness.calls("poll")) == 3)
    assert len(harness.calls("fetch_sysvar_data")) == 2
    assert "51" in harness.listener._foreign_vids


async def test_structure_scan_rate_limited(harness: _Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    """Scans for unknown ids are rate-limited by STRUCTURE_SCAN_MIN_INTERVAL."""
    monkeypatch.setattr(svc, "VALUE_CHANGE_STRUCTURE_SCAN_MIN_INTERVAL", 0.2)
    harness.fetcher.increments_generation = False  # scan skipped: id not remembered
    await harness.listener.start()
    await _wait_until(lambda: harness.client.polls_waiting == 1)
    harness.client.poll_queue.put_nowait(_changes(("77", 1)))
    harness.client.poll_queue.put_nowait(_changes(("77", 2)))
    await _wait_until(lambda: len(harness.calls("poll")) == 3)
    assert len(harness.calls("fetch_sysvar_data")) == 1

    await asyncio.sleep(0.25)
    harness.client.poll_queue.put_nowait(_changes(("77", 3)))
    await _wait_until(lambda: len(harness.calls("poll")) == 4)
    assert len(harness.calls("fetch_sysvar_data")) == 2


async def test_unexpected_exception_backs_off_and_resubscribes(
    harness: _Harness, sleeps: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    """A non-Homematic exception from a poll does not end the listener: discard, backoff, resubscribe."""
    caplog.set_level(logging.INFO, logger=_LOGGER_NAME)
    harness.client.poll_queue.put_nowait(RuntimeError("boom"))
    await harness.listener.start()
    await _wait_until(lambda: harness.client.polls_waiting == 1 and len(harness.calls("subscribe")) == 2)
    task = harness.listener._task
    assert task is not None
    assert not task.done()
    assert harness.calls("unsubscribe") == [("unsubscribe", "c1")]
    assert _backoff_sleeps(sleeps) == [_RETRY_INITIAL]
    assert len(_records(caplog, logging.WARNING)) == 1


async def test_stop_survives_unsubscribe_error(harness: _Harness) -> None:
    """A non-Homematic exception from unsubscribe does not leave stop()."""
    harness.client.unsubscribe_error = RuntimeError("boom")
    await harness.listener.start()
    await _wait_until(lambda: harness.client.polls_waiting == 1)
    await harness.listener.stop()
    assert harness.calls("unsubscribe") == [("unsubscribe", "c1")]
    assert not harness.listener.is_active


@pytest.mark.parametrize(
    "kwargs",
    [
        {"sysvar_value_change_max_wait_ms": 0},
        {"sysvar_value_change_max_wait_ms": 999},
        {"sysvar_value_change_max_wait_ms": 60001},
        {"sysvar_value_change_min_wait_ms": -1},
    ],
)
def test_schedule_timer_config_rejects_wait_out_of_range(kwargs: dict[str, int]) -> None:
    """MaxWait outside 1000..60000 ms and a negative minWait are rejected."""
    with pytest.raises(ValidationError):
        ScheduleTimerConfig(**kwargs)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"sysvar_value_change_max_wait_ms": 1000},
        {"sysvar_value_change_max_wait_ms": 60000},
        {"sysvar_value_change_min_wait_ms": 0},
    ],
)
def test_schedule_timer_config_accepts_wait_bounds(kwargs: dict[str, int]) -> None:
    """The bounds themselves are accepted."""
    ScheduleTimerConfig(**kwargs)
