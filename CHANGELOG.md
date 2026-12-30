## v0.7.2 (2026-12-30)

### Fix

- Restore full channel pool capacity after reconnect, including for callers holding the original pool reference.
- Keep `ThreadSafeConnection.collect(self)` overrides compatible during cleanup.
- Count in-flight channel opens when increasing the pool limit.
- Restore the slot when replacing a borrowed channel, even if closing it fails.
- Close pooled channels on the broker before reusing their numbers on a live connection, avoiding RabbitMQ error 504.
- In dedicated drainer mode, apply a positive `read_timeout` to each pool `Channel.CloseOk` wait. On timeout, raise `TimeoutError` without disconnecting other channels. Reclaim the number after a late reply.

## v0.7.1 (2026-07-16)

### Fix

- close() deadlock in legacy mode under concurrent drain_events

## v0.7.0 (2026-07-16)

### Feat

- **transport**: optional dedicated drainer thread

### Fix

- **transport**: bound the drainer heartbeat write with a timeout
- **pre-commit**: run mypy serially to avoid cache race

## v0.6.4 (2026-07-14)

### Fix

- **ThreadSafeChannel**: publisher never crashes with AttributeError during reconnect

## v0.6.3 (2026-05-19)

### Fix

- **KombuConnection**: release outstanding pool channels in collect()

## v0.6.2 (2025-12-23)

### Fix

- resolve race conditions in channel_thread_bindings

## v0.6.1 (2025-12-07)

### Fix

- no more get old exception when wait drain (race condition); + propagate only connection errors + performance improvement

## v0.6.0 (2025-12-04)

### Feat

- propagate exception from drain-thread to waiter-threads

### Fix

- **ThreadSafeChannel**: prevent double-release race condition in close/collect
- **connection**: no more potential deadlock in tests, when you have only one source of events - your test; py3.9 dropped

## v0.5.1 (2024-11-01)

### Fix

- **KombuConnection**: AssertError when make `connection.ensure(connection, ...)`

## v0.5.0 (2024-10-29)

### Feat

- now connection.Producer can be used with pooled channels and relase it automatically

### Fix

- race condition: now closed channel can't be acquired again
- channel leak in Connection.default_channel (regression e821b32cd7); Revert back default_channel creation method

## v0.4.2 (2024-10-21)

### Fix

- now connection can be restored after SSLError (details in full comment)

## v0.4.1 (2024-10-03)

### Fix

- **ChannelPool**: deadlock on ChannelPool.acquire(block=True) (regression at 41c7ac86eaad8b28b298900e5cc9619602552c7f)

## v0.4.0 (2024-09-18)

### Feat

- **ChannelPool**: more robust KombuConnection.default_channel_pool recreation
- **ChannelPool**: ThreadSafeChannel.close()  first try return channel to pool instead closing, .force_close() method added to close in any way;

## v0.3.1 (2024-09-12)

### Fix

- **ChannelPool**: ignore closed channel when release

## v0.3.0 (2024-06-06)

### Feat

- KombuConnection.default_channel now threadsafe
- new method KombuConnection.from_kombu_connection() to recreate thread-safe KombuConnection from already exists kombu.Connection
- add env KOMBU_PYAMQP_THREADSAFE_DEBUG to logging more details about locks; maybe in feature added some other info

### Fix

- now KombuConnection correctly check internal transport when replace it via thread-safe variant (previously it's always raise error)
- now KombuConnection.default_channel_pool allow return channel to pool back if it reusable; ensure connection is connected when create pool

## v0.2.0 (2024-05-13)

### Feat

- now KombuConnection by default use "shared" transport version (previously you should use `add_shared_amqp_transport` or `monkeypatch_pyamqp_transport` functions)

## v0.1.0 (2024-03-24)

### Feat

- initial

## v0.0.0 (2024-03-24)
