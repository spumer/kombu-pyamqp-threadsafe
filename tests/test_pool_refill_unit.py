"""Unit tests for the channel pool refill contracts, on fakes and without a broker.

Three contracts are pinned here:

- ``KombuConnection.collect()`` asks the pooled channels of the low-level
  connection to close with a raw ``Channel.Close`` frame while the transport
  is alive, then detaches a connection whose ``collect(self)`` stays unchanged;
- ``ThreadSafeChannelPool.release()`` keeps the slot of a dead leased channel;
- ``ThreadSafeChannelPool.prepare()`` never hands out a dead channel.

Slot arithmetic is read by counts. Pool items are never compared by value:
``lazy.__eq__`` evaluates the placeholder and opens a channel.
"""

import contextlib
import logging
import threading
import weakref
from collections.abc import Callable
from unittest.mock import Mock

import pytest
from amqp import RecoverableConnectionError, spec
from amqp.exceptions import AMQPError, RecoverableChannelError
from kombu.exceptions import ChannelLimitExceeded
from vine import promise

from kombu_pyamqp_threadsafe import (
    KombuConnection,
    ThreadSafeChannel,
    ThreadSafeChannelPool,
    ThreadSafeConnection,
)

POOL_LIMIT = 3
GROWN_LIMIT = 2
REGROWN_LIMIT = 3
CLOSE_FRAME = (spec.Channel.Close, "BsBB", (0, "", 0, 0))


def _slots(pool):
    """Считаем места, когда нет незавершённых выдач текущего поколения."""
    return len(pool._resource.queue) + len(pool._dirty)


def _only_placeholders(pool):
    """True when every queued slot is an unopened placeholder."""
    return all(callable(item) for item in pool._resource.queue)


# ====================
# Fakes
# ====================


class RecordingChannel:
    """A channel of the connection: writes every frame to its own and the shared log."""

    def __init__(self, events, *, pooled=False, write_error=None):
        self.events = events
        self.channel_pool = object() if pooled else None
        self.write_error = write_error
        self.sent = []

    def send_method(self, sig, argsig, args, content=None, **kwargs):
        if self.write_error is not None:
            raise self.write_error
        self.sent.append((sig, argsig, args))
        self.events.append("frame")

    def collect(self):
        pass


class FakeTransport:
    """A socket transport."""

    def __init__(self, events, *, connected=True):
        self.events = events
        self.connected = connected

    def close(self):
        self.events.append("socket.close")


class FakeDrainer:
    """The dedicated reader thread of a connection."""

    def __init__(self, events):
        self.events = events

    def stop(self):
        self.events.append("drainer.stop")


class FakeLowLevelConnection:
    """The current low-level connection of a KombuConnection, without a socket."""

    def __init__(self):
        self.connected = True
        self.channels = {}
        self.collected = False

    def drain_events(self, timeout=0, _nodispatch=False):
        raise TimeoutError

    def collect(self):
        self.connected = False
        self.collected = True


class FakeChannel:
    """A pooled channel as the pool sees it: usable or not, bound to a pool or not."""

    def __init__(self, connection=None, *, usable=True, owner_error=None):
        self.connection = connection
        self.usable = usable
        self.owner_error = owner_error
        self.channel_pool = None
        self._pool_origin = None
        self.collected = False

    def is_usable(self):
        return self.usable and self.connection is not None

    def _bind_to_pool(self, pool):
        self.channel_pool = pool
        self._pool_origin = weakref.ref(pool)

    def change_owner(self, new_owner):
        if self.connection is None:
            raise RecoverableConnectionError("connection already closed")
        if self.owner_error is not None:
            raise self.owner_error
        self.owner = new_owner

    def collect(self):
        self.usable = False
        self.collected = True
        self.connection = None
        self.channel_pool = None

    def close(self):
        self.collect()

    def force_close(self):
        self.collect()

    def __enter__(self):
        """Return self so the channel can be used in a with statement."""
        return self

    def __exit__(self, *args):
        """Release the channel back to its pool, or collect it when unbound."""
        if self.channel_pool is not None:
            self.channel_pool.release(self)
        else:
            self.collect()


class ChannelSource:
    """Stand-in for ``KombuConnection.channel``: what the pool opens channels through.

    ``outcomes`` are what the first calls give, one per call: a channel is
    returned, an exception is raised. Once none is left, a call opens a usable
    channel, or raises ``error`` when one is set.
    """

    def __init__(self, connection=None):
        self.connection = connection
        self.error = None
        self.opened = []
        self.outcomes = []
        self.before_open: Callable[[], None] | None = None

    def __call__(self):
        if self.before_open is not None:
            self.before_open()
        if self.outcomes:
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        if self.error is not None:
            raise self.error
        channel = FakeChannel(self.connection._connection if self.connection else None)
        self.opened.append(channel)
        return channel


# ====================
# Fixtures
# ====================


@pytest.fixture
def events():
    """One timeline shared by the fakes: shows what happened in which order."""
    return []


def _bare_connection(events, *, transport, channels, drainer=None, connection_cls=ThreadSafeConnection):
    """Создаём соединение без открытия сокета, сохраняя регистрацию каналов py-amqp."""
    connection = connection_cls()
    connection._drainer = drainer
    connection._transport = transport
    connection.channels = {0: connection, **channels}
    connection.send_method = Mock(side_effect=lambda *args, **kwargs: events.append("frame"))
    return connection


class PlainCollectConnection(ThreadSafeConnection):
    """A subclass that keeps the upstream ``collect(self)`` signature."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.collect_calls = 0

    def collect(self):
        self.collect_calls += 1
        return super().collect()


class RaisingCollectConnection(ThreadSafeConnection):
    """A subclass whose own ``collect(self)`` body raises a TypeError."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.collect_calls = 0

    def collect(self):
        self.collect_calls += 1
        raise TypeError("bug inside application collect")


def _outer_connection(low_level, *, pool=None):
    """Wire a low-level connection into KombuConnection without opening a socket."""
    connection = KombuConnection("amqp://")
    connection._transport = connection.create_transport()
    connection._connection = low_level
    if pool is not None:
        _register_pool(connection, pool)
    return connection


@pytest.fixture
def live_transport(events):
    """A transport whose socket is open: a frame can still be written through it."""
    return FakeTransport(events, connected=True)


@pytest.fixture(params=["no_transport", "closed_socket"])
def dead_transport(request, events):
    """The two ways a transport is dead: gone, or there with its socket closed."""
    if request.param == "no_transport":
        return None
    return FakeTransport(events, connected=False)


@pytest.fixture
def channel_source():
    """The channel source shared by the test and the pool's placeholders."""
    return ChannelSource()


def _register_pool(connection, pool):
    """Wire a pool into KombuConnection the way default_channel_pool does."""
    connection._default_channel_pool = pool
    pool._bind_connection(connection._connection)
    connection._connection._pool_ref = weakref.ref(pool)
    return pool


@pytest.fixture
def pool(channel_source, monkeypatch):
    """A pool of POOL_LIMIT slots that opens channels from the source, never from a broker.

    ``channel`` is replaced before the pool exists, so every placeholder the pool
    ever holds leads to the source.
    """
    connection = KombuConnection("amqp://")
    connection._connection = FakeLowLevelConnection()
    channel_source.connection = connection
    monkeypatch.setattr(connection, "channel", channel_source)
    return _register_pool(connection, ThreadSafeChannelPool(connection, limit=POOL_LIMIT))


def _leave_dead_channel_on_top_of_queue(pool):
    """Puts a dead channel on top of the queue, where a connection teardown leaves it.

    The channel goes back while it is still usable and dies afterwards: it then sits
    in the queue and is not leased.
    """
    channel = pool.acquire(block=False)
    pool.release(channel)
    channel.usable = False
    assert pool._resource.queue[-1] is channel


def _shape(pool):
    """Pool state as counts only."""
    queue = pool._resource.queue
    return len(queue), len(pool._dirty), sum(callable(item) for item in queue)


# ====================
# Pooled channel close frames and outer KombuConnection.collect()
# ====================


def test__collect__close_pool_channels_on_live_transport__one_close_frame_per_pool_channel(
    events, live_transport
):
    """Each pooled channel gets exactly one Channel.Close with reply code 0, nobody else."""
    pooled_a = RecordingChannel(events, pooled=True)
    pooled_b = RecordingChannel(events, pooled=True)
    standalone = RecordingChannel(events)
    connection = _bare_connection(
        events,
        transport=live_transport,
        channels={1: pooled_a, 2: pooled_b, 3: standalone},
    )

    connection._close_pool_channels()
    connection.collect()

    assert pooled_a.sent == [CLOSE_FRAME]
    assert pooled_b.sent == [CLOSE_FRAME]
    # Channels outside any pool and the connection itself are left alone.
    assert standalone.sent == []
    assert events == ["frame", "frame", "socket.close"]


