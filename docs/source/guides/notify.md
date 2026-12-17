# Notifications (`self.notify`)

Send push notifications directly from apps through named channels
configured in `config.yml` — ntfy, Telegram, or Pushover. Delivery goes over
Domovoy's shared outbound HTTP session and **never requires Home Assistant**:
notifications keep working when HA is down, which is exactly when you most
need them, and they are the only notification path in standalone mode.

## Quick Start

Configure a channel in `config.yml`:

```yaml
notify:
  default: phone
  channels:
    phone:
      type: ntfy
      url: https://ntfy.sh
      topic: my-secret-topic
```

Send from any app:

```python
from domovoy.plugins.notify import Priority

class SumpPumpApp(AppBase[SumpPumpConfig]):
    async def on_pump_running(self, entity_id, new) -> None:
        await self.notify.send("Sump pump running!", priority=Priority.URGENT)
```

## Configuration

The top-level `notify` block defines named channels and an optional default:

```yaml
notify:
  default: phone # channel used when send() has no channel= argument
  channels:
    phone:
      type: ntfy
      url: https://ntfy.sh # any ntfy-compatible server (self-hosted works)
      topic: my-secret-topic
      token: { secret: ntfy_token } # optional bearer token, from the vault
    family:
      type: telegram
      bot_token: { secret: telegram_bot_token }
      chat_id: 123456789
    emergencies:
      type: pushover
      user_key: { secret: pushover_user }
      api_token: { secret: pushover_token }
```

| Key        | Description                                                       |
| ---------- | ----------------------------------------------------------------- |
| `default`  | Channel name used when `send()` is called without `channel=`.     |
| `channels` | Mapping of channel name to provider settings (see provider docs). |

Configuration is validated at startup: an unknown provider `type`, a `default`
that names a missing channel, or missing required provider fields fail fast
with a clear error.

### Secrets

Every secret-bearing field (`token`, `bot_token`, `user_key`, `api_token`)
accepts either a plain string or the mapping form `{secret: <vault-key>}`,
which becomes a `SecretRef` resolved from the encrypted vault **at send time**.
Vault hot-reloads therefore rotate provider credentials without restarting
Domovoy.

## Providers

The provider sections below describe notification targets.

### ntfy (`type: ntfy`)

The flagship provider — one HTTP POST, self-hostable, no account needed for
ntfy.sh public topics.

| Field   | Required | Description                                             |
| ------- | -------- | ------------------------------------------------------- |
| `url`   | yes      | Server base URL (e.g. `https://ntfy.sh` or self-hosted) |
| `topic` | yes      | The ntfy topic to publish to                            |
| `token` | no       | Bearer token for protected topics (string or secret)    |

ntfy supports the full feature set of `send()`: `title`, `priority` (mapped to
ntfy's `min`/`low`/`default`/`high`/`urgent`), `tags` (emoji shortcodes like
`warning` or `rotating_light`), and `click` (URL opened on tap).

### Telegram (`type: telegram`)

Sends via the Telegram Bot API `sendMessage` method.

| Field       | Required | Description                                   |
| ----------- | -------- | --------------------------------------------- |
| `bot_token` | yes      | Bot API token from @BotFather (string/secret) |
| `chat_id`   | yes      | Destination chat, group, or channel id        |

`title` is rendered as a bold MarkdownV2 header line. `Priority.URGENT`
prepends `URGENT:` (Telegram has no native push-priority). `tags` and `click`
are ignored.

### Pushover (`type: pushover`)

Sends via the Pushover `messages.json` API.

| Field       | Required | Description                                |
| ----------- | -------- | ------------------------------------------ |
| `user_key`  | yes      | Pushover user or group key (string/secret) |
| `api_token` | yes      | Application API token (string/secret)      |

`priority` maps directly to Pushover's `-2` through `2` scale.
`Priority.URGENT` (Pushover emergency priority) automatically includes the
required `retry: 30` / `expire: 3600` parameters. `tags` and `click` are
ignored.

### Event webhook (`type: event_webhook`)

An event webhook channel hands notifications to a rule-based notification hub
that you run yourself. Unlike the other providers, it does not deliver anything
itself: Domovoy POSTs one `notification/notify` event to the hub, and the hub's
rules decide where it goes (a phone push, a spoken announcement, a chat message,
or nowhere). Use it when routing should live in one place instead of being
hardcoded per app. Any service that accepts the event shape below works.

```yaml
notify:
  channels:
    event_webhook:
      type: event_webhook
      url: { secret: event_webhook_url } # e.g. https://events.example.com
      token: { secret: event_webhook_token } # hub bearer token
```

