"""Integration tests for channel pool capacity after reconnecting to RabbitMQ.

Each scenario runs in a child process: killing the child on a timeout also closes
its sockets and releases its locks. Set PYTEST_RABBITMQ_REQUIRE_MANAGEMENT=1 to
require every broker-side observation, or configure
PYTEST_RABBITMQ_MANAGEMENT_PORT/SCHEME to select a required Management endpoint.
"""

import json
import os
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from contextlib import ExitStack, contextmanager
from functools import partial
from http import HTTPStatus
from pathlib import Path
from unittest.mock import patch

import pytest
from amqp import RecoverableConnectionError, spec
from amqp.exceptions import ConnectionForced, ResourceError
from amqp.serialization import unpack_from
from kombu import Producer
from kombu.exceptions import ChannelLimitExceeded

from kombu_pyamqp_threadsafe import (
    KombuConnection,
    SharedPyamqpTransport,
    ThreadSafeChannel,
    ThreadSafeChannelPool,
    ThreadSafeConnection,
)
from tests.test_rabbitmq_management import management as _management
from toxiproxy_client import (
    ToxiproxyAPIError,
    ToxiproxyClient,
    toxic_reset_peer,
    toxic_timeout,
)

POOL_LIMIT = 3
ACQUIRE_TIMEOUT = 1.5
FIRST_PUBLISH_LIMIT = 1.0
BROKER_STATE_TIMEOUT = 6
SCENARIO_TIMEOUT = 45
SKIP_EXIT_CODE = 77
MODES = pytest.mark.parametrize("dedicated", [False, True], ids=["legacy", "dedicated_drainer"])

# Pool compositions at a low-level teardown: slots leased at that moment, and slots
# opened and returned to the queue before it.
POOL_COMPOSITIONS = {
    "leased_only": (POOL_LIMIT, 0),
    "leased_and_free_opened": (2, 1),
    "one_leased": (1, 0),
    "never_opened": (0, 0),
}

# The fault of the unreachable-broker scenario, by the name toxic_timeout() gives it.
UNREACHABLE_BROKER_TOXIC = "timeout"