def test__collect__close_pool_channels__frames_precede_the_socket_close(events):
    """The frames leave after the drainer stops and before the socket closes."""
    pooled_a = RecordingChannel(events, pooled=True)
    pooled_b = RecordingChannel(events, pooled=True)
    connection = _bare_connection(
        events,
        transport=FakeTransport(events, connected=True),
        channels={1: pooled_a, 2: pooled_b},
        drainer=FakeDrainer(events),
    )

    connection._close_pool_channels()
    assert events == ["drainer.stop", "frame", "frame"]

    connection.collect()

    assert events == ["drainer.stop", "frame", "frame", "drainer.stop", "socket.close"]


def test__collect__close_pool_channels_on_dead_transport__no_close_frame(events, dead_transport):
    """A dead transport has nowhere to write a frame to, so none is written."""
    pooled = RecordingChannel(events, pooled=True)
    connection = _bare_connection(events, transport=dead_transport, channels={1: pooled})

    connection._close_pool_channels()
    connection.collect()

    assert pooled.sent == []
    assert "frame" not in events


def test__collect__without_close_pool_channels__no_close_frame(events, live_transport):
    """Without the request the teardown stays frameless, transport alive or not."""
    pooled = RecordingChannel(events, pooled=True)
    connection = _bare_connection(events, transport=live_transport, channels={1: pooled})

    connection.collect()

    assert pooled.sent == []
    assert "frame" not in events


@pytest.mark.parametrize(
    "write_error",
    [OSError("broken pipe"), AMQPError("frame rejected")],
    ids=["OSError", "AMQPError"],
)
def test__collect__close_frame_write_fails_on_first_channel__step_goes_on_and_nothing_raises(
    events, live_transport, write_error, caplog
):
    """A failed write costs one channel its frame, not the rest of the teardown.

    The failure reaches the debug log with the channel and the error.
    """
    failing = RecordingChannel(events, pooled=True, write_error=write_error)
    following = RecordingChannel(events, pooled=True)
    connection = _bare_connection(
        events, transport=live_transport, channels={1: failing, 2: following}
    )
    caplog.set_level(logging.DEBUG, logger="kombu_pyamqp_threadsafe")

    connection._close_pool_channels()
    connection.collect()

    assert failing.sent == []
    assert following.sent == [CLOSE_FRAME]
    assert events == ["frame", "socket.close"]
    records = [record for record in caplog.records if record.name == "kombu_pyamqp_threadsafe"]
    assert [(record.levelno, record.getMessage()) for record in records] == [
        (logging.DEBUG, f"channel 1: close frame not sent during teardown: {write_error!r}")
    ]


def test_outer_collect_without_pool_opens_no_channels(events, live_transport, monkeypatch):
    """Очистка соединения без пула не создаёт пул или канал ради закрытия."""
    low = _bare_connection(events, transport=live_transport, channels={})
    connection = _outer_connection(low)
    monkeypatch.setattr(low, "channel", Mock(side_effect=AssertionError("channel")))
    connection.collect()
    assert connection._connection is None
    assert connection._default_channel_pool is None
    assert "frame" not in events


def test__outer_collect__subclass_with_plain_collect_signature__closes_channels_and_detaches(
    events, live_transport
):
    """KombuConnection.collect() works with an unchanged collect(self) override."""
    pooled_a = RecordingChannel(events, pooled=True)
    pooled_b = RecordingChannel(events, pooled=True)
    low_level = _bare_connection(
        events,
        transport=live_transport,
        channels={1: pooled_a, 2: pooled_b},
        drainer=FakeDrainer(events),
        connection_cls=PlainCollectConnection,
    )
    connection = _outer_connection(low_level)

    connection.collect()

    assert connection._connection is None
    assert low_level.collect_calls >= 1
    assert pooled_a.sent == [CLOSE_FRAME]
    assert pooled_b.sent == [CLOSE_FRAME]
    assert events == [
        "drainer.stop",
        "frame",
        "frame",
        "drainer.stop",
        "socket.close",
        "drainer.stop",
    ]


def test__outer_collect__repeated_before_reconnect__no_new_frames_or_channels(
    events, live_transport, monkeypatch
):
    """A second collect() before reconnect sends no frames and opens no channels."""
    pooled = RecordingChannel(events, pooled=True)
    low_level = _bare_connection(
        events,
        transport=live_transport,
        channels={1: pooled},
        connection_cls=PlainCollectConnection,
    )
    source = ChannelSource()
    connection = _outer_connection(low_level)
    monkeypatch.setattr(connection, "channel", source)
    pool = _register_pool(connection, ThreadSafeChannelPool(connection, limit=2))

    connection.collect()
    calls_after_first = low_level.collect_calls
    events_after_first = list(events)

    connection.collect()

    assert connection._connection is None
    assert low_level.collect_calls == calls_after_first
    assert events == events_after_first
    assert pooled.sent == [CLOSE_FRAME]
    assert source.opened == []
    assert _only_placeholders(pool)


def test__outer_collect__subclass_collect_raises_own_type_error__propagates_without_retry(
    events, live_transport
):
    """A TypeError raised inside collect(self) reaches the caller; there is no retry."""
    low_level = _bare_connection(
        events, transport=live_transport, channels={}, connection_cls=RaisingCollectConnection
    )
    connection = _outer_connection(low_level)

    with pytest.raises(TypeError, match="bug inside application collect"):
        connection.collect()

    assert low_level.collect_calls == 1


def test__outer_collect__write_loss_triggers_nested_collect__remaining_channels_not_written(
    events, monkeypatch
):
    """An OSError in the real frame_writer closes the socket via nested collect(); no more frames."""
    transport = FakeTransport(events, connected=True)
    first = RecordingChannel(events, pooled=True)
    second = RecordingChannel(events, pooled=True)
    low_level = _bare_connection(
        events,
        transport=transport,
        channels={1: first, 2: second},
        connection_cls=PlainCollectConnection,
    )
    source = ChannelSource()
    connection = _outer_connection(low_level)
    monkeypatch.setattr(connection, "channel", source)
    pool = _register_pool(connection, ThreadSafeChannelPool(connection, limit=2))
    writes = []

    def broken_write(*args):
        writes.append(args)
        transport.connected = False
        raise BrokenPipeError("broken pipe")

    low_level.frame_writer = broken_write
    writer = low_level.frame_writer
    assert writer is not None
    first.send_method = Mock(
        side_effect=lambda sig, argsig, args, **kwargs: writer(1, 1, sig, args, None)
    )
    second.send_method = Mock(
        side_effect=lambda sig, argsig, args, **kwargs: writer(1, 2, sig, args, None)
    )

    connection.collect()

    assert connection._connection is None
    assert len(writes) == 1
    assert second.send_method.call_count == 0
    assert "socket.close" in events
    assert source.opened == []
    assert _only_placeholders(pool)


# ====================
# ThreadSafeChannelPool.release(): slot arithmetic
# ====================


def test__release__dead_leased_channel__its_slot_goes_to_a_placeholder(pool):
    """A dead channel leaving the leased set hands its slot to a new placeholder."""
    channel = pool.acquire(block=False)
    channel.usable = False

    pool.release(channel)

    assert not pool._dirty
    assert _slots(pool) == POOL_LIMIT
    assert _only_placeholders(pool)


def test__release__dead_channel_that_is_not_leased__pool_is_left_unchanged(pool):
    """A repeated release of a dead channel neither adds nor removes a slot."""
    channel = pool.acquire(block=False)
    channel.usable = False
    pool.release(channel)
    before = _shape(pool)

    pool.release(channel)

    assert _shape(pool) == before


def test__release__usable_channel__goes_back_to_the_queue(pool):
    """A usable channel is returned to the queue, as before."""
    channel = pool.acquire(block=False)

    pool.release(channel)

    assert not pool._dirty
    # Identity, not `in`: comparing against a placeholder would evaluate it.
    assert any(item is channel for item in pool._resource.queue)
    assert _slots(pool) == POOL_LIMIT


# ====================
# ThreadSafeChannelPool.prepare(): only usable channels leave the pool
# ====================


def test__prepare__dead_channel__replaced_by_a_new_channel_bound_to_the_pool(pool, channel_source):
    """A dead channel taken from the queue is swapped for a fresh one before it is handed out."""
    dead = FakeChannel(usable=False)

    handed_out = pool.prepare(dead)

    assert handed_out is not dead, "a dead channel was handed out"
    assert handed_out is channel_source.opened[0]
    assert handed_out.is_usable()
    assert handed_out.channel_pool is pool


def test__prepare__opening_the_replacement_fails__error_propagates_without_mutating_pool(
    pool, channel_source
):
    """prepare() propagates the open error; slot restoration belongs to acquire()."""
    _leave_dead_channel_on_top_of_queue(pool)
    error = RecoverableConnectionError("broker unreachable")
    channel_source.error = error
    taken = pool._resource.get_nowait()

    with pytest.raises(RecoverableConnectionError) as exc_info:
        pool.prepare(taken)

    assert exc_info.value is error
    assert taken not in pool._dirty


def test__acquire__opening_the_replacement_fails__pool_keeps_its_limit_in_slots(
    pool, channel_source
):
    """A failed acquire hands out nothing and leaves exactly `limit` slots behind."""
    _leave_dead_channel_on_top_of_queue(pool)
    channel_source.error = RecoverableConnectionError("broker unreachable")

    with pytest.raises(RecoverableConnectionError):
        pool.acquire(block=False)

    assert not pool._dirty
    assert _only_placeholders(pool)
    assert _slots(pool) == POOL_LIMIT