| Field   | Required | Description                                                                |
| ------- | -------- | -------------------------------------------------------------------------- |
| `url`   | yes      | Event hub base URL; events go to `POST {url}/v1/events`. String or secret. |
| `token` | yes      | Bearer token for the event hub. String or secret.                          |

Both fields accept the `{secret: <vault-key>}` form, so the hub URL and its token
can both live in the encrypted vault and rotate without a restart.

Each send publishes exactly one event in this shape:

```json
{
  "event_id": "018f4c2e-7a31-7000-8000-000000000000",
  "category": "notification",
  "event_type": "notify",
  "key": { "type": "source", "value": "washing_machine" },
  "occurred_at": "2026-11-12T21:04:11.204Z",
  "message": "Washer finished",
  "data": { "tags": ["home"], "priority": 4, "title": "Laundry", "speak": true }
}
```

- `event_id` is a fresh UUIDv7 per send, which is what lets the hub dedupe a
  redelivered event. The hub answers 2xx for both a new and a duplicate id, so a
  retry of a request that already landed is harmless.
- `key.value` is the **name of the app that sent it**, taken from the app
  registration rather than the caller, because that is what rules route on.
- `data.priority` is the cross-provider `Priority` mapped onto 1-5, with
  `Priority.DEFAULT` landing on 3.
- `data.speak` is present only when you pass `speak=`. `speak=False` and “no
  opinion” are different: `None` leaves the choice to the rule.

Only transient failures are retried (connection errors, timeouts, 429, 5xx), the
timeout is short, and the retry count is small: publishing happens inside an app
callback and must not wedge the app while the hub is down. After those bounded
retries the failure raises `NotifyError` with `provider="event_webhook"`, and the token
never appears in it. Treat the notification as best-effort and carry on:

```python
from domovoy.plugins.notify import NotifyError, Priority

try:
    await self.notify.send(
        "Washer finished",
        channel="event_webhook",
        title="Laundry",
        tags=["home"],
        priority=Priority.HIGH,
        speak=True,
    )
except NotifyError as e:
    self.log.warning("Event hub unreachable, notification dropped: {err}", err=str(e))
```

`self.notify.has_channel("event_webhook")` lets a feature fall back to another delivery
path, so app code can merge before the channel exists in a given deployment.

A hub can also call back into Domovoy, for example to have an app speak a
message or raise an alert, by POSTing to an app webhook such as
`/apps/my_router/announce` with its own bearer token. That is ordinary app
webhook territory — see [webhooks.md](webhooks.md).

## API

```python
await self.notify.send(
    message,                     # str: notification body
    channel="family",            # optional: named channel (default: notify.default)
    title="ALERT",               # optional: provider-dependent title
    priority=Priority.URGENT,    # optional: cross-provider priority enum
    tags=["warning"],            # optional: ntfy emoji shortcode tags
    click="https://example.com/cam", # optional: ntfy tap-to-open URL
)
```

### Priority

`Priority` is a cross-provider `IntEnum` importable from
`domovoy.plugins.notify`:

| Value              | ntfy      | Pushover | Telegram         |
| ------------------ | --------- | -------- | ---------------- |
| `Priority.MIN`     | `min`     | `-2`     | (no effect)      |
| `Priority.LOW`     | `low`     | `-1`     | (no effect)      |
| `Priority.DEFAULT` | `default` | `0`      | (no effect)      |
| `Priority.HIGH`    | `high`    | `1`      | (no effect)      |
| `Priority.URGENT`  | `urgent`  | `2`      | `URGENT:` prefix |

## Error Handling

Failures raise `NotifyError` (from `domovoy.plugins.notify`), carrying:

- `channel`: the channel name that failed
- `provider`: the provider type (`ntfy` / `telegram` / `pushover`)
- `status`: the HTTP status when the provider responded, `None` for
  connection errors and timeouts

Credential values are **never** included in the error message (the Telegram
bot token embedded in the API URL is explicitly redacted). Calling `send()`
with no `channel=` and no configured `default`, or with an unknown channel
name, also raises `NotifyError` with an actionable message.

Exceptions in callbacks are logged by the framework without crashing the app,
so an unreachable notification provider degrades gracefully. Wrap `send()` in
a `try`/`except NotifyError` if you want fallback behavior (e.g. try a second
channel).

```python
from domovoy.plugins.notify import NotifyError

try:
    await self.notify.send("Water leak!", priority=Priority.URGENT)
except NotifyError as e:
    self.log.error("Notification failed via {provider}: {err}", provider=e.provider, err=str(e))
    await self.notify.send("Water leak!", channel="backup_channel")
```

## Authoring Sugar: Targets, Actions, and Quiet Hours

Beyond the basic send API, the plugin provides authoring convenience helpers
for common patterns: named target routing, quiet-hour guards, and mobile
notification actions.

### Named Target Routing