def _run_scenario(scenario, *args):
    # The child owns all broker resources. Killing it also closes its sockets even
    # if opening, using or closing a connection gets stuck holding a lock.
    try:
        result = subprocess.run(
            [sys.executable, "-m", "tests.test_pool_refill", scenario.__name__],
            cwd=Path(__file__).resolve().parents[1],
            input=json.dumps(args),
            capture_output=True,
            text=True,
            timeout=SCENARIO_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        pytest.fail(f"{scenario.__name__} exceeded {exc.timeout}s (including cleanup)")
    if result.returncode == SKIP_EXIT_CODE:
        pytest.skip(result.stdout.strip())
    if result.returncode:
        pytest.fail(
            result.stderr.strip() or f"Scenario exited with {result.returncode}", pytrace=False
        )


@contextmanager
def _pooled_connection(dsn, dedicated=False, *, socket_timeout=2, pool_size=POOL_LIMIT, extra_opts=None):
    tag = f"pool-refill-{uuid.uuid4().hex}"
    with KombuConnection(
        dsn,
        connect_timeout=socket_timeout,
        default_channel_pool_size=pool_size,
        transport_options={
            "dedicated_drainer": dedicated,
            "client_properties": {"connection_name": tag},
            "confirm_publish": True,
            "read_timeout": socket_timeout,
            "write_timeout": socket_timeout,
            **(extra_opts or {}),
        },
    ) as connection:
        yield connection, tag


@pytest.fixture
def management_credentials(rabbitmq_hostname, rabbitmq_username, rabbitmq_password):
    """Pass broker configuration to the child without putting credentials on its command line."""
    return rabbitmq_hostname, rabbitmq_username, rabbitmq_password


def _drop_unreachable_broker_toxic(proxy):
    try:
        proxy.remove_toxic(UNREACHABLE_BROKER_TOXIC)
    except ToxiproxyAPIError as exc:
        if exc.status_code != HTTPStatus.NOT_FOUND:
            raise


def _drop_bench_toxics(proxy):
    def drop(name):
        try:
            proxy.remove_toxic(name)
        except ToxiproxyAPIError as exc:
            if exc.status_code != HTTPStatus.NOT_FOUND:
                raise

    for name in ("timeout", "reset_peer", "hb_up", "hb_down"):
        drop(name)


@pytest.fixture
def no_toxic_on_bench_proxy(rabbitmq_proxy):
    """Drops the faults of the child-process scenarios, before and after the test.

    The scenarios run in child processes, out of reach of pytest fixtures, and add
    their toxics themselves. A child killed on a timeout leaves its toxic behind,
    and every later connection through the proxy would hang or reset.
    """
    _drop_bench_toxics(rabbitmq_proxy)
    yield rabbitmq_proxy
    _drop_bench_toxics(rabbitmq_proxy)


def _poll_broker_state(snapshot, ready):
    """Last snapshot once the broker reports the ready state, or once the deadline passes."""
    deadline = time.monotonic() + BROKER_STATE_TIMEOUT
    while True:
        state = snapshot()
        if ready(state) or time.monotonic() >= deadline:
            return state
        time.sleep(0.05)


def _wait_for_broker_state(snapshot, ready):
    state = _poll_broker_state(snapshot, ready)
    if not ready(state):
        pytest.fail(f"RabbitMQ did not report the expected state: {state}")
    return state


def _broker_connection_names(management, tag):
    return {
        row["name"]
        for row in management("GET", "/connections")
        if row["client_properties"].get("connection_name") == tag
    }


def _channel_connection_name(details):
    if isinstance(details, list):
        details = details[0] if details else {}
    return details.get("name")


def _broker_channel_ids(management, names):
    # A channel whose connection is closing is listed for a moment without that
    # connection's name: it is on its way out, not a leak to report.
    return {
        (_channel_connection_name(row["connection_details"]), row["number"])
        for row in management("GET", "/channels")
        if _channel_connection_name(row["connection_details"]) in names
    }


def _publish_on(channel: ThreadSafeChannel) -> None:
    # Confirms prevent a write to the dying socket from counting as a successful publish.
    Producer(channel).publish("ping", timeout=2, confirm_timeout=2)


def _publish_from_pool(pool: ThreadSafeChannelPool) -> None:
    with pool.acquire(block=True, timeout=ACQUIRE_TIMEOUT) as channel:
        _publish_on(channel)


def _slot_count(pool):
    return len(pool._resource.queue) + len(pool._dirty)


def _describe_pool(pool):
    """Pool state as counts: an item must not be compared by value, a placeholder would open."""
    queue = pool._resource.queue
    return (
        f"{_slot_count(pool)}/{POOL_LIMIT} slots "
        f"(queued {len(queue)}, of them unopened {sum(callable(item) for item in queue)}; "
        f"leased {len(pool._dirty)})"
    )


def _require_full_pool(pool, moment):
    """Fails unless the pool holds one slot per limit unit, leased or queued, opened or not."""
    if _slot_count(pool) != POOL_LIMIT:
        pytest.fail(f"{moment}: {_describe_pool(pool)}")


def _require_all_slots_unopened(pool, moment):
    """Fails unless every slot is an unopened placeholder waiting for a live connection."""
    unopened = sum(callable(item) for item in pool._resource.queue)
    if unopened != POOL_LIMIT:
        pytest.fail(
            f"{moment}: only {unopened}/{POOL_LIMIT} slots are unopened; {_describe_pool(pool)}"
        )


@contextmanager
def _whole_pool_handed_out(pool):
    """Acquires one channel per slot and keeps them leased until the block ends.

    Fails when an acquire raises or hands out a channel that cannot carry work.
    """
    with ExitStack() as leases:
        errors = [
            f"{type(error).__name__}: {error}"
            for error in (_lease_or_error(pool, leases) for _ in range(POOL_LIMIT))
            if error is not None
        ]
        if errors:
            pytest.fail(
                f"Acquire raised instead of handing out a channel: {errors}; {_describe_pool(pool)}"
            )
        dead = [channel.channel_id for channel in pool._dirty if not channel.is_usable()]
        if dead:
            pytest.fail(f"Unusable channels were handed out: {dead}")
        yield list(pool._dirty)


def _lease_or_error(pool, leases):
    """The error the acquire raised, or None: then the channel stays leased until the stack ends."""
    try:
        leases.enter_context(pool.acquire(block=True, timeout=ACQUIRE_TIMEOUT))
        return None
    except Exception as exc:
        return exc


def _failed_acquire(pool):
    """The error the acquire raised, or None when it handed out a channel."""
    try:
        with pool.acquire(block=True, timeout=ACQUIRE_TIMEOUT):
            return None
    except Exception as exc:
        return exc


def _reconnect(connection, pool):
    """Replaces a torn-down connection and fails unless the pool survives the replacement."""
    old = connection._connection
    connection.ensure_connection(max_retries=0)
    if connection._connection is old or not connection.connected:
        pytest.fail("Reconnect did not establish a replacement connection")
    if connection._default_channel_pool is not pool:
        pytest.fail("Reconnect replaced the pool")


def _require_whole_pool_on_new_connection(connection, pool):
    """Reconnects, then hands out one channel per slot on the replacement connection."""
    _reconnect(connection, pool)
    _require_full_pool(pool, "pool after reconnect")
    with _whole_pool_handed_out(pool):
        pass


def _lease_every_slot(pool, leases):
    """Acquires one channel per slot and keeps all of them leased until the stack unwinds."""
    for _ in range(POOL_LIMIT):
        leases.enter_context(pool.acquire(block=True, timeout=ACQUIRE_TIMEOUT))
    return sorted(channel.channel_id for channel in pool._dirty)


@contextmanager
def _close_frame_spy(old, fail_at=None):
    """Puts a spy in front of the connection's frame writer and yields what it notes.

    The spy notes the channel id of every Channel.Close frame and hands each frame on
    to the real writer, the one that serializes socket access. With ``fail_at`` the
    n-th close frame is noted and then rejected with a write error instead.
    """
    close_frames = []
    writer = old._frame_writer

    def spy(frame_type, channel_id, method_sig, args, content):
        if method_sig == spec.Channel.Close:
            close_frames.append(channel_id)
            if len(close_frames) == fail_at:
                raise BrokenPipeError("Broken pipe")
        return writer(frame_type, channel_id, method_sig, args, content)

    old._frame_writer = spy
    try:
        yield close_frames
    finally:
        old._frame_writer = writer


def _hold_socket_open_until_channels_close(old, broker_channel_count):
    """Delays the socket close until the broker reports no channel left on the connection.

    Management statistics trail the AMQP traffic by seconds, so the count is polled
    while the socket is still open. Returns what was seen at the moment of the close.
    """
    transport = old._transport
    original_close = transport.close
    observed = {}

    def close():
        # Polls until zero or until the deadline: a count above zero is the finding to report.
        observed["broker_channels"] = _poll_broker_state(
            broker_channel_count, lambda count: count == 0
        )
        sock = transport.sock
        observed["socket_open"] = sock is not None and sock.fileno() >= 0
        original_close()

    transport.close = close
    return observed


class _UnconfirmedBrokerCloseError(Exception):
    """The fault attempt ended without observing the broker's reply code 320."""


def _publish_after_broker_close(connection, tag, management):
    """The issue scenario: the broker closes the connection under a publisher.

    Returns the time the first publish on the replacement connection took, and the
    Channel.Close frames the connection's writer was asked for along the way.
    """
    pool = connection.default_channel_pool
    old = connection._connection
    _publish_from_pool(pool)
    (broker_connection,) = _wait_for_broker_state(
        lambda: _broker_connection_names(management, tag), bool
    )
    management("DELETE", f"/connections/{urllib.parse.quote(broker_connection, safe='')}")

    observed_320 = False

    def publish():
        nonlocal observed_320
        started = None
        if observed_320:
            if connection._connection is old or not connection.connected:
                pytest.fail("Publishing resumed without a live replacement connection")
            started = time.monotonic()
        try:
            _publish_from_pool(pool)
        except connection.recoverable_connection_errors as exc:
            if isinstance(exc, ConnectionForced) and exc.reply_code == ConnectionForced.code:
                observed_320 = True
            elif not observed_320:
                # A failed CloseOk write can surface before py-amqp raises ConnectionForced.
                raise _UnconfirmedBrokerCloseError(f"{type(exc).__name__}: {exc}") from exc
            raise
        return None if started is None else time.monotonic() - started

    with (
        patch.object(connection, "collect", wraps=connection.collect) as collect,
        _close_frame_spy(old) as close_frames,
    ):
        ensured_publish = connection.ensure(connection, publish, max_retries=1, interval_start=0)
        for _ in range(3):
            first_publish = ensured_publish()
            if first_publish is not None:
                break
        else:
            raise _UnconfirmedBrokerCloseError("no publish observed the broker's Connection.Close")
        collect.assert_called_once()
    return first_publish, close_frames


def _require_pool_refilled(connection, outcome):
    """Capacity contract of the issue scenario: the pool is whole again and did not stall."""
    first_publish, _ = outcome
    pool = connection.default_channel_pool
    slots = _slot_count(pool)
    # Both facts go into one message: an empty pool is what makes the publish wait.
    if first_publish >= FIRST_PUBLISH_LIMIT or slots != POOL_LIMIT:
        pytest.fail(
            f"First publish on the replacement connection took {first_publish:.3f}s "
            f"(expected < {FIRST_PUBLISH_LIMIT}s; acquire timeout {ACQUIRE_TIMEOUT}s); "
            f"pool after it: {_describe_pool(pool)}"
        )
    _publish_from_pool(pool)


def _require_no_close_frame_on_dead_transport(connection, outcome):
    """Frame contract of the issue scenario: collect() runs when the transport is already dead."""
    _, close_frames = outcome
    if close_frames:
        pytest.fail(f"Channel.Close frames asked of a dead transport's writer: {close_frames}")


def _check_issue_scenario(dsn, dedicated, credentials, check):
    """Runs the issue scenario until the broker's Connection.Close is seen, then checks it.

    The broker's close has to win against the publisher's next attempt; three fresh
    connections get the chance before the scenario counts as unconfirmed.
    """
    management = _management(*credentials)
    assert management is not None
    unconfirmed = []
    for _ in range(3):
        with _pooled_connection(dsn, dedicated) as (connection, tag):
            try:
                outcome = _publish_after_broker_close(connection, tag, management)
            except _UnconfirmedBrokerCloseError as exc:
                unconfirmed.append(str(exc))
            else:
                check(connection, outcome)
                return
    pytest.fail(
        f"Could not establish broker reply code 320 on three fresh connections: {unconfirmed}"
    )


def _broker_close_scenario(dsn, dedicated, credentials):
    """The pool is full again right after the broker closed the connection."""
    _check_issue_scenario(dsn, dedicated, credentials, _require_pool_refilled)


def _dead_transport_scenario(dsn, dedicated, credentials):
    """Nothing asks the dead transport of the issue scenario for a Channel.Close frame."""
    _check_issue_scenario(dsn, dedicated, credentials, _require_no_close_frame_on_dead_transport)


RESIZED_LIMIT = 2


@contextmanager
def _paused_first_open(pool, *, fail_with=None):
    """Reserves the only slot in a worker thread and pauses its open until the block exits."""
    original_prepare = pool.prepare
    entered_open = threading.Event()
    resume_open = threading.Event()
    outcome = []

    def paused_prepare(item):
        entered_open.set()
        if not resume_open.wait(timeout=ACQUIRE_TIMEOUT):
            pytest.fail("timed out waiting to resume the paused channel open")
        if fail_with is not None:
            raise fail_with
        return original_prepare(item)

    def acquire():
        try:
            outcome.append(pool.acquire(block=True, timeout=ACQUIRE_TIMEOUT))
        except Exception as exc:
            outcome.append(exc)

    with patch.object(pool, "prepare", side_effect=paused_prepare):
        thread = threading.Thread(target=acquire)
        thread.start()
        try:
            if not entered_open.wait(timeout=ACQUIRE_TIMEOUT):
                pytest.fail("first acquire did not reach the paused channel open")
            yield outcome
        finally:
            resume_open.set()
            thread.join(timeout=ACQUIRE_TIMEOUT)
            if thread.is_alive():
                pytest.fail("first acquire did not finish after the channel open was resumed")


def _require_strict_limit_on_broker(pool, opened, *, already_held):
    """Leases the remaining slots, sees RESIZED_LIMIT on the broker, and refuses one more."""
    with ExitStack() as leases:
        new_channels = [
            leases.enter_context(pool.acquire(block=True, timeout=ACQUIRE_TIMEOUT))
            for _ in range(RESIZED_LIMIT - already_held)
        ]
        if len({id(channel) for channel in new_channels}) != len(new_channels):
            pytest.fail("Two acquires handed out the same channel")
        _wait_for_broker_state(opened, lambda ids: len(ids) == RESIZED_LIMIT)
        try:
            extra = pool.acquire(block=False)
        except ChannelLimitExceeded:
            pass
        else:
            extra.release()
            pytest.fail(f"Non-blocking acquire beyond limit {RESIZED_LIMIT} succeeded")


def _resize_during_open_scenario(dsn, dedicated, credentials, fail_open):
    """Growing the pool 1 -> 2 while the first channel opens keeps exactly two slots."""
    management = _management(*credentials)
    assert management is not None
    with _pooled_connection(dsn, dedicated, pool_size=1) as (connection, tag):
        pool = connection.default_channel_pool
        if pool is None or pool.limit != 1:
            pytest.fail(f"Expected a pool of limit 1, got {pool!r}")
        (name,) = _wait_for_broker_state(lambda: _broker_connection_names(management, tag), bool)
        opened = partial(_broker_channel_ids, management, {name})
        _wait_for_broker_state(opened, lambda ids: len(ids) == 0)

        open_error = RecoverableConnectionError("simulated channel open failure")
        with _paused_first_open(pool, fail_with=open_error if fail_open else None) as outcome:
            pool.resize(RESIZED_LIMIT)

        if fail_open:
            if outcome != [open_error]:
                pytest.fail(f"Expected the simulated open error, got {outcome}")
            if connection._connection is None or not connection.connected:
                pytest.fail("The live connection was lost after the simulated open failure")
            _require_strict_limit_on_broker(pool, opened, already_held=0)
        else:
            if len(outcome) != 1 or isinstance(outcome[0], BaseException):
                pytest.fail(f"First acquire failed: {outcome}")
            first = outcome[0]
            try:
                _require_strict_limit_on_broker(pool, opened, already_held=1)
            finally:
                first.release()

        if _slot_count(pool) != RESIZED_LIMIT or pool._dirty:
            pytest.fail(f"Capacity drifted after leasing {RESIZED_LIMIT}: {_describe_pool(pool)}")


@MODES
@pytest.mark.parametrize("fail_open", [False, True], ids=["success", "open_error"])
def test_pool_resize_during_first_open_holds_strict_limit(
    rabbitmq_dsn, dedicated, management_credentials, fail_open
):
    """With RabbitMQ and Management, growing 1 -> 2 mid-open yields two channels and no third."""
    _run_scenario(
        _resize_during_open_scenario, rabbitmq_dsn, dedicated, management_credentials, fail_open
    )


@MODES
def test_pool_refills_after_broker_close(rabbitmq_dsn, dedicated, management_credentials):
    """A broker-forced reconnect restores capacity and does not delay the first publish."""
    _run_scenario(_broker_close_scenario, rabbitmq_dsn, dedicated, management_credentials)


@MODES
def test_no_close_frame_reaches_a_dead_transport(rabbitmq_dsn, dedicated, management_credentials):
    """The broker's close leaves the transport dead before collect() could write to it."""
    _run_scenario(_dead_transport_scenario, rabbitmq_dsn, dedicated, management_credentials)


def _low_level_teardown_scenario(dsn, dedicated, composition):
    """The AMQP connection is torn down behind the outer connection's back."""
    leased, returned = POOL_COMPOSITIONS[composition]
    with _pooled_connection(dsn, dedicated) as (connection, _):
        pool = connection.default_channel_pool
        old = connection._connection
        assert old is not None
        with patch.object(connection, "collect", wraps=connection.collect) as collect:
            with ExitStack() as leases:
                for _ in range(leased):
                    leases.enter_context(pool.acquire(block=True, timeout=ACQUIRE_TIMEOUT))
                for _ in range(returned):
                    with pool.acquire(block=True, timeout=ACQUIRE_TIMEOUT):
                        pass
                with _close_frame_spy(old) as close_frames:
                    # No request to close pool channels was made: the teardown stays frameless.
                    old.collect()
            if close_frames:
                pytest.fail(
                    f"Channel.Close frames written by an unrequested teardown: {close_frames}"
                )
            _require_full_pool(pool, f"pool right after the low-level teardown ({composition})")
            _require_whole_pool_on_new_connection(connection, pool)
            collect.assert_not_called()


@MODES
@pytest.mark.parametrize(
    "composition", ["leased_only", "leased_and_free_opened", "one_leased", "never_opened"]
)
def test_pool_refills_after_teardown_bypassing_collect(rabbitmq_dsn, dedicated, composition):
    """A low-level teardown that skips the outer collect() keeps every slot of the pool."""
    _run_scenario(_low_level_teardown_scenario, rabbitmq_dsn, dedicated, composition)


def _live_transport_scenario(dsn, dedicated, credentials):
    """collect() on a live transport closes the pooled channels on the broker's side too."""
    management = _management(*credentials, optional=True)
    with _pooled_connection(dsn, dedicated) as (connection, tag):
        pool = connection.default_channel_pool
        old = connection._connection
        with ExitStack() as leases:
            opened_ids = _lease_every_slot(pool, leases)
            observed = None
            if management is not None:
                (name,) = _wait_for_broker_state(
                    lambda: _broker_connection_names(management, tag), bool
                )
                opened = partial(_broker_channel_ids, management, {name})
                _wait_for_broker_state(opened, lambda ids: len(ids) == POOL_LIMIT)
                observed = _hold_socket_open_until_channels_close(old, lambda: len(opened()))
            with _close_frame_spy(old) as close_frames:
                connection.collect()
        if sorted(close_frames) != opened_ids:
            pytest.fail(
                f"Channel.Close frames written for pool channels {opened_ids}: "
                f"{sorted(close_frames)}"
            )
        if observed is not None and (observed["broker_channels"] or not observed["socket_open"]):
            pytest.fail(
                "Broker still had "
                f"{observed['broker_channels']}/{POOL_LIMIT} channels of the connection "
                f"when the socket closed (socket open: {observed['socket_open']})"
            )
        _require_whole_pool_on_new_connection(connection, pool)


@MODES
def test_collect_closes_pool_channels_while_transport_is_alive(
    rabbitmq_dsn, dedicated, management_credentials
):
    """Every leased pool channel gets one close frame before the socket closes."""
    _run_scenario(_live_transport_scenario, rabbitmq_dsn, dedicated, management_credentials)


def _failing_close_frame_scenario(dsn, dedicated):
    """A close frame cannot be written in the middle of the teardown."""
    with _pooled_connection(dsn, dedicated) as (connection, _):
        pool = connection.default_channel_pool
        old = connection._connection
        with ExitStack() as leases:
            opened_ids = _lease_every_slot(pool, leases)
            try:
                with _close_frame_spy(old, fail_at=2) as close_frames:
                    connection.collect()
            except Exception as exc:
                pytest.fail(
                    f"collect() raised instead of finishing the teardown: "
                    f"{type(exc).__name__}: {exc}"
                )
        if sorted(close_frames) != opened_ids:
            pytest.fail(
                f"Channel.Close frames attempted for pool channels {opened_ids}: "
                f"{sorted(close_frames)}; the second one was rejected with a write error"
            )
        _require_whole_pool_on_new_connection(connection, pool)


@MODES
def test_collect_survives_a_failed_close_frame_write(rabbitmq_dsn, dedicated):
    """A rejected close frame costs one channel its frame, not the rest of the teardown."""
    _run_scenario(_failing_close_frame_scenario, rabbitmq_dsn, dedicated)


class _PlainCollectLowLevelConnection(ThreadSafeConnection):
    """Keeps the upstream ``collect(self)`` signature on top of ThreadSafeConnection."""

    def collect(self):
        return super().collect()


class _PlainCollectTransport(SharedPyamqpTransport):
    Connection = _PlainCollectLowLevelConnection


class _PlainCollectKombuConnection(KombuConnection):
    def get_transport_cls(self):
        return _PlainCollectTransport


def _plain_collect_cleanup_scenario(dsn, dedicated, pool_size):
    """Outer collect() on a collect(self) subclass restores full capacity on the saved pool."""
    with _PlainCollectKombuConnection(
        dsn,
        connect_timeout=2,
        default_channel_pool_size=pool_size,
        transport_options={
            "dedicated_drainer": dedicated,
            "confirm_publish": True,
            "read_timeout": 2,
            "write_timeout": 2,
        },
    ) as connection:
        pool = connection.default_channel_pool
        old = connection._connection
        if not isinstance(old, _PlainCollectLowLevelConnection):
            pytest.fail(f"Expected the collect(self) subclass, got {type(old)}")
        with ExitStack() as leases:
            for _ in range(pool_size):
                leases.enter_context(pool.acquire(block=True, timeout=ACQUIRE_TIMEOUT))
            connection.collect()
            if connection._connection is not None:
                pytest.fail("Outer collect() did not detach the connection")
            connection.collect()
            if connection._connection is not None:
                pytest.fail("Repeated outer collect() created a connection")

        with ExitStack() as leases:
            channels = [
                leases.enter_context(pool.acquire(block=True, timeout=ACQUIRE_TIMEOUT))
                for _ in range(pool_size)
            ]
            if len({id(ch) for ch in channels}) != pool_size:
                pytest.fail(f"Expected {pool_size} distinct channels, got duplicates")
            if any(ch.connection is old or not ch.is_usable() for ch in channels):
                pytest.fail("A channel from the collected connection was handed out")
            try:
                pool.acquire(block=False)
            except ChannelLimitExceeded:
                pass
            else:
                pytest.fail(f"Non-blocking acquire beyond limit {pool_size} succeeded")
        _require_exact_capacity(pool, pool_size, connection._connection)


@MODES
@pytest.mark.parametrize("pool_size", [1, POOL_LIMIT], ids=["N1", "N3"])
def test_saved_pool_restores_full_capacity_after_collect_with_plain_subclass(
    rabbitmq_dsn, dedicated, pool_size
):
    """Unchanged collect(self) subclass detaches cleanly; the saved pool then serves N channels."""
    _run_scenario(_plain_collect_cleanup_scenario, rabbitmq_dsn, dedicated, pool_size)


def _unreachable_broker_scenario(dsn, dedicated, proxy_name):
    """The broker is unreachable while the pool replaces a dead channel at acquire."""
    client = ToxiproxyClient(
        host=os.getenv("TOXIPROXY_HOST", "127.0.0.1"),
        port=int(os.getenv("TOXIPROXY_PORT", "8474")),
    )
    proxy = client.get_proxy(proxy_name)
    with _pooled_connection(dsn, dedicated, socket_timeout=1) as (connection, _):
        pool = connection.default_channel_pool
        _publish_from_pool(pool)
        old = connection._connection
        # The teardown leaves the pool's only opened channel dead in its queue.
        assert old is not None
        old.collect()
        toxic = toxic_timeout(proxy, 0)
        try:
            errors = [_failed_acquire(pool) for _ in range(POOL_LIMIT)]
            if any(error is None for error in errors):
                pytest.fail("Acquire handed out a channel while the broker was unreachable")
            unrecoverable = [
                error
                for error in errors
                if not isinstance(error, connection.recoverable_connection_errors)
            ]
            if unrecoverable:
                pytest.fail(
                    "Acquire failed with an error the publisher could not recover from: "
                    f"{[f'{type(error).__name__}: {error}' for error in unrecoverable]}"
                )
            _require_full_pool(pool, "pool after the failed acquires")
            _require_all_slots_unopened(pool, "after the failed acquires")
        finally:
            toxic.remove()
        with _whole_pool_handed_out(pool) as channels:
            for channel in channels:
                _publish_on(channel)
            assert connection._connection is not None
            assert connection._connection.channels is not None
            open_ids = set(connection._connection.channels) - {0}
            leased_ids = {channel.channel_id for channel in channels}
            if open_ids != leased_ids:
                pytest.fail(
                    f"Acquire-triggered reconnect left stray channels open: "
                    f"open={sorted(open_ids)}, leased={sorted(leased_ids)}"
                )
        _require_full_pool(pool, "pool after the broker is back")


@MODES
def test_failed_replacement_keeps_its_slot_as_placeholder(
    bench_dsn, dedicated, no_toxic_on_bench_proxy
):
    """An acquire that cannot reach the broker leaves its slot as an unopened placeholder."""
    _run_scenario(_unreachable_broker_scenario, bench_dsn, dedicated, no_toxic_on_bench_proxy.name)


def _broker_channel_scenario(dsn, dedicated, credentials):
    """A series of outer collect() calls leaves neither fewer slots nor stray broker channels."""
    management = _management(*credentials)
    assert management is not None
    with _pooled_connection(dsn, dedicated) as (connection, tag):
        pool = connection.default_channel_pool
        retired = set()
        slot_counts = []
        counts = []
        retired_channels = set()
        unexpected_channels = []
        missing_frames = []
        generations = 4
        for generation in range(generations):
            old = connection._connection
            with ExitStack() as leases:
                # Only materialize slots already present; another acquire could hide the regression.
                for _ in range(pool._resource.qsize()):
                    leases.enter_context(pool.acquire(block=False))
                slot_counts.append(_slot_count(pool))
                opened_ids = {channel.channel_id for channel in pool._dirty}
                name, broker_channels = _broker_snapshot(management, tag, retired, opened_ids)
                counts.append(sum(owner == name for owner, _ in broker_channels))
                retired_channels.update(pair for pair in broker_channels if pair[0] in retired)
                assert old is not None
                assert old.channels is not None
                local_ids = set(old.channels) - {0}
                if local_ids != opened_ids:
                    unexpected_channels.append((generation, sorted(local_ids), sorted(opened_ids)))
                if generation == generations - 1:
                    break
                with _close_frame_spy(old) as close_frames:
                    connection.collect()
                missing_frames.append(sorted(opened_ids - set(close_frames)))
                retired.add(name)
            _reconnect(connection, pool)

        capacity = (
            f"Pool slots by connection generation: {slot_counts}; "
            f"broker channel counts by connection generation: {counts}"
        )
        if slot_counts != [POOL_LIMIT] * generations or counts != [POOL_LIMIT] * generations:
            pytest.fail(capacity)
        if retired_channels:
            pytest.fail(
                f"Broker still reports channels from retired connections: {sorted(retired_channels)}"
            )
        if unexpected_channels:
            pytest.fail(
                f"Unexpected AMQP channels (generation, actual IDs, expected IDs): "
                f"{unexpected_channels}; {capacity}"
            )
        if any(missing_frames):
            pytest.fail(
                f"Pool channels that got no Channel.Close frame before the socket closed: "
                f"{missing_frames}; {capacity}"
            )


def _broker_snapshot(management, tag, retired, opened_ids):
    def snapshot():
        names = _broker_connection_names(management, tag)
        channels = _broker_channel_ids(management, names | retired)
        return names, channels

    def ready(state):
        names, channels = state
        return (
            len(names) == 1
            and not names & retired
            and all((name, number) in channels for name in names for number in opened_ids)
        )

    (name,), channels = _wait_for_broker_state(snapshot, ready)
    # Count by generation even after /connections has dropped the retired entries.
    return name, channels


@MODES
def test_pool_reconnects_without_leaking_broker_channels(
    rabbitmq_dsn, dedicated, management_credentials
):
    """Outstanding pool channels get a close frame and capacity is restored each time."""
    _run_scenario(_broker_channel_scenario, rabbitmq_dsn, dedicated, management_credentials)


def _force_closed_channel_scenario(dsn, dedicated):
    """A free pooled channel dies without a connection teardown."""
    with _pooled_connection(dsn, dedicated) as (connection, _):
        pool = connection.default_channel_pool
        with ExitStack() as leases:
            victim = leases.enter_context(pool.acquire(block=True, timeout=ACQUIRE_TIMEOUT))
            other = leases.enter_context(pool.acquire(block=True, timeout=ACQUIRE_TIMEOUT))
        if victim is other:
            pytest.fail("Two acquires handed out the same channel")
        victim.force_close()
        if victim.is_usable():
            pytest.fail("force_close() left the channel usable")
        with _whole_pool_handed_out(pool):
            pass
        _require_full_pool(pool, "pool after the force-closed channel was replaced")


@MODES
def test_force_closed_free_channel_is_not_handed_out(rabbitmq_dsn, dedicated):
    """The slot of a channel that died in the queue is filled before it is handed out."""
    _run_scenario(_force_closed_channel_scenario, rabbitmq_dsn, dedicated)


def _require_exact_capacity(pool, expected_size, expected_connection):
    """expected_size distinct live channels lease at once; one more request is refused."""
    with ExitStack() as leases:
        channels = [
            leases.enter_context(pool.acquire(block=True, timeout=ACQUIRE_TIMEOUT))
            for _ in range(expected_size)
        ]
        if len({id(ch) for ch in channels}) != expected_size:
            pytest.fail("Two acquires handed out the same channel")
        if any(ch.connection is not expected_connection or not ch.is_usable() for ch in channels):
            pytest.fail("A channel from a retired connection was handed out")
        try:
            extra = pool.acquire(block=True, timeout=0.1)
        except ChannelLimitExceeded:
            pass
        else:
            extra.release()
            pytest.fail(f"Acquire beyond limit {expected_size} succeeded")
    if _slot_count(pool) != expected_size or pool._dirty:
        pytest.fail(f"Capacity drifted after leasing {expected_size}: {_describe_pool(pool)}")


def _concurrent_broker_close_scenario(dsn, dedicated, pool_size, credentials):
    """All pool_size publishers hold distinct channels of the new connection and publish together."""
    management = _management(*credentials)
    assert management is not None
    with _pooled_connection(dsn, dedicated, pool_size=pool_size) as (connection, tag):
        pool = connection.default_channel_pool
        old = connection._connection
        _publish_from_pool(pool)
        (broker_connection,) = _wait_for_broker_state(
            lambda: _broker_connection_names(management, tag), bool
        )
        closed_at = time.monotonic()
        management("DELETE", f"/connections/{urllib.parse.quote(broker_connection, safe='')}")

        def publish_once():
            _publish_from_pool(pool)
            return connection._connection

        first_publish_elapsed = None
        for _ in range(3):
            before = time.monotonic()
            try:
                conn_after = connection.ensure(
                    connection, publish_once, max_retries=1, interval_start=0
                )()
            except connection.recoverable_connection_errors:
                continue
            if conn_after is not old:
                first_publish_elapsed = time.monotonic() - before
                break
        else:
            pytest.fail("Broker close 320 did not lead to a publish on a replacement connection")

        reconnect_elapsed = time.monotonic() - closed_at
        if connection._connection is old or not connection.connected:
            pytest.fail("Connection was not replaced after the broker close")
        if first_publish_elapsed >= FIRST_PUBLISH_LIMIT or reconnect_elapsed >= FIRST_PUBLISH_LIMIT:
            pytest.fail(
                f"Reconnect took {reconnect_elapsed:.3f}s, first publish {first_publish_elapsed:.3f}s "
                f"(expected < {FIRST_PUBLISH_LIMIT}s)"
            )

        _require_concurrent_publishers(pool, connection, pool_size)


def _require_concurrent_publishers(pool, connection, pool_size):
    """Every publisher holds a distinct channel and publishes before the first release."""
    all_acquired = threading.Barrier(pool_size)
    all_published = threading.Barrier(pool_size)
    errors = []
    results = []

    def publish_from_new_connection():
        try:
            with pool.acquire(block=True, timeout=ACQUIRE_TIMEOUT) as channel:
                all_acquired.wait(timeout=ACQUIRE_TIMEOUT)
                _publish_on(channel)
                all_published.wait(timeout=ACQUIRE_TIMEOUT)
                results.append((channel, connection._connection))
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=publish_from_new_connection) for _ in range(pool_size)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=SCENARIO_TIMEOUT - 5)
        if thread.is_alive():
            pytest.fail("Publisher thread did not finish after the broker close")

    if errors or len(results) != pool_size:
        pytest.fail(f"Publishers failed after broker close 320: {errors}")
    if len({id(channel) for channel, _ in results}) != pool_size:
        pytest.fail("Publishers shared a channel instead of one channel per thread")
    if any(conn is not connection._connection for _, conn in results):
        pytest.fail("A publisher used a channel of a retired connection")
    _require_exact_capacity(pool, pool_size, connection._connection)