def test__acquire__replacement_of_a_placeholder_fails__no_slot_is_added(pool, channel_source):
    """A placeholder that evaluated into a dead channel is put back once: no slot is added.

    A fresh queue holds placeholders only. The one taken evaluates into a dead
    channel, and opening its replacement fails.
    """
    assert _only_placeholders(pool)
    error = RecoverableConnectionError("broker unreachable")
    channel_source.outcomes = [FakeChannel(usable=False), error]

    with pytest.raises(RecoverableConnectionError) as exc_info:
        pool.acquire(block=False)

    assert exc_info.value is error
    # Both outcomes were used: the placeholder evaluated into the dead channel,
    # then opening its replacement failed.
    assert not channel_source.outcomes
    assert not pool._dirty
    assert _only_placeholders(pool)
    assert _slots(pool) == POOL_LIMIT


# ====================
# Connection replacement without prior collect(): ownership of slots
# ====================


def _replace_low_level_connection(connection, new_connection=None):
    """Runs the production factory hook with a fresh low-level connection."""
    if new_connection is None:
        new_connection = FakeLowLevelConnection()
    connection._establish_connection = lambda: new_connection
    connection._connection_factory()
    return new_connection


def _assert_full_usable_capacity(pool, expected_connection, limit):
    """Every slot can be leased at once on the expected connection; one more is refused."""
    with contextlib.ExitStack() as leases:
        channels = [
            leases.enter_context(pool.acquire(block=True, timeout=1)) for _ in range(limit)
        ]
        assert all(ch.is_usable() for ch in channels)
        assert all(ch.connection is expected_connection for ch in channels)
        assert len({id(ch) for ch in channels}) == limit
        with pytest.raises(ChannelLimitExceeded):
            pool.acquire(block=False)
    assert not pool._dirty


def test__connection_replaced_without_collect__held_old_channel_does_not_block_new_generation(
    monkeypatch
):
    """At limit 1 an old channel still held by a publisher must not occupy the new pool."""
    connection = KombuConnection("amqp://")
    old = FakeLowLevelConnection()
    connection._connection = old
    source = ChannelSource(connection)
    monkeypatch.setattr(connection, "channel", source)
    pool = _register_pool(connection, ThreadSafeChannelPool(connection, limit=1))
    held = pool.acquire(block=False)
    assert held.connection is old

    new = _replace_low_level_connection(connection)

    _assert_full_usable_capacity(pool, new, 1)


def test__connection_replaced_without_collect__free_usable_old_channel_is_not_handed_out(
    monkeypatch
):
    """An old channel that still looks open locally must never be handed out on a new connection."""
    connection = KombuConnection("amqp://")
    old = FakeLowLevelConnection()
    connection._connection = old
    source = ChannelSource(connection)
    monkeypatch.setattr(connection, "channel", source)
    pool = _register_pool(connection, ThreadSafeChannelPool(connection, limit=1))
    free_old = pool.acquire(block=False)
    pool.release(free_old)
    assert free_old.is_usable()

    new = _replace_low_level_connection(connection)

    _assert_full_usable_capacity(pool, new, 1)
    assert not any(item is free_old for item in pool._resource.queue)


def test__blocking_acquire__kombu_setup_adds_slot__waiter_wakes(pool, monkeypatch):
    """При увеличении лимита kombu пополняет очередь в обход release()."""
    parked = threading.Event()
    wait = pool._cond.wait

    def mark_wait(timeout=None):
        parked.set()
        return wait(timeout)

    monkeypatch.setattr(pool._cond, "wait", mark_wait)
    acquired = threading.Event()

    def waiter():
        with pool.acquire(block=True, timeout=5):
            acquired.set()

    with contextlib.ExitStack() as held:
        for _ in range(POOL_LIMIT):
            held.enter_context(pool.acquire())
        thread = threading.Thread(target=waiter)
        thread.start()
        try:
            assert parked.wait(timeout=1)
            pool.resize(POOL_LIMIT + 1)
            assert acquired.wait(timeout=1)
        finally:
            held.close()
            thread.join(timeout=2)
    _assert_full_usable_capacity(pool, pool.connection._connection, POOL_LIMIT + 1)


def test__blocking_acquire_wakes_up_on_connection_replacement__does_not_wait_for_old_lease(
    monkeypatch
):
    """A waiter blocked behind the old generation's leases is woken when the connection is replaced."""
    connection = KombuConnection("amqp://")
    connection._connection = FakeLowLevelConnection()
    source = ChannelSource(connection)
    monkeypatch.setattr(connection, "channel", source)
    pool = _register_pool(connection, ThreadSafeChannelPool(connection, limit=1))
    held = pool.acquire(block=False)
    parked = threading.Event()
    original_wait = pool._cond.wait

    def spy_wait(timeout=None):
        parked.set()
        return original_wait(timeout)

    monkeypatch.setattr(pool._cond, "wait", spy_wait)
    acquired = []
    errors = []

    def waiter():
        try:
            channel = pool.acquire(block=True, timeout=2)
            acquired.append(channel)
            channel.release()
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=waiter)
    thread.start()
    try:
        assert parked.wait(timeout=1)
        new = _replace_low_level_connection(connection)
    finally:
        thread.join(timeout=1)

    assert not thread.is_alive()
    assert not errors
    assert len(acquired) == 1
    assert acquired[0].connection is new
    assert held.connection is not new
    _assert_full_usable_capacity(pool, new, 1)


# ====================
# Controlled acquire() races: reservation and generation checks
# ====================


@pytest.mark.parametrize("growth", [0, 1])
def test__acquire__paused_during_open_and_connection_replaced__stale_handout_rejected(
    pool, channel_source, growth
):
    """A slot taken before a reconnect must not hand out a channel opened on the old connection."""
    entered_open = threading.Event()
    resume_open = threading.Event()

    def pause_once():
        channel_source.before_open = None
        entered_open.set()
        assert resume_open.wait(timeout=2)

    channel_source.before_open = pause_once
    outcome = []

    def acquire():
        try:
            outcome.append(pool.acquire(block=True, timeout=1))
        except Exception as exc:
            outcome.append(exc)

    thread = threading.Thread(target=acquire)
    thread.start()
    try:
        assert entered_open.wait(timeout=1)
        if growth:
            pool.resize(POOL_LIMIT + growth)
        new = _replace_low_level_connection(pool.connection)
        assert _slots(pool) == POOL_LIMIT + growth
    finally:
        resume_open.set()
        thread.join(timeout=2)

    assert not thread.is_alive()
    assert len(outcome) == 1
    result = outcome[0]
    if isinstance(result, RecoverableConnectionError):
        pass
    else:
        assert result.is_usable()
        assert result.connection is new
        result.release()
    assert pool.connection._connection is new
    _assert_full_usable_capacity(pool, new, POOL_LIMIT + growth)


def test__acquire__paused_before_owner_change_and_connection_replaced__stale_handout_rejected(
    pool, channel_source
):
    """A connection swap between opening a channel and change_owner() must not leak the slot."""
    entered_owner = threading.Event()
    resume_owner = threading.Event()

    def open_then_pause():
        channel = FakeChannel(pool.connection._connection)
        original_change_owner = channel.change_owner

        def paused_change_owner(new_owner):
            entered_owner.set()
            assert resume_owner.wait(timeout=2)
            original_change_owner(new_owner)

        channel.change_owner = paused_change_owner
        return channel

    channel_source.outcomes = [open_then_pause()]
    outcome = []

    def acquire():
        try:
            outcome.append(pool.acquire(block=True, timeout=1))
        except Exception as exc:
            outcome.append(exc)

    thread = threading.Thread(target=acquire)
    thread.start()
    try:
        assert entered_owner.wait(timeout=1)
        new = _replace_low_level_connection(pool.connection)
    finally:
        resume_owner.set()
        thread.join(timeout=2)

    assert not thread.is_alive()
    assert len(outcome) == 1
    assert isinstance(outcome[0], RecoverableConnectionError), (
        f"stale acquire handed out {outcome[0]!r} after connection replacement"
    )
    assert pool.connection._connection is new
    _assert_full_usable_capacity(pool, new, POOL_LIMIT)


def test__acquire__second_request_while_first_is_preparing_at_limit_1__rejected_without_extra_slot(
    monkeypatch
):
    """A reservation in flight occupies the slot: a second acquire at limit 1 must not add one."""
    connection = KombuConnection("amqp://")
    connection._connection = FakeLowLevelConnection()
    source = ChannelSource(connection)
    monkeypatch.setattr(connection, "channel", source)
    pool = _register_pool(connection, ThreadSafeChannelPool(connection, limit=1))

    entered_open = threading.Event()
    resume_open = threading.Event()

    def pause_once():
        source.before_open = None
        entered_open.set()
        assert resume_open.wait(timeout=2)

    source.before_open = pause_once
    first = []

    def first_acquire():
        first.append(pool.acquire(block=True, timeout=2))

    thread = threading.Thread(target=first_acquire)
    thread.start()
    try:
        assert entered_open.wait(timeout=1)
        with pytest.raises(ChannelLimitExceeded):
            pool.acquire(block=False)
        with pytest.raises(ChannelLimitExceeded):
            pool.acquire(block=True, timeout=0.05)
        assert len(source.opened) == 0, "an extra channel was opened beyond the reservation"
    finally:
        resume_open.set()
        thread.join(timeout=2)

    assert len(first) == 1
    first[0].release()
    _assert_full_usable_capacity(pool, connection._connection, 1)