Instead of hardcoding channel names, use `targets=` to route by recipient name.
Each target name maps to a configured channel:

```yaml
# config.yml
notify:
  channels:
    mobile_carlos: { type: ntfy, url: "...", topic: "carlos" }
    mobile_sarah:  { type: ntfy, url: "...", topic: "sarah" }
    home_tts:      { type: ntfy, url: "...", topic: "house" }
```

```python
# app.py
from domovoy.plugins.notify import NotifyAction

async def on_garage_open(self, entity_id, new) -> None:
    # Route to Carlos' phone
    await self.notify.send(
        "Garage left open",
        targets=["mobile_carlos"],
        title="Alert",
    )

    # Route to Sarah's phone
    await self.notify.send(
        "Garage left open",
        targets=["mobile_sarah"],
    )
```

**Note:** `targets=` and `channel=` are mutually exclusive — pass one or the
other, not both. Current releases send to the first target in `targets`; call
`send()` once per recipient when you need parallel delivery.

### Quiet-Hour Suppression for Non-Urgent Messages

Messages marked `urgent=False` can be suppressed during configured quiet hours,
preventing notifications from waking people overnight while still allowing
emergencies through:

```python
# This will send anytime
await self.notify.send("Water leak!", urgent=True)

# This will send only outside quiet hours (when no quiet hours configured, always sends)
await self.notify.send("Dinner is ready", urgent=False)
```

Quiet-hour configuration is reserved for a future release. In current Domovoy
versions, `urgent=False` is accepted for API compatibility but notifications
always send because no quiet-hour window is configured.

### Condition Guards

The `when=` parameter allows notifications to be sent only
when arbitrary conditions pass. Use any :class:`~domovoy.plugins.callbacks.conditions.Condition`
from the conditions module:

```python
from domovoy.plugins.callbacks.conditions import (
    StateIs, TimeBetween, Not, AnyOf,
)

class GarageApp(AppBase[GarageConfig]):
    async def on_garage_open(self, entity_id, new) -> None:
        # Notify only if someone is home AND it's daytime
        await self.notify.send(
            "Garage open",
            when=[
                StateIs(entities.person.carlos, "home"),
                TimeBetween("08:00", "22:00"),
            ],
        )

        # Notify only if NOT in "do not disturb" mode
        await self.notify.send(
            "Garage open",
            when=Not(StateIs(self.hass.entities.input_select.mode, "DND")),
        )
```

A failing condition quietly suppresses the send — no error raised, and the
suppression is logged at DEBUG level for troubleshooting.

### Mobile Notification Actions

The `actions=` parameter adds buttons to mobile notifications (on Telegram and
Pushover; ntfy is text-only). Each action is a :class:`NotifyAction` with a
label and optional identifier:

```python
from domovoy.plugins.notify import NotifyAction

await self.notify.send(
    "Garage left open for 10 minutes",
    targets=["mobile_carlos"],
    title="Garage",
    actions=[
        NotifyAction("Close it", "close_garage"),
        NotifyAction("Snooze 1h", "snooze_1h"),
        NotifyAction("Ignore", "ignore"),
    ],
)
```

**Note:** Action handling in the mobile app (tapping a button and sending back
a result) requires integration with :meth:`domovoy.plugins.hass.HassPlugin.notify`
and its ``ask()`` method — `self.notify` sends the actions but does not await
a response. For request/response notification workflows, use
``self.hass.notify(...).ask(...)`` instead.

### Text-to-Speech with Guards

The `tts()` method announces text via Home Assistant's TTS system, with the same
condition guards and quiet-hour support:

```python
# Announce only if home automation is not in silent mode
await self.notify.tts(
    "Dinner is ready",
    when=Not(StateIs(entities.input_select.mode, "Silent")),
    urgent=False,  # Suppressed during quiet hours if configured
)

# Emergency alert — always speak
await self.notify.tts(
    "Water leak detected in basement!",
    urgent=True,
)
```

`tts()` requires Home Assistant to be configured (raises `RuntimeError` if not).
Under the hood it uses :meth:`~domovoy.plugins.hass.HassPlugin.media.announce`
with volume/resume control and optional TTS engine selection.

## Relationship to Other Notification Features

- **`self.hass.notify(...)`** sends through Home Assistant's
  mobile-app notify services — richer device integration (actionable
  notifications, critical alerts) but requires HA to be up.
- **App-failure notifications** (`notifications:` config block)
  are engine-level pushes into HA when an app enters FAILED state — a separate
  system from `self.notify`.
- **`self.notify`** (this page, `notify:` config block) is the HA-independent
  path: it works in standalone mode and while HA is down.
- **Authoring sugar** (this section) wraps basic notify with named
  targets, quiet hours, and condition guards — thin sugar, no new transport.