@MODES
@pytest.mark.parametrize("pool_size", [1, POOL_LIMIT], ids=["N1", "N3"])
def test_saved_pool_serves_all_publishers_after_broker_close(
    rabbitmq_dsn, dedicated, pool_size, management_credentials
):
    """Broker close 320 keeps the saved pool reference whole for N concurrent publishers."""
    _run_scenario(
        _concurrent_broker_close_scenario, rabbitmq_dsn, dedicated, pool_size, management_credentials
    )


def _replace_without_collect_scenario(dsn, dedicated, pool_size, held, proxy_name):
    """A TCP reset replaces the connection without any collect() call, old channel free or held."""
    client = ToxiproxyClient(
        host=os.getenv("TOXIPROXY_HOST", "127.0.0.1"),
        port=int(os.getenv("TOXIPROXY_PORT", "8474")),
    )
    proxy = client.get_proxy(proxy_name)
    with _pooled_connection(dsn, dedicated, pool_size=pool_size) as (connection, _):
        pool = connection.default_channel_pool
        retained = []
        if held:
            retained.append(pool.acquire(block=True, timeout=ACQUIRE_TIMEOUT))
        else:
            with pool.acquire(block=True, timeout=ACQUIRE_TIMEOUT):
                pass
        toxic = None
        try:
            toxic = toxic_reset_peer(proxy, 0)
            try:
                if held:
                    retained[0].confirm_select()
                else:
                    _publish_from_pool(pool)
            except connection.recoverable_connection_errors:
                pass
            finally:
                toxic.remove()
                toxic = None
            connection.ensure_connection(max_retries=1)
            connection.ensure(
                connection, lambda: _publish_from_pool(pool), max_retries=2, interval_start=0
            )()
            _require_exact_capacity(pool, pool_size, connection._connection)
            for ch in retained:
                ch.release()
                ch.release()
            _require_exact_capacity(pool, pool_size, connection._connection)
        finally:
            for ch in retained:
                ch.release()
            if toxic is not None:
                toxic.remove()