def test__acquire__change_owner_fails__slot_restored_and_full_capacity_available(pool, channel_source):
    """An error after the channel was opened must not strand its slot in the leased set."""
    error = RecoverableConnectionError("connection already closed")
    broken = FakeChannel(pool.connection._connection, owner_error=error)
    channel_source.outcomes = [broken]

    with pytest.raises(RecoverableConnectionError) as exc_info:
        pool.acquire(block=False)

    assert exc_info.value is error
    assert broken not in pool._dirty
    assert _slots(pool) == POOL_LIMIT
    _assert_full_usable_capacity(pool, pool.connection._connection, POOL_LIMIT)


def test__acquire__repeated_open_failures__full_capacity_and_no_extra_slot_after_recovery(
    pool, channel_source
):
    """Several failed opens in a row leave the same number of slots, no more and no fewer."""
    channel_source.error = RecoverableConnectionError("broker unreachable")
    for _ in range(POOL_LIMIT + 1):
        with pytest.raises(RecoverableConnectionError):
            pool.acquire(block=False)
        assert not pool._dirty
        assert _slots(pool) == POOL_LIMIT

    channel_source.error = None
    _assert_full_usable_capacity(pool, pool.connection._connection, POOL_LIMIT)


def test__late_and_repeated_release_from_retired_generation__new_generation_capacity_unchanged(
    monkeypatch
):
    """Late or duplicate returns of old channels must neither free new slots nor grow the pool."""
    connection = KombuConnection("amqp://")
    connection._connection = FakeLowLevelConnection()
    source = ChannelSource(connection)
    monkeypatch.setattr(connection, "channel", source)
    pool = _register_pool(connection, ThreadSafeChannelPool(connection, limit=2))

    old_channels = [pool.acquire(block=False) for _ in range(2)]
    new = _replace_low_level_connection(connection)

    with contextlib.ExitStack() as leases:
        current = [
            leases.enter_context(pool.acquire(block=True, timeout=1)) for _ in range(2)
        ]
        for stale in old_channels:
            pool.release(stale)
            pool.release(stale)
        with pytest.raises(ChannelLimitExceeded):
            pool.acquire(block=False)
        with pytest.raises(ChannelLimitExceeded):
            pool.acquire(block=True, timeout=0.05)
        assert all(ch.connection is new and ch in pool._dirty for ch in current)

    _assert_full_usable_capacity(pool, new, 2)


# ====================
# ThreadSafeConnection.collect(): origin flag and real frame writer
# ====================


def test__collect__channel_detached_by_close__still_gets_close_frame(events, live_transport):
    """close() detaches the return binding before returning; collect() still sees a pool channel."""
    pool = ThreadSafeChannelPool(KombuConnection("amqp://"), limit=1)
    connection = _bare_connection(events, transport=live_transport, channels={})
    channel = _real_channel(connection, pool)
    channel.close()
    assert channel.channel_pool is None

    connection._close_pool_channels()
    connection.collect()

    assert isinstance(channel, _ObservedChannel)
    assert channel.sent == [CLOSE_FRAME]


def test__real_frame_writer_failure_during_close__cleanup_finishes_without_waiting(events):
    """A socket error inside the real frame_writer wrapper triggers nested collect() and finishes."""
    transport = FakeTransport(events, connected=True)
    connection = _bare_connection(events, transport=transport, channels={})
    connection._drainer = None

    def broken_write(*args, **kwargs):
        transport.connected = False
        raise BrokenPipeError("broken pipe")

    connection.frame_writer = broken_write
    pooled = RecordingChannel(events, pooled=True)
    writer = connection.frame_writer
    assert writer is not None
    pooled.send_method = Mock(side_effect=lambda sig, argsig, args, **kwargs: writer(1, 1, sig, args, None))
    connection.channels = {0: connection, 1: pooled}

    connection._close_pool_channels()
    connection.collect()

    assert "socket.close" in events


# ====================
# Real ThreadSafeChannel: stale hand-out cleanup and origin lifetime
# ====================


def _real_connection(events):
    """A ThreadSafeConnection able to register real channels and answer Channel.Close."""
    return _bare_connection(events, transport=FakeTransport(events), channels={})


class _ObservedChannel(ThreadSafeChannel):
    sent: list


def _real_channel(connection, pool, *, close_error=None):
    """Используем настоящий канал, подменяя только ответы брокера."""
    channel = _ObservedChannel(connection)
    channel.is_open = True
    channel.sent = []

    def send_method(sig, argsig, args, **kwargs):
        channel.sent.append((sig, argsig, args))
        if sig == spec.Channel.Close and kwargs.get("wait") == spec.Channel.CloseOk:
            if close_error is not None:
                raise close_error
            channel.collect()

    channel.send_method = Mock(side_effect=send_method)
    if pool is not None:
        channel._bind_to_pool(pool)
    return channel


def test__acquire__own_reconnect_discards_intermediate_channel_without_leak(events, monkeypatch):
    """When the first acquire itself reconnects, its stale channel must be closed on the broker."""
    connection = KombuConnection("amqp://")
    connection._connection = _real_connection(events)
    opened = []
    next_channel = None

    def open_channel():
        nonlocal next_channel
        if next_channel is None:
            # What KombuConnection.channel() does when the low-level socket is dead:
            # the factory replaces the connection and retires the reserved generation.
            _replace_low_level_connection(connection, _real_connection(events))
            next_channel = _real_channel(connection._connection, None)
            opened.append(next_channel)
            return next_channel
        channel = _real_channel(connection._connection, None)
        opened.append(channel)
        return channel

    monkeypatch.setattr(connection, "channel", open_channel)
    pool = _register_pool(connection, ThreadSafeChannelPool(connection, limit=POOL_LIMIT))

    channel = pool.acquire(block=False)
    try:
        assert channel.connection is connection._connection
        stale, live = opened
        assert live is channel
        assert connection._connection.channels is not None
        assert stale not in connection._connection.channels.values()
        assert stale.channel_id is None
        assert stale.sent == [CLOSE_FRAME]
        live_ids = {leased.channel_id for leased in pool._dirty}
        assert set(connection._connection.channels) - {0} == live_ids
        assert list(connection._connection._used_channel_ids) == sorted(live_ids)
        assert len(pool._dirty) == 1
    finally:
        if channel.channel_pool is not None:
            channel.release()


@pytest.mark.parametrize("error", [OSError("socket write failed"), TimeoutError("CloseOk timed out")])
def test__acquire__own_reconnect_force_close_fails__slot_restored_for_retry(
    events, monkeypatch, error
):
    """A failing force_close() of the intermediate channel must not lose its pool slot."""
    connection = KombuConnection("amqp://")
    connection._connection = _real_connection(events)
    opened = []

    def open_channel():
        if not opened:
            _replace_low_level_connection(connection, _real_connection(events))
            channel = _real_channel(connection._connection, None, close_error=error)
        else:
            channel = _real_channel(connection._connection, None)
        opened.append(channel)
        return channel

    monkeypatch.setattr(connection, "channel", open_channel)
    pool = _register_pool(connection, ThreadSafeChannelPool(connection, limit=POOL_LIMIT))

    with pytest.raises(type(error), match=str(error)):
        pool.acquire(block=False)

    assert not pool._dirty
    assert _slots(pool) == POOL_LIMIT
    _assert_full_usable_capacity(pool, connection._connection, POOL_LIMIT)


def test__acquire__same_generation_stale_channel_cleanup_fails__slot_restored(
    pool, channel_source, monkeypatch
):
    """When a same-generation channel turns unusable and cleanup raises, its slot still returns."""
    broken = FakeChannel(pool.connection._connection)
    checks = iter([True, False])
    monkeypatch.setattr(broken, "is_usable", lambda: next(checks, False))
    monkeypatch.setattr(broken, "collect", lambda: (_ for _ in ()).throw(OSError("cleanup failed")))
    channel_source.outcomes = [broken]

    with pytest.raises(OSError, match="cleanup failed"):
        pool.acquire(block=False)

    assert not pool._dirty
    assert _slots(pool) == POOL_LIMIT
    _assert_full_usable_capacity(pool, pool.connection._connection, POOL_LIMIT)


def test__collect__cleared_channel_keeps_pool_origin(events):
    """Both close() (return to pool) and collect() leave the pool-origin marker intact."""
    connection = _real_connection(events)
    pool = ThreadSafeChannelPool(KombuConnection("amqp://"), limit=1)
    channel = _real_channel(connection, pool)

    channel.close()
    assert channel.channel_pool is None
    assert channel._pool_origin is not None
    assert channel._pool_origin() is pool

    channel.collect()
    assert channel._pool_origin is not None
    assert channel._pool_origin() is pool


