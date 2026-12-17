# Watchdog — Auto-Restart Failed Apps

The watchdog is an engine-level supervisor that automatically
restarts apps that enter FAILED status, using exponential backoff and a
max-attempts cap. When retries are exhausted it leaves the app FAILED and pages
you once via [App-Failure Notifications](notifications.md).

## Why This Matters

Many real failures are transient: a cloud API times out during `initialize()`,
Home Assistant is briefly unreachable during a reboot race, a flaky device
does not answer. Without the watchdog a FAILED app stays dead until you notice
it — until a file touch, an HA reconnect, or a manual restart. The watchdog
turns "dead until I notice" into "recovered on its own", while still paging you
for a failure that is *not* transient.

## Disabled by Default

The watchdog is **opt-in**. Auto-restart can mask a real bug — an app that
fails every time it starts will simply churn through restarts — so you turn it
on deliberately:

```yaml
watchdog:
  enabled: true            # default is false
  max_retries: 5           # attempts before giving up
  backoff_schedule: [30, 120, 600, 3600]  # seconds per attempt; last value repeats (the cap)
  stability_window_seconds: 30  # app must stay RUNNING this long to reset backoff
  history_size: 100        # recent restart records kept in memory
```

## How Backoff Works

When an app enters FAILED, the watchdog schedules a restart after the first
backoff (`backoff_schedule[0]`, default 30s). If that restart still leaves the
app FAILED, it waits the next backoff (120s), then the next (600s), and so on.
Once the attempt index runs past the end of the schedule, the **last value
repeats** as the cap — so with the default schedule the retry interval never
exceeds one hour.

`max_retries` caps the number of attempts. With `max_retries: 5` the watchdog
tries at most five times before giving up.

## Resetting Backoff — What Counts as Success

Reaching RUNNING once is not enough: a crash-loop can flap RUNNING for a
moment and die again, which would silently drain the retry budget. So after a
successful restart the watchdog waits `stability_window_seconds` and only
resets the app's backoff if it is **still RUNNING** at the end of the window.
A flap back to FAILED during the window continues the backoff episode.

Backoff also resets (a fresh episode, starting from attempt #1) on:

- **A manual restart** — MCP `restart_app`, GraphQL `restartApp`, or
  `meta.restart_app()`. User intent wins: any pending retry is cancelled and
  the schedule starts over on the next failure.
- **A hot reload** — saving a file (or an on-demand `reload`) is fresh code.
  The watchdog cancels any pending retry for the touched apps so it never
  fights the reload pipeline, and if the reload leaves an app FAILED it re-arms
  the watchdog from a clean slate (not a continuation of a pre-reload episode).

## Give-Up Behavior

When retries are exhausted the app is left FAILED (the watchdog does not keep
trying) and a single notification is pushed through the failure-notification channel with
phase `watchdog`. You are paged exactly once, at the point where automatic
recovery gave up — not once per retry. A subsequent failure while the app is in
the given-up state does not re-arm the watchdog until a manual restart or reload
clears it.

## Per-App Opt-Out

An app can opt out of the watchdog at registration, independent of the global
switch:

```python
register_app(
    app_class=MyApp,
    app_name="my_flaky_app",
    config=MyConfig(...),
    watchdog=False,   # this app is never auto-restarted
)
```

`register_app_multiple(..., watchdog=False)` opts out every instance in the
group. The built-in `domovoy_health` app is always excluded.

## Interaction with the Health Device and Availability

A FAILED app's servent entities are marked `unavailable`
([ServEnt availability](servents.md)). A successful watchdog restart re-creates
those entities through the normal path, which restores availability — there is
no double-marking. The [health device](health-device.md) reflects the app's
current status, so an app that recovers via the watchdog stops counting toward
`sensor.domovoy_apps_failed`.

## Inspecting Watchdog Activity

Recent auto-restart records are available through the MCP
`get_watchdog_history` tool: each record carries the app name, attempt number,
the max-retry cap, the backoff waited, the outcome
(`recovered` / `retry_scheduled` / `exhausted`), and the last error summary.
Records are also logged: an INFO line when a retry is scheduled, a WARNING when
a restart is attempted, and an ERROR when retries are exhausted.

## Configuration Reference

| Key                        | Default                | Description                                                  |
| -------------------------- | ---------------------- | ------------------------------------------------------------ |
| `enabled`                  | `false`                | Master switch; `true` enables auto-restart                   |
| `max_retries`              | `5`                    | Attempts before giving up                                    |
| `backoff_schedule`         | `[30, 120, 600, 3600]` | Seconds per attempt; the last value repeats as the cap       |
| `stability_window_seconds` | `30`                   | RUNNING must hold this long after a restart to reset backoff |
| `history_size`             | `100`                  | Recent restart records retained in memory                    |