@MODES
@pytest.mark.parametrize("pool_size", [1, POOL_LIMIT], ids=["N1", "N3"])
@pytest.mark.parametrize("held", [False, True], ids=["free_old", "held_old"])
def test_replacement_without_collect_preserves_full_capacity(
    bench_dsn, dedicated, pool_size, held, no_toxic_on_bench_proxy
):
    """A TCP reset replaces the connection with no prior collect(), free or held old channel."""
    _run_scenario(
        _replace_without_collect_scenario,
        bench_dsn,
        dedicated,
        pool_size,
        held,
        no_toxic_on_bench_proxy.name,
    )


def _heartbeat_loss_scenario(dsn, dedicated, held, proxy_name):
    """A missed heartbeat closes the connection; the saved pool keeps its capacity."""
    client = ToxiproxyClient(
        host=os.getenv("TOXIPROXY_HOST", "127.0.0.1"),
        port=int(os.getenv("TOXIPROXY_PORT", "8474")),
    )
    proxy = client.get_proxy(proxy_name)
    with _pooled_connection(
        dsn, dedicated, pool_size=1, extra_opts={"heartbeat": 1}
    ) as (connection, _):
        pool = connection.default_channel_pool
        retained = pool.acquire(block=True, timeout=ACQUIRE_TIMEOUT) if held else None
        if retained is None:
            with pool.acquire(block=True, timeout=ACQUIRE_TIMEOUT):
                pass
        toxics = [
            proxy.add_toxic("hb_up", "latency", stream="upstream", attributes={"latency": 4000}),
            proxy.add_toxic("hb_down", "latency", stream="downstream", attributes={"latency": 4000}),
        ]
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and connection.connected:
                time.sleep(0.1)
            if connection.connected:
                pytest.fail("RabbitMQ did not close the silent heartbeat connection")
            for toxic in toxics:
                toxic.remove()
            toxics.clear()
            connection.ensure(
                connection, connection.ensure_connection, max_retries=4, interval_start=0
            )()
            connection.ensure(
                connection, lambda: _publish_from_pool(pool), max_retries=4, interval_start=0
            )()
            _require_exact_capacity(pool, 1, connection._connection)
            if retained is not None:
                retained.release()
                retained.release()
            _require_exact_capacity(pool, 1, connection._connection)
        finally:
            for toxic in toxics:
                toxic.remove()
            if retained is not None:
                retained.release()