def test__owner_and_cleanup_fail__reservation_is_returned(pool, channel_source, monkeypatch):
    """Ошибка очистки после сбоя смены владельца не уменьшает ёмкость."""
    broken = FakeChannel(pool.connection._connection, owner_error=RuntimeError("owner"))
    channel_source.outcomes = [broken]

    def fail_cleanup():
        raise OSError("cleanup")

    monkeypatch.setattr(broken, "collect", fail_cleanup)
    monkeypatch.setattr(broken, "force_close", fail_cleanup)
    with pytest.raises(OSError, match="cleanup") as error:
        pool.acquire()
    assert isinstance(error.value.__context__, RuntimeError)
    _assert_full_usable_capacity(pool, pool.connection._connection, POOL_LIMIT)


def test__unbounded_release__closes_broker_channel(events, monkeypatch):
    """Без лимита возврат закрывает канал вместо сохранения для следующей выдачи."""
    connection = KombuConnection("amqp://")
    connection._connection = _real_connection(events)
    monkeypatch.setattr(connection, "channel", lambda: _real_channel(connection._connection, None))
    pool = ThreadSafeChannelPool(connection, limit=None)
    channel = pool.acquire()
    channel.close()
    assert channel.connection is None


def test__force_close_all_without_closing_pool__retains_capacity(pool):
    """Пул сохраняет ёмкость при повторном использовании."""
    channel = pool.acquire()
    pool.force_close_all(close_pool=False)
    channel.release()
    _assert_full_usable_capacity(pool, pool.connection._connection, POOL_LIMIT)


def test__reusable_pool_reset__closes_live_channels_on_broker(events, monkeypatch):
    """При очистке пула брокер получает запрос закрытия канала."""
    connection = KombuConnection("amqp://")
    connection._connection = _real_connection(events)
    monkeypatch.setattr(connection, "channel", lambda: _real_channel(connection._connection, None))
    pool = ThreadSafeChannelPool(connection, limit=1)
    channel = pool.acquire()
    pool.force_close_all(close_pool=False)
    assert isinstance(channel, _ObservedChannel)
    assert channel.sent == [CLOSE_FRAME]


def test__release_binding_fails__no_channel_is_leased(pool, monkeypatch):
    """При ошибке подготовки возврата выдача ещё не принадлежит издателю."""
    with monkeypatch.context() as patch:
        patch.setattr(pool, "_install_release", Mock(side_effect=RuntimeError("release binding")))
        with pytest.raises(RuntimeError, match="release binding"):
            pool.acquire()
    _assert_full_usable_capacity(pool, pool.connection._connection, POOL_LIMIT)


# ====================
# Pool resize during an in-flight channel open
# ====================


def _capacity_with_reservations(pool):
    """Queued, in-flight and leased slots of the current pool generation."""
    return len(pool._resource.queue) + getattr(pool, "_in_flight", 0) + len(pool._dirty)


def _pool_at_limit_one(monkeypatch):
    """A live fake connection with a pool of one slot and no socket."""
    connection = KombuConnection("amqp://")
    connection._connection = FakeLowLevelConnection()
    source = ChannelSource(connection)
    monkeypatch.setattr(connection, "channel", source)
    pool = _register_pool(connection, ThreadSafeChannelPool(connection, limit=1))
    return connection, source, pool


def test_resize_preserves_shrink_and_unbounded_modes(monkeypatch):
    """Обычное уменьшение лимита требует возврата выданного канала."""
    connection, _, pool = _pool_at_limit_one(monkeypatch)
    pool.resize(GROWN_LIMIT)
    with pool.acquire() as held:
        with pytest.raises(RuntimeError, match="Can't shrink pool"):
            pool.resize(1, force=False, ignore_errors=False, reset=False)
        assert held.is_usable()
        assert pool.limit == GROWN_LIMIT
    pool.resize(1)
    _assert_full_usable_capacity(pool, connection._connection, 1)
    pool.resize(0)
    with pool.acquire() as first, pool.acquire() as second:
        assert first is not second
        assert first.is_usable()
        assert second.is_usable()


def _start_paused_acquire(pool, source):
    """Starts an acquire in a thread that pauses after its slot was reserved."""
    entered_open = threading.Event()
    resume_open = threading.Event()
    previous_hook = source.before_open

    def pause_once():
        source.before_open = previous_hook
        entered_open.set()
        if not resume_open.wait(timeout=2):
            pytest.fail("timed out waiting for the test to resume the paused channel open")

    source.before_open = pause_once
    outcome = []

    def acquire():
        try:
            outcome.append(pool.acquire(block=True, timeout=2))
        except Exception as exc:
            outcome.append(exc)

    thread = threading.Thread(target=acquire)
    thread.start()
    try:
        if not entered_open.wait(timeout=1):
            pytest.fail("acquire did not reach the paused channel open")
    except BaseException:
        resume_open.set()
        thread.join(timeout=2)
        raise
    return thread, outcome, resume_open


def test__acquire__resize_up_while_opening__holds_strict_limit_after_success(monkeypatch):
    """Growing 1 -> 2 during the first open counts the reserved slot, not a free one."""
    connection, source, pool = _pool_at_limit_one(monkeypatch)
    thread, first, resume_open = _start_paused_acquire(pool, source)
    try:
        pool.resize(GROWN_LIMIT)
        assert _capacity_with_reservations(pool) == GROWN_LIMIT
    finally:
        resume_open.set()
        thread.join(timeout=2)

    assert not thread.is_alive()
    assert len(first) == 1
    first_channel = first[0]
    assert isinstance(first_channel, FakeChannel)
    assert first_channel.connection is connection._connection
    assert _capacity_with_reservations(pool) == GROWN_LIMIT

    with contextlib.ExitStack() as leases:
        second_channel = leases.enter_context(pool.acquire(block=True, timeout=1))
        assert second_channel is not first_channel
        assert second_channel.connection is connection._connection
        assert second_channel.is_usable()
        assert len({id(first_channel), id(second_channel)}) == GROWN_LIMIT
        assert _capacity_with_reservations(pool) == GROWN_LIMIT
        with pytest.raises(ChannelLimitExceeded):
            pool.acquire(block=False)

    first_channel.release()
    assert _capacity_with_reservations(pool) == GROWN_LIMIT
    _assert_full_usable_capacity(pool, connection._connection, GROWN_LIMIT)


def test__acquire__resize_up_then_open_fails__restores_both_slots_without_reconnect(monkeypatch):
    """A failed first open after growing 1 -> 2 returns its slot to a full two-slot pool."""
    connection, source, pool = _pool_at_limit_one(monkeypatch)
    thread, first, resume_open = _start_paused_acquire(pool, source)
    open_error = RecoverableConnectionError("broker unreachable")
    try:
        pool.resize(GROWN_LIMIT)
        assert _capacity_with_reservations(pool) == GROWN_LIMIT
        source.error = open_error
    finally:
        resume_open.set()
        thread.join(timeout=2)

    assert not thread.is_alive()
    assert first == [open_error]
    assert pool.connection._connection is connection._connection
    assert not pool._dirty
    assert _only_placeholders(pool)
    assert _capacity_with_reservations(pool) == GROWN_LIMIT
    source.error = None
    _assert_full_usable_capacity(pool, connection._connection, GROWN_LIMIT)


def test__acquire__repeated_resize_up_with_two_opens__holds_final_limit_and_recovers_failed_open(
    monkeypatch,
):
    """Growing 1 -> 2 -> 3 across two in-flight opens keeps three slots on success and failure."""
    connection, source, pool = _pool_at_limit_one(monkeypatch)
    first_thread, first, resume_first = _start_paused_acquire(pool, source)
    second_error = RecoverableConnectionError("second open failed")
    try:
        pool.resize(GROWN_LIMIT)
        second_thread, second, resume_second = _start_paused_acquire(pool, source)
        try:
            pool.resize(REGROWN_LIMIT)
            assert _capacity_with_reservations(pool) == REGROWN_LIMIT
            source.error = second_error
        finally:
            resume_second.set()
            second_thread.join(timeout=2)
        source.error = None
    finally:
        resume_first.set()
        first_thread.join(timeout=2)

    assert not first_thread.is_alive()
    assert not second_thread.is_alive()
    assert len(first) == 1
    assert isinstance(first[0], FakeChannel)
    assert second == [second_error]
    assert _capacity_with_reservations(pool) == REGROWN_LIMIT
    first[0].release()
    _assert_full_usable_capacity(pool, connection._connection, REGROWN_LIMIT)


# ====================
# ThreadSafeChannelPool.replace(): reservation and slot accounting
# ====================


