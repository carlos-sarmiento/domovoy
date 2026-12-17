# Loop Monitor: Catch Blocking Calls

Every Domovoy app runs on one shared asyncio event loop. A
synchronous call in any app (a blocking `socket.connect`, `time.sleep`,
`requests.get`, a slow file read) freezes **every other app** for as long as it
runs: callbacks wait, schedules fire late, and HA events queue up. Python says
nothing about it. The loop monitor detects these stalls, names the app and the
line responsible, and alerts you.

## What You Get

When the loop stops responding for longer than `threshold_seconds`, the
monitor reports the stall once the loop recovers:

- **An ERROR in the offending app's log**, with the duration, the file and line
  in that app, the callback id, and the stack sampled *during* the stall:

  ```text
  [ERROR][internet_check][InternetUptimeCheckWithDns.internet_is_up]
  BLOCKED THE EVENT LOOP for 3.00s at /config/apps/infra/internet_check_apps.py:69
  in is_internet_up (callback scheduler-…). …
  ```

- **A Home Assistant notification** (persistent notification, plus mobile push
  when `notifications.notify_service` is set), throttled per app by
  `notifications.throttle` (default 15 minutes).
- **A `domovoy_event_loop_blocked` HA event** with `app_name`,
  `duration_seconds`, `location`, and `timestamp`, for your own automations.
- **Metrics**: `domovoy_event_loop_blocks_total` and
  `domovoy_event_loop_blocked_seconds_total` on `/metrics`.

## Configuration

The monitor is on by default:

```yaml
loop_monitor:
  enabled: true           # default
  threshold_seconds: 0.5  # report stalls at least this long
  notify: true            # HA notification for app-attributed stalls
```

Notifications reuse the `notifications` channels (`persistent_notification`,
`notify_service`, `throttle`). They are independent of
`notifications.on_app_failed`: turning off failure alerts does not silence
loop-block alerts; use `loop_monitor.notify: false` for that.

## How Attribution Works

A heartbeat runs on the loop every 100 ms (or a fifth of the threshold, if
that is shorter). A watcher thread notices when it goes stale and samples the
loop thread's stack while the loop is still stuck, so the sample points at the
blocking call rather than at whatever ran afterwards. The stack is walked for
code belonging to an app: app methods, the app's plugins, and its callback
wrapper.

A stall is blamed on an app only when every sample agrees on the same app and
function. A loop can also fall behind because it is busy with many short
callbacks (for example, 200 apps initializing after an HA restart). Those
samples land in different code, so such stalls are logged as an engine
WARNING ("busy with many callbacks") without blaming or notifying anyone. The
same goes for stalls in no app's code, such as module imports during a reload
or garbage-collection pauses.

## Fixing a Reported Stall

Replace the blocking call with an async one, or move it off the loop:

```python
# Blocking: freezes every app for up to 3 seconds
socket.socket().connect((host, 53))

# Non-blocking
async with asyncio.timeout(3):
    _reader, writer = await asyncio.open_connection(host, 53)
writer.close()

# A blocking library you cannot replace: run it in a worker thread
result = await self.utils.run_in_executor(requests.get, url, timeout=5)
```

Use `await self.time.sleep_for(...)` instead of `time.sleep`, and `self.http`
instead of a synchronous HTTP client.