@MODES
@pytest.mark.parametrize("held", [False, True], ids=["free_old", "held_old"])
def test_replacement_after_heartbeat_loss_preserves_full_capacity(
    bench_dsn, dedicated, held, management_credentials, no_toxic_on_bench_proxy
):
    """A missed heartbeat closes the connection; the saved pool keeps its capacity."""
    del management_credentials
    _run_scenario(
        _heartbeat_loss_scenario,
        bench_dsn,
        dedicated,
        held,
        no_toxic_on_bench_proxy.name,
    )


def _mixed_cleanup_scenario(dsn, dedicated, credentials):
    """Free, close()-returned and leased channels all close on the broker with no later publish."""
    management = _management(*credentials)
    assert management is not None
    with _pooled_connection(dsn, dedicated) as (connection, tag):
        pool = connection.default_channel_pool
        old = connection._connection
        held = pool.acquire(block=True, timeout=ACQUIRE_TIMEOUT)
        returned = pool.acquire(block=True, timeout=ACQUIRE_TIMEOUT)
        closed = pool.acquire(block=True, timeout=ACQUIRE_TIMEOUT)
        opened_ids = set()
        for channel in (held, returned, closed):
            assert isinstance(channel.channel_id, int)
            opened_ids.add(channel.channel_id)
        returned.release()
        closed.close()
        (name,) = _wait_for_broker_state(lambda: _broker_connection_names(management, tag), bool)
        opened = partial(_broker_channel_ids, management, {name})
        _wait_for_broker_state(opened, lambda ids: len(ids) == POOL_LIMIT)
        observed = _hold_socket_open_until_channels_close(old, lambda: len(opened()))
        with _close_frame_spy(old) as close_frames:
            connection.collect()
        held.release()
        if sorted(close_frames) != sorted(opened_ids):
            pytest.fail(
                f"Cleanup missed pool channels: expected {sorted(opened_ids)}, "
                f"wrote {sorted(close_frames)}"
            )
        if observed["broker_channels"] or not observed["socket_open"]:
            pytest.fail(
                f"Broker channels after cleanup without publishes: {observed}"
            )
        _wait_for_broker_state(opened, lambda ids: len(ids) == 0)