def test__replace__at_limit_one__restores_slot_for_a_new_channel(monkeypatch):
    """Replacing the only leased channel returns its slot instead of losing it."""
    connection, _, pool = _pool_at_limit_one(monkeypatch)
    channel = pool.acquire(block=False)

    result = pool.replace(channel)

    assert result is None
    assert channel.collected
    assert _capacity_with_reservations(pool) == 1
    replacement = pool.acquire(block=False)
    try:
        assert replacement is not channel
        assert replacement.connection is connection._connection
        assert replacement.is_usable()
    finally:
        replacement.release()
    assert _capacity_with_reservations(pool) == 1


def test__replace__multiple_leases__keeps_other_channels_and_strict_limit(pool, channel_source):
    """Replacing one of several leases closes only that channel and keeps the limit."""
    first, victim, third = (pool.acquire(block=False) for _ in range(POOL_LIMIT))

    pool.replace(victim)

    assert victim.collected
    assert not first.collected
    assert not third.collected
    assert _capacity_with_reservations(pool) == POOL_LIMIT
    replacement = pool.acquire(block=False)
    try:
        assert replacement is not victim
        assert len({id(first), id(replacement), id(third)}) == POOL_LIMIT
        with pytest.raises(ChannelLimitExceeded):
            pool.acquire(block=False)
    finally:
        replacement.release()
        first.release()
        third.release()
    assert _capacity_with_reservations(pool) == POOL_LIMIT


def _start_paused_replace(pool, channel):
    """Starts replace() in a thread that pauses inside the channel's force_close()."""
    entered_close = threading.Event()
    resume_close = threading.Event()
    original_force_close = channel.force_close

    def paused_force_close(*args, **kwargs):
        entered_close.set()
        if not resume_close.wait(timeout=2):
            pytest.fail("timed out waiting to resume the paused channel close")
        return original_force_close(*args, **kwargs)

    channel.force_close = paused_force_close
    outcome = []

    def replace():
        try:
            outcome.append(pool.replace(channel))
        except Exception as exc:
            outcome.append(exc)

    thread = threading.Thread(target=replace)
    thread.start()
    try:
        if not entered_close.wait(timeout=1):
            pytest.fail("replace did not reach the paused channel close")
    except BaseException:
        resume_close.set()
        thread.join(timeout=2)
        raise
    return thread, outcome, resume_close


def test__replace__paused_close__reserves_slot_and_wakes_waiter_on_growth(monkeypatch):
    """While replace() waits on CloseOk, the slot stays in-flight without blocking resize()."""
    _, _, pool = _pool_at_limit_one(monkeypatch)
    channel = pool.acquire(block=False)
    waiter_parked = threading.Event()
    original_wait = pool._cond.wait

    def mark_wait(timeout=None):
        waiter_parked.set()
        return original_wait(timeout)

    monkeypatch.setattr(pool._cond, "wait", mark_wait)
    waiter_channels = []

    def waiter():
        waiter_channels.append(pool.acquire(block=True, timeout=2))

    thread, outcome, resume_close = _start_paused_replace(pool, channel)
    try:
        assert _capacity_with_reservations(pool) == 1
        assert pool._cond.acquire(blocking=False), "replace held _cond across channel close"
        pool._cond.release()

        waiter_thread = threading.Thread(target=waiter)
        waiter_thread.start()
        try:
            assert waiter_parked.wait(timeout=1)
            assert waiter_channels == []
            pool.resize(GROWN_LIMIT)
            assert _capacity_with_reservations(pool) == GROWN_LIMIT
        finally:
            resume_close.set()
            thread.join(timeout=2)
            waiter_thread.join(timeout=2)
    finally:
        resume_close.set()
        thread.join(timeout=2)

    assert not thread.is_alive()
    assert not waiter_thread.is_alive()
    assert outcome == [None]
    assert len(waiter_channels) == 1
    waiter_channel = waiter_channels[0]
    try:
        assert waiter_channel is not channel
        assert _capacity_with_reservations(pool) == GROWN_LIMIT
    finally:
        waiter_channel.release()
        pool.resize(1)
    assert _capacity_with_reservations(pool) == 1


@pytest.mark.parametrize("error", [OSError("socket write failed"), TimeoutError("CloseOk timed out")])
def test__replace__close_fails__propagates_error_and_restores_slot(
    pool, channel_source, monkeypatch, error
):
    """An error from closing the old channel reaches the caller without losing the slot."""
    channel = pool.acquire(block=False)
    monkeypatch.setattr(channel, "force_close", Mock(side_effect=error))

    with pytest.raises(type(error), match=str(error)):
        pool.replace(channel)

    assert _capacity_with_reservations(pool) == POOL_LIMIT
    _assert_full_usable_capacity(pool, pool.connection._connection, POOL_LIMIT)


def test__replace__repeated_late_and_foreign_channel__capacity_and_channel_untouched(
    pool, channel_source
):
    """Only a current lease can be replaced; repeats, free returns and foreign channels are ignored."""
    foreign = FakeChannel(pool.connection._connection)
    first, second = pool.acquire(block=False), pool.acquire(block=False)

    assert pool.replace(first) is None
    assert first.collected

    assert pool.replace(first) is None
    assert _capacity_with_reservations(pool) == POOL_LIMIT

    assert pool.replace(foreign) is None
    assert not foreign.collected
    assert _capacity_with_reservations(pool) == POOL_LIMIT

    second.release()
    assert pool.replace(second) is None
    assert not second.collected
    assert _capacity_with_reservations(pool) == POOL_LIMIT


def test__replace__generation_reset_during_close__does_not_overfill_new_generation(monkeypatch):
    """A reconnect during replace() already refilled the slots; the old replace must not add one."""
    connection, _, pool = _pool_at_limit_one(monkeypatch)
    channel = pool.acquire(block=False)
    thread, outcome, resume_close = _start_paused_replace(pool, channel)
    try:
        new = _replace_low_level_connection(connection)
        assert _capacity_with_reservations(pool) == 1
    finally:
        resume_close.set()
        thread.join(timeout=2)

    assert not thread.is_alive()
    assert outcome == [None]
    assert _capacity_with_reservations(pool) == 1
    _assert_full_usable_capacity(pool, new, 1)


def test__replace__pool_closed_during_close__does_not_restore_slot(monkeypatch):
    """A pool closed while replace() waits on CloseOk stays closed and empty."""
    _, _, pool = _pool_at_limit_one(monkeypatch)
    channel = pool.acquire(block=False)
    thread, outcome, resume_close = _start_paused_replace(pool, channel)
    try:
        pool.force_close_all(close_pool=True)
    finally:
        resume_close.set()
        thread.join(timeout=2)

    assert not thread.is_alive()
    assert outcome == [None]
    assert pool.closed
    assert _capacity_with_reservations(pool) == 0
    with pytest.raises(RuntimeError, match="Acquire on closed pool"):
        pool.acquire(block=False)


def test__replace__real_channel_close_ok__reentrant_release_keeps_single_slot(events, monkeypatch):
    """CloseOk dispatches collect() -> release() inside force_close(); the slot returns exactly once."""
    connection = KombuConnection("amqp://")
    connection._connection = _real_connection(events)
    monkeypatch.setattr(connection, "channel", lambda: _real_channel(connection._connection, None))
    pool = _register_pool(connection, ThreadSafeChannelPool(connection, limit=1))
    channel = pool.acquire(block=False)

    assert pool.replace(channel) is None

    assert channel.sent == [CLOSE_FRAME]
    assert channel.channel_id is None
    assert _capacity_with_reservations(pool) == 1
    _assert_full_usable_capacity(pool, connection._connection, 1)


def test__replace__unbounded_pool__closes_channel_without_creating_slots(events, monkeypatch):
    """An unbounded pool keeps its close-on-release path and never queues placeholders."""
    connection = KombuConnection("amqp://")
    connection._connection = _real_connection(events)
    monkeypatch.setattr(connection, "channel", lambda: _real_channel(connection._connection, None))
    pool = ThreadSafeChannelPool(connection, limit=None)
    channel = pool.acquire()

    assert pool.replace(channel) is None

    assert channel.sent == [CLOSE_FRAME]
    assert not channel.is_usable()
    assert len(pool._resource.queue) == 0
    assert len(pool._dirty) == 0


# ====================
# ThreadSafeChannelPool.force_close_all(): live-connection protocol close
# ====================


def _protocol_connection(events):
    """A real low-level connection whose drain_events() answers the channel currently in wait()."""
    low = _real_connection(events)
    low._closing = []

    def drain(timeout=None):
        if not low._closing:
            raise TimeoutError("no channel close is waiting")
        channel = low._closing.pop(0)
        channel._on_wait(channel)

    low.drain_events = Mock(side_effect=drain)
    return low


def _answer_close_ok(channel):
    channel.dispatch_method(spec.Channel.CloseOk, "", None)


def _protocol_channel(connection, pool, *, on_wait=_answer_close_ok):
    """Real ThreadSafeChannel driving the real AbstractChannel.wait()/dispatch_method() path."""
    channel = _ObservedChannel(connection)
    channel.is_open = True
    channel.sent = []
    channel._on_wait = on_wait

    def send_method(sig, argsig, args, **kwargs):
        channel.sent.append((sig, argsig, args))
        wait = kwargs.get("wait")
        if wait is not None:
            connection._closing.append(channel)
            return channel.wait(wait)
        return promise()

    channel.send_method = Mock(side_effect=send_method)
    if pool is not None:
        channel._bind_to_pool(pool)
    return channel


def test__force_close_all__live_connection__protocol_closes_opened_channels_and_keeps_standalone(
    events, monkeypatch
):
    """Leased and free opened channels exchange Close/CloseOk; placeholders and standalone stay out."""
    low = _protocol_connection(events)
    connection = KombuConnection("amqp://")
    connection._connection = low
    monkeypatch.setattr(
        connection,
        "channel",
        lambda: _protocol_channel(low, None),
    )
    pool = _register_pool(connection, ThreadSafeChannelPool(connection, limit=POOL_LIMIT))

    leased = pool.acquire(block=False)
    returned = pool.acquire(block=False)
    returned.release()
    standalone = _protocol_channel(low, None)
    standalone_id = standalone.channel_id
    opened_ids = {leased.channel_id, returned.channel_id}
    assert sum(callable(item) for item in pool._resource.queue) == 1

    assert pool.force_close_all() is None

    assert pool.closed
    assert leased.sent == [CLOSE_FRAME]
    assert returned.sent == [CLOSE_FRAME]
    assert standalone.sent == []
    assert opened_ids.isdisjoint(low.channels)
    assert opened_ids.isdisjoint(low._used_channel_ids)
    assert list(low._used_channel_ids) == [standalone_id]
    assert low.channels[standalone_id] is standalone
    assert connection._connection is low
    assert low._transport.connected


def test__force_close_all__waiter_parked__wakes_waiter_and_repeated_close_sends_no_frames(
    events, monkeypatch
):
    """A waiter blocked behind a leased slot exits on close, and a second close writes nothing."""
    low = _protocol_connection(events)
    connection = KombuConnection("amqp://")
    connection._connection = low
    monkeypatch.setattr(
        connection,
        "channel",
        lambda: _protocol_channel(low, None),
    )
    pool = _register_pool(connection, ThreadSafeChannelPool(connection, limit=1))
    leased = pool.acquire(block=False)
    parked = threading.Event()
    original_wait = pool._cond.wait

    def mark_wait(timeout=None):
        parked.set()
        return original_wait(timeout)

    monkeypatch.setattr(pool._cond, "wait", mark_wait)
    outcome = []

    def waiter():
        try:
            outcome.append(pool.acquire(block=True, timeout=2))
        except Exception as exc:
            outcome.append(exc)

    waiter_thread = threading.Thread(target=waiter)
    waiter_thread.start()
    try:
        assert parked.wait(timeout=1)
        pool.force_close_all()
    finally:
        waiter_thread.join(timeout=2)

    assert not waiter_thread.is_alive()
    assert len(outcome) == 1
    assert isinstance(outcome[0], RuntimeError)
    assert str(outcome[0]) == "Acquire on closed pool"
    assert leased.sent == [CLOSE_FRAME]

    pool.force_close_all()
    assert leased.sent == [CLOSE_FRAME]


def test__force_close_all__new_pool_acquire_during_cleanup__does_not_reuse_unconfirmed_channel_id(
    events, monkeypatch
):
    """While an old channel waits for CloseOk, a new pool on the live connection takes another id."""
    low = _protocol_connection(events)
    entered_close = threading.Event()
    resume_close = threading.Event()

    def hold_close_ok(channel):
        entered_close.set()
        if not resume_close.wait(timeout=2):
            pytest.fail("timed out waiting to resume the paused pool close")
        _answer_close_ok(channel)

    connection = KombuConnection("amqp://")
    connection._connection = low
    channels = iter(
        [
            lambda: _protocol_channel(low, None, on_wait=hold_close_ok),
            lambda: _protocol_channel(low, None),
        ]
    )
    monkeypatch.setattr(connection, "channel", next(channels))
    pool = _register_pool(connection, ThreadSafeChannelPool(connection, limit=1))
    old_channel = pool.acquire(block=False)
    old_id = old_channel.channel_id
    outcome = []

    thread = threading.Thread(target=lambda: outcome.append(pool.force_close_all()))
    thread.start()
    try:
        assert entered_close.wait(timeout=1)
        new_pool = ThreadSafeChannelPool(connection, limit=1)
        new_channel = new_pool.acquire(block=False)
        try:
            assert old_id in low._used_channel_ids
            assert new_channel.channel_id != old_id
        finally:
            new_channel.release()
    finally:
        resume_close.set()
        thread.join(timeout=2)

    assert not thread.is_alive()
    assert outcome == [None]
    assert old_id not in low._used_channel_ids


@pytest.mark.parametrize("error", [TimeoutError("CloseOk timed out"), AMQPError("close rejected")])
def test__force_close_all__first_close_fails_on_live_transport__propagates_error_keeps_number_and_closes_rest(
    events, monkeypatch, error
):
    """An unconfirmed close keeps its channel id on the live connection; the rest still close."""
    low = _protocol_connection(events)
    connection = KombuConnection("amqp://")
    connection._connection = low
    calls = 0

    def open_channel():
        nonlocal calls
        calls += 1
        if calls == 1:
            return _protocol_channel(low, None, on_wait=Mock(side_effect=error))
        return _protocol_channel(low, None)

    monkeypatch.setattr(connection, "channel", open_channel)
    pool = _register_pool(connection, ThreadSafeChannelPool(connection, limit=2))
    failing = pool.acquire(block=False)
    following = pool.acquire(block=False)
    failing_id = failing.channel_id

    with pytest.raises(type(error), match=str(error)):
        pool.force_close_all()

    assert pool.closed
    assert failing.sent == [CLOSE_FRAME]
    assert failing_id in low._used_channel_ids
    assert low.channels[failing_id] is failing
    assert following.sent == [CLOSE_FRAME]
    assert following.channel_id not in low._used_channel_ids
    assert low._transport.connected

    reopened = connection.channel()
    assert reopened.channel_id != failing_id


def test__force_close_all__transport_dies_during_close__stops_writing_and_collects_rest_locally(
    events, monkeypatch
):
    """A socket break during the first close stops further writes; remaining channels are collected."""
    transport = FakeTransport(events, connected=True)
    low = _protocol_connection(events)
    low._transport = transport
    connection = KombuConnection("amqp://")
    connection._connection = low
    calls = 0

    def break_socket(channel):
        transport.connected = False
        raise BrokenPipeError("socket closed")

    def open_channel():
        nonlocal calls
        calls += 1
        if calls == 1:
            return _protocol_channel(low, None, on_wait=break_socket)
        return _protocol_channel(low, None)

    monkeypatch.setattr(connection, "channel", open_channel)
    pool = _register_pool(connection, ThreadSafeChannelPool(connection, limit=2))
    broken_channel = pool.acquire(block=False)
    healthy = pool.acquire(block=False)
    # _dirty is snapshotted before the free queue: the break happens on the first close.
    healthy.release()

    with pytest.raises(BrokenPipeError, match="socket closed"):
        pool.force_close_all()

    assert broken_channel.sent == [CLOSE_FRAME]
    assert healthy.sent == []
    assert healthy.connection is None
    assert healthy.channel_id is None


def test__force_close_all__closing_or_unopened_channel__does_not_collect_early_or_duplicate_frame(
    events, monkeypatch
):
    """is_open=False or is_closing=True on a live transport does not prove the broker freed the id."""
    low = _protocol_connection(events)
    connection = KombuConnection("amqp://")
    connection._connection = low
    pool = _register_pool(connection, ThreadSafeChannelPool(connection, limit=2))

    mid_close = _protocol_channel(low, None)
    mid_close.is_closing = True
    mid_open = _protocol_channel(low, None)
    mid_open.is_open = False
    pool._dirty.update({mid_close, mid_open})

    assert pool.force_close_all() is None

    assert mid_close.sent == []
    assert mid_open.sent == []
    assert mid_close.channel_id in low._used_channel_ids
    assert mid_open.channel_id in low._used_channel_ids


def test__connection_close__retires_pool_locally_without_waiting_for_channel_close_ok(
    events, monkeypatch
):
    """KombuConnection._do_close_self() collects pool channels locally before closing the socket."""
    low = _protocol_connection(events)
    connection = _outer_connection(low)
    monkeypatch.setattr(
        connection,
        "channel",
        lambda: _protocol_channel(low, None),
    )
    pool = _register_pool(connection, ThreadSafeChannelPool(connection, limit=2))
    first = pool.acquire(block=False)
    second = pool.acquire(block=False)
    first_id, second_id = first.channel_id, second.channel_id
    low.close = Mock(side_effect=lambda *args, **kwargs: low.collect())

    connection.close()

    assert pool.closed
    assert connection._default_channel_pool is None
    assert low.close.call_count == 1
    assert first.sent == []
    assert second.sent == []
    assert first.channel_id is None
    assert second.channel_id is None
    assert first_id not in low._used_channel_ids
    assert second_id not in low._used_channel_ids