@MODES
def test_mixed_cleanup_closes_channels_without_further_publishes(
    rabbitmq_dsn, dedicated, management_credentials
):
    """Free, close()-returned and leased channels leave no broker channels after collect()."""
    _run_scenario(_mixed_cleanup_scenario, rabbitmq_dsn, dedicated, management_credentials)


@MODES
@pytest.mark.parametrize("pool_size", [1, POOL_LIMIT], ids=["N1", "N3"])
def test_pool_replace_reopens_channel_without_reconnect_or_leak(
    rabbitmq_dsn, dedicated, pool_size, management_credentials
):
    """Replacing a pooled channel returns its slot, closes the old channel and keeps the limit."""
    _run_scenario(_replace_channel_scenario, rabbitmq_dsn, dedicated, management_credentials, pool_size)


def _assert_replacement_live(pool, connection, old, victim, channels):
    """Replaces victim and verifies the old channel died while the connection and siblings live."""
    if pool.replace(victim) is not None:
        pytest.fail("replace() did not return None")
    if victim.is_usable():
        pytest.fail("replace() left the old channel usable")
    if connection._connection is not old or not old.connected:
        pytest.fail("replace() reconnected or lost the live low-level connection")
    for other in channels[:-1]:
        if not other.is_usable():
            pytest.fail("replace() closed another leased channel")
        _publish_on(other)


def _acquire_replacement_and_check_limit(pool, old, victim, leases):
    """Acquires a fresh channel after replace(), publishes on it, and checks the pool limit."""
    try:
        replacement = pool.acquire(block=False)
    except Exception as exc:
        pytest.fail(f"acquire after replace() raised {type(exc).__name__}: {exc}")
    if replacement is victim or not replacement.is_usable():
        pytest.fail("acquire after replace() did not return a fresh usable channel")
    if replacement.connection is not old:
        pytest.fail("replacement channel opened on another connection")
    lease = leases.enter_context(replacement)
    _publish_on(lease)
    try:
        extra = pool.acquire(block=False)
    except ChannelLimitExceeded:
        pass
    else:
        extra.release()
        pytest.fail(f"Non-blocking acquire beyond limit {pool.limit} succeeded after replace()")
    return lease


def _replace_channel_scenario(dsn, dedicated, credentials, pool_size):
    """Repeated replace() cycles at limit 1 and 3 reuse the connection without leaking channels."""
    management = _management(*credentials)
    assert management is not None
    with _pooled_connection(dsn, dedicated, pool_size=pool_size) as (connection, tag):
        pool = connection.default_channel_pool
        old = connection._connection
        (name,) = _wait_for_broker_state(lambda: _broker_connection_names(management, tag), bool)

        def snapshot():
            return _broker_channels_for(management, name)

        _wait_for_broker_state(snapshot, lambda rows: len(rows) == 0)

        with ExitStack() as leases:
            channels = [
                leases.enter_context(pool.acquire(block=True, timeout=ACQUIRE_TIMEOUT))
                for _ in range(pool_size)
            ]
            for channel in channels:
                _publish_on(channel)
            _wait_for_broker_state(snapshot, lambda rows: len(rows) == pool_size)

            for _ in range(3):
                victim = channels[-1]
                _wait_for_broker_state(
                    snapshot,
                    lambda rows: len(rows) == pool_size
                    and {row["number"] for row in rows}
                    == {channel.channel_id for channel in channels},
                )
                _assert_replacement_live(pool, connection, old, victim, channels)
                lease = _acquire_replacement_and_check_limit(pool, old, victim, leases)
                local_open = set(old.channels) - {0}
                expected_open = {channel.channel_id for channel in channels[:-1]} | {lease.channel_id}
                if local_open != expected_open:
                    pytest.fail(
                        f"Local channels {sorted(local_open)} do not match leases {sorted(expected_open)}"
                    )
                channels[-1] = lease
                _wait_for_broker_state(
                    snapshot,
                    lambda rows: len(rows) == pool_size
                    and {row["number"] for row in rows}
                    == {channel.channel_id for channel in channels},
                )


def _broker_channels_for(management, name):
    return [
        row
        for row in management("GET", "/channels")
        if _channel_connection_name(row["connection_details"]) == name
    ]


def _broker_channel_numbers(management, name):
    return {row["number"] for row in _broker_channels_for(management, name)}


def _open_mixed_pool_channels(pool, pool_size):
    """Leases one slot, opens and returns a second when pool_size > 1; the rest stay unopened."""
    leased = pool.acquire(block=True, timeout=ACQUIRE_TIMEOUT)
    pool_ids = {leased.channel_id}
    _publish_on(leased)
    if pool_size > 1:
        with pool.acquire(block=True, timeout=ACQUIRE_TIMEOUT) as returned:
            _publish_on(returned)
            pool_ids.add(returned.channel_id)
    return leased, pool_ids


def _require_pool_closed_connection_alive(pool, connection, old):
    if not pool.closed:
        pytest.fail("force_close_all() did not close the pool")
    try:
        pool.acquire(block=False)
    except RuntimeError:
        pass
    else:
        pytest.fail("Closed pool handed out a channel")
    if connection._connection is not old or not old.connected or connection._closed:
        pytest.fail("force_close_all() reconnected or closed the live connection")


@contextmanager
def _new_pool_at_full_capacity(connection, old, new_pool, pool_size):
    if new_pool.closed or connection._connection is not old:
        pytest.fail("default_channel_pool did not build a fresh pool on the live connection")
    with ExitStack() as leases:
        channels = [
            leases.enter_context(new_pool.acquire(block=True, timeout=ACQUIRE_TIMEOUT))
            for _ in range(pool_size)
        ]
        if len({id(channel) for channel in channels}) != pool_size:
            pytest.fail("New pool handed out duplicate channels")
        if any(channel.connection is not old or not channel.is_usable() for channel in channels):
            pytest.fail("New pool handed out a dead or foreign channel")
        for channel in channels:
            _publish_on(channel)
        try:
            extra = new_pool.acquire(block=False)
        except ChannelLimitExceeded:
            pass
        else:
            extra.release()
            pytest.fail(f"Non-blocking acquire beyond limit {pool_size} succeeded")
        yield channels


def _force_close_pool_live_scenario(dsn, dedicated, credentials, pool_size):
    """Public force_close_all() closes pool channels on the broker and keeps the connection."""
    management = _management(*credentials)
    assert management is not None
    with _pooled_connection(dsn, dedicated, pool_size=pool_size) as (connection, tag):
        pool = connection.default_channel_pool
        old = connection._connection
        assert old is not None
        (name,) = _wait_for_broker_state(lambda: _broker_connection_names(management, tag), bool)
        opened = partial(_broker_channel_numbers, management, name)
        _wait_for_broker_state(opened, lambda ids: len(ids) == 0)

        standalone = connection.channel()
        _publish_on(standalone)
        standalone_id = standalone.channel_id
        _, pool_ids = _open_mixed_pool_channels(pool, pool_size)
        _wait_for_broker_state(opened, lambda ids: ids == pool_ids | {standalone_id})

        with _close_frame_spy(old) as close_frames:
            if pool.force_close_all() is not None:
                pytest.fail("force_close_all() did not return None")

        _require_pool_closed_connection_alive(pool, connection, old)
        if not standalone.is_usable() or set(old.channels) - {0} != {standalone_id}:
            pytest.fail("Standalone channel was closed or pool channels stayed registered")
        _publish_on(standalone)

        new_pool = connection.default_channel_pool
        if new_pool is pool:
            pytest.fail("default_channel_pool reused the closed pool object")
        with _new_pool_at_full_capacity(connection, old, new_pool, pool_size) as channels:
            if sorted(close_frames) != sorted(pool_ids):
                pytest.fail(
                    f"Expected one Channel.Close per opened pool channel {sorted(pool_ids)}, "
                    f"got {sorted(close_frames)}"
                )
            _wait_for_broker_state(
                opened,
                lambda ids: ids == {standalone_id} | {channel.channel_id for channel in channels},
            )