@pytest.mark.parametrize("replace", [True, False])
def test_pool_close_deadline_survives_unrelated_activity(events, monkeypatch, replace):
    """Активность других каналов не продлевает ожидание подтверждения."""
    low = _real_connection(events)
    low.read_timeout = 1
    low._drainer = Mock(should_own_reads=True, generation=0)
    connection = KombuConnection("amqp://")
    connection._connection = low
    monkeypatch.setattr(connection, "channel", lambda: _protocol_channel(low, None))
    monkeypatch.setattr(low, "_closing", [], raising=False)
    pool = _register_pool(connection, ThreadSafeChannelPool(connection, limit=1))
    channel = pool.acquire()
    number = channel.channel_id
    elapsed = 0.0
    waits = []
    expected = [1, 0.75, 0.5, 0.25]

    def activity(timeout, since_generation):
        nonlocal elapsed
        waits.append(timeout)
        elapsed += 0.25
        if len(waits) > len(expected):
            pytest.fail("Ожидание не ограничено единым сроком")

    monkeypatch.setattr("kombu_pyamqp_threadsafe.time.monotonic", lambda: elapsed)
    low._drainer.wait_activity.side_effect = activity
    close = (lambda: pool.replace(channel)) if replace else pool.force_close_all
    with pytest.raises(TimeoutError):
        close()
    assert waits == expected
    assert number in low._used_channel_ids
    assert not channel.is_usable()
    assert _slots(pool) == int(replace)
    assert pool._in_flight == 0
    with pytest.raises(RecoverableChannelError):
        low.channel(channel_id=number)
    low.on_inbound_method(number, spec.Channel.CloseOk, b"", None)
    if replace:
        monkeypatch.setattr(ThreadSafeChannel, "open", lambda self: None)
        fresh = low.channel(number)
    else:
        fresh = connection.channel()
    assert fresh.channel_id == number
    assert low.channels[number] is fresh
    assert not low.channel_frame_buff.get(number)
    assert _slots(pool) == int(replace)


def test_pool_close_buffered_confirmation_needs_no_more_activity(events, monkeypatch):
    """Если CloseOk уже в буфере, новое событие для завершения не нужно."""
    low = _protocol_connection(events)
    low.read_timeout = 1
    low._drainer = Mock(should_own_reads=True, generation=0)
    low._drainer.wait_activity.side_effect = TimeoutError
    connection = KombuConnection("amqp://")
    connection._connection = low
    monkeypatch.setattr(connection, "channel", lambda: _protocol_channel(low, None))
    pool = _register_pool(connection, ThreadSafeChannelPool(connection, limit=1))
    channel = pool.acquire()
    low.on_inbound_method(channel.channel_id, spec.Channel.CloseOk, b"", None)
    pool.force_close_all(close_pool=False)
    low._drainer.wait_activity.assert_not_called()
    assert not low._used_channel_ids
    assert _slots(pool) == 1


def test_pool_close_local_collection_is_not_close_ok(events, monkeypatch):
    """Локальная очистка во время ожидания не подтверждает закрытие на брокере."""
    low = _real_connection(events)
    low.read_timeout = 1
    low._drainer = Mock(should_own_reads=True, generation=0)
    monkeypatch.setattr(low, "_closing", [], raising=False)
    connection = KombuConnection("amqp://")
    connection._connection = low
    monkeypatch.setattr(connection, "channel", lambda: _protocol_channel(low, None))
    pool = _register_pool(connection, ThreadSafeChannelPool(connection, limit=1))
    channel = pool.acquire()
    low._drainer.wait_activity.side_effect = lambda *a, **kw: channel.collect()
    with pytest.raises(RecoverableConnectionError):
        pool.replace(channel)


def test_pool_close_timeout_does_not_send_second_close_on_teardown(events, monkeypatch):
    """При сносе соединения повторно закрывать неподтверждённый канал нельзя."""
    low = _real_connection(events)
    low.read_timeout = 1
    low._drainer = Mock(should_own_reads=True, generation=0)
    low._drainer.wait_activity.side_effect = TimeoutError
    monkeypatch.setattr(low, "_closing", [], raising=False)
    connection = KombuConnection("amqp://")
    connection._connection = low
    monkeypatch.setattr(connection, "channel", lambda: _protocol_channel(low, None))
    pool = _register_pool(connection, ThreadSafeChannelPool(connection, limit=1))
    channel = pool.acquire()
    number = channel.channel_id
    with pytest.raises(TimeoutError):
        pool.replace(channel)
    low._close_pool_channels()
    assert channel.sent == [CLOSE_FRAME]
    low.collect()
    assert number not in low._used_channel_ids
    assert number not in low.channel_frame_buff


@pytest.mark.parametrize("timeout", [None, 0])
def test_pool_close_without_positive_timeout_keeps_waiting(events, monkeypatch, timeout):
    """Без положительного read_timeout действует обычное ожидание py-amqp."""
    low = _protocol_connection(events)
    low.read_timeout = timeout
    low._drainer = Mock(should_own_reads=True)
    connection = KombuConnection("amqp://")
    connection._connection = low
    monkeypatch.setattr(connection, "channel", lambda: _protocol_channel(low, None))
    pool = _register_pool(connection, ThreadSafeChannelPool(connection, limit=1))
    pool.replace(pool.acquire())
    low.drain_events.assert_called_once_with(timeout=None)
    assert not low._used_channel_ids


def test__force_close_all__lost_close_ok_with_real_amqp_handler__keeps_number_on_live_connection(
    events, monkeypatch
):
    """Real py-amqp CloseOk handler frees the id only after dispatch_method delivers CloseOk."""
    low = _protocol_connection(events)
    reads = []

    def drain(timeout=None):
        reads.append(timeout)
        if len(reads) == 1:
            raise TimeoutError("CloseOk lost")
        _answer_close_ok(channel)

    monkeypatch.setattr(low, "drain_events", drain)
    connection = KombuConnection("amqp://")
    connection._connection = low
    monkeypatch.setattr(
        connection, "channel", lambda: _protocol_channel(low, None, on_wait=None)
    )
    pool = _register_pool(connection, ThreadSafeChannelPool(connection, limit=1))
    channel = pool.acquire(block=False)
    claimed_id = channel.channel_id

    with pytest.raises(TimeoutError, match="CloseOk lost"):
        pool.force_close_all()

    assert channel.sent == [CLOSE_FRAME]
    assert claimed_id in low._used_channel_ids
    assert low.channels[claimed_id] is channel
    assert low._transport.connected

    reopened = connection.channel()
    assert reopened.channel_id != claimed_id


def test__force_close_all__paused_open_completes_late__closes_channel_without_restoring_slot(
    events, monkeypatch
):
    """An open paused across force_close_all() is discarded via Close/CloseOk on resume."""
    low = _protocol_connection(events)
    connection = KombuConnection("amqp://")
    connection._connection = low
    source = ChannelSource(connection)
    monkeypatch.setattr(
        connection,
        "channel",
        lambda: source() if source.opened or source.before_open else _protocol_channel(low, None),
    )
    pool = _register_pool(connection, ThreadSafeChannelPool(connection, limit=1))
    real_channel = _protocol_channel(low, None)
    source.outcomes = [real_channel]
    thread, outcome, resume_open = _start_paused_acquire(pool, source)
    try:
        pool.force_close_all()
        assert pool.closed
        assert len(pool._resource.queue) == 0
    finally:
        resume_open.set()
        thread.join(timeout=2)

    assert not thread.is_alive()
    assert len(outcome) == 1
    assert real_channel.sent == [CLOSE_FRAME]
    assert real_channel.channel_id is None
    assert len(pool._resource.queue) == 0
    assert pool._in_flight == 0


def test__force_close_all_without_closing_pool__paused_close_wakes_waiter_with_full_capacity(
    events, monkeypatch
):
    """close_pool=False resets the generation up front; a waiter takes a fresh slot mid-close."""
    low = _protocol_connection(events)
    entered_close = threading.Event()
    resume_close = threading.Event()

    def hold_close_ok(channel):
        entered_close.set()
        if not resume_close.wait(timeout=2):
            pytest.fail("timed out waiting to resume the reusable pool close")
        _answer_close_ok(channel)

    connection = KombuConnection("amqp://")
    connection._connection = low
    channels = iter(
        [
            lambda: _protocol_channel(low, None, on_wait=hold_close_ok),
            lambda: _protocol_channel(low, None),
        ]
    )
    monkeypatch.setattr(connection, "channel", next(channels))
    pool = _register_pool(connection, ThreadSafeChannelPool(connection, limit=1))
    old_channel = pool.acquire(block=False)
    old_id = old_channel.channel_id
    outcome = []

    thread = threading.Thread(
        target=lambda: outcome.append(pool.force_close_all(close_pool=False))
    )
    thread.start()
    try:
        assert entered_close.wait(timeout=1)
        assert not pool.closed
        assert _capacity_with_reservations(pool) == 1
        fresh = pool.acquire(block=False)
        try:
            assert fresh.channel_id != old_id
        finally:
            fresh.release()
    finally:
        resume_close.set()
        thread.join(timeout=2)

    assert not thread.is_alive()
    assert outcome == [None]
    assert _capacity_with_reservations(pool) == 1
    _assert_full_usable_capacity(pool, low, 1)