@MODES
@pytest.mark.parametrize("pool_size", [1, POOL_LIMIT], ids=["N1", "N3"])
def test_pool_force_close_all_on_live_connection_opens_new_pool_without_504_or_leak(
    rabbitmq_dsn, dedicated, pool_size, management_credentials
):
    """After public force_close_all(), a new pool opens N channels on the same live connection."""
    _run_scenario(
        _force_close_pool_live_scenario, rabbitmq_dsn, dedicated, management_credentials, pool_size
    )


def _capture_error(outcome, fn):
    try:
        outcome.append(fn())
    except Exception as exc:
        outcome.append(exc)


def _drop_channel_close_ok(old, channel_id, dropped, delayed=None):
    real_on_frame = old.on_inbound_frame

    def drop_frame(frame):
        frame_type, channel, buf = frame
        if (
            frame_type == 1
            and channel == channel_id
            and unpack_from(">HH", buf, 0) == spec.Channel.CloseOk
        ):
            if delayed is not None:
                delayed.append((frame_type, channel, bytes(buf)))
            dropped.set()
            return True
        return real_on_frame(frame)

    old.on_inbound_frame = drop_frame
    return lambda: setattr(old, "on_inbound_frame", real_on_frame)


def _require_unconfirmed_id_still_reserved(connection, old, claimed_id):
    sibling = connection.channel()
    _publish_on(sibling)
    if sibling.channel_id == claimed_id or claimed_id not in old._used_channel_ids:
        pytest.fail("Unconfirmed channel id was reused on the live connection")
    if connection._connection is not old:
        pytest.fail("Lost CloseOk triggered an automatic reconnect")


def _join_close_worker(worker, outcome):
    worker.join(timeout=5)
    if worker.is_alive():
        pytest.fail("Channel close did not finish after the external bound")
    if not outcome or not isinstance(outcome[0], BaseException):
        pytest.fail(f"Expected an error after losing CloseOk, got {outcome}")


def _check_close_deadline(connection, pool, replace, worker):
    if replace:
        with pool._cond:
            assert pool._in_flight == 1
            assert _slot_count(pool) == 0
        with pytest.raises(ChannelLimitExceeded):
            pool.acquire(block=False)
    sibling = connection.channel()
    deadline = time.monotonic() + 2.5
    while worker.is_alive() and time.monotonic() < deadline:
        _publish_on(sibling)
        worker.join(timeout=0.1)
    if worker.is_alive():
        pytest.fail("Публикации продлили ожидание CloseOk сверх read_timeout")
    _publish_on(sibling)


def _lost_close_ok_scenario(dsn, dedicated, credentials, replace=False):
    """A lost Channel.CloseOk keeps its id reserved on the live connection and never reconnects."""
    management = _management(*credentials)
    assert management is not None
    with _pooled_connection(dsn, dedicated, pool_size=1, socket_timeout=1) as (connection, tag):
        pool = connection.default_channel_pool
        old = connection._connection
        assert old is not None
        (name,) = _wait_for_broker_state(lambda: _broker_connection_names(management, tag), bool)
        opened = partial(_broker_channel_numbers, management, name)
        held = pool.acquire(block=True, timeout=ACQUIRE_TIMEOUT)
        claimed_id = held.channel_id
        _wait_for_broker_state(opened, lambda ids: ids == {claimed_id})

        dropped = threading.Event()
        delayed = []
        restore_inbound = _drop_channel_close_ok(old, claimed_id, dropped, delayed)
        outcome = []
        close = partial(pool.replace, held) if replace else pool.force_close_all
        worker = threading.Thread(target=_capture_error, args=(outcome, close))
        worker.start()
        try:
            if not dropped.wait(timeout=5):
                pytest.fail(f"No Channel.CloseOk intercepted for {claimed_id}, got {outcome}")
            if dedicated:
                _check_close_deadline(connection, pool, replace, worker)
            _join_close_worker(worker, outcome)
            assert isinstance(outcome[0], TimeoutError), outcome
            _wait_for_broker_state(opened, lambda ids: claimed_id not in ids)
            if replace:
                with ExitStack() as leases:
                    _acquire_replacement_and_check_limit(pool, old, held, leases)
            _require_unconfirmed_id_still_reserved(connection, old, claimed_id)
            if dedicated:
                restore_inbound()
                with old._transport_lock:
                    old.on_inbound_frame(delayed.pop())
                fresh = old.channel(channel_id=claimed_id) if replace else connection.channel()
                assert fresh.channel_id == claimed_id
                assert held.channel_id is None
                assert connection._connection is old
                _publish_on(fresh)
                with pool._cond:
                    assert _slot_count(pool) == int(replace)
        finally:
            restore_inbound()
            if worker.is_alive():
                connection.close()
                worker.join(timeout=5)
                if worker.is_alive():
                    pytest.fail("Worker thread stayed blocked after connection close")


@MODES
def test_pool_replace_lost_close_ok_keeps_id_and_accounts_for_slot(
    rabbitmq_dsn, dedicated, management_credentials
):
    """После таймаута замены место доступно, но номер канала остаётся занят до подтверждения."""
    _run_scenario(_lost_close_ok_scenario, rabbitmq_dsn, dedicated, management_credentials, True)


@MODES
def test_pool_force_close_all_lost_close_ok_keeps_channel_id_without_reconnect(
    rabbitmq_dsn, dedicated, management_credentials
):
    """Без CloseOk номер остаётся занят на том же соединении."""
    _run_scenario(_lost_close_ok_scenario, rabbitmq_dsn, dedicated, management_credentials)


def _channel_id_exhaustion_scenario(dsn, dedicated):
    with _pooled_connection(dsn, dedicated, pool_size=1, socket_timeout=1) as (connection, _):
        pool = connection.default_channel_pool
        sibling = connection.channel()
        low = connection._connection
        assert low is not None
        low.channel_max = 3
        for _ in range(2):
            victim = pool.acquire()
            dropped = threading.Event()
            restore = _drop_channel_close_ok(low, victim.channel_id, dropped)
            try:
                with pytest.raises(TimeoutError):
                    pool.replace(victim)
                assert dropped.is_set()
            finally:
                restore()
        with pytest.raises(ResourceError, match="No free channel ids"):
            pool.acquire(block=False)
        with pool._cond:
            assert _slot_count(pool) == 1
            assert pool._in_flight == 0
            assert not pool._dirty
        _publish_on(sibling)
        assert connection._connection is low


@MODES
def test_channel_id_exhaustion_keeps_sibling_alive(rabbitmq_dsn, dedicated):
    """Исчерпание номеров не отнимает место пула и не прерывает соседнюю публикацию."""
    _run_scenario(_channel_id_exhaustion_scenario, rabbitmq_dsn, dedicated)


if __name__ == "__main__":
    scenarios = {
        scenario.__name__: scenario
        for scenario in (
            _broker_close_scenario,
            _dead_transport_scenario,
            _low_level_teardown_scenario,
            _live_transport_scenario,
            _failing_close_frame_scenario,
            _plain_collect_cleanup_scenario,
            _unreachable_broker_scenario,
            _broker_channel_scenario,
            _force_closed_channel_scenario,
            _concurrent_broker_close_scenario,
            _replace_without_collect_scenario,
            _heartbeat_loss_scenario,
            _mixed_cleanup_scenario,
            _resize_during_open_scenario,
            _replace_channel_scenario,
            _force_close_pool_live_scenario,
            _lost_close_ok_scenario,
            _channel_id_exhaustion_scenario,
        )
    }
    try:
        scenarios[sys.argv[1]](*json.load(sys.stdin))
    except pytest.skip.Exception as exc:
        print(exc)
        sys.exit(SKIP_EXIT_CODE)
