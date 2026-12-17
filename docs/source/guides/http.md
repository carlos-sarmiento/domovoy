# Outbound HTTP Guide

The `http` plugin (`self.http`) lets apps make outbound HTTP requests without
managing an `aiohttp` session or blocking the event loop. A single
`aiohttp.ClientSession` is owned by the engine and shared across every app; it
is created lazily on first use and closed exactly once on engine shutdown, so
apps never leak or double-close connections across hot reloads.

The plugin is always available (no configuration required) and works in
standalone mode with or without Home Assistant.

## Making Requests

The request examples below cover the HTTP helper API.

### Typed JSON GET

Use `get_json()` to fetch a URL and deserialize the JSON response into a pyserde
`@deserialize` dataclass via the `into=` argument:

```python
from dataclasses import dataclass
from serde import deserialize
from domovoy.applications import AppBase, EmptyAppConfig
from domovoy.applications.types import Interval, Retry


@deserialize
@dataclass
class InverterStatus:
    watts: int
    online: bool


class InverterApp(AppBase[EmptyAppConfig]):
    async def initialize(self) -> None:
        status = await self.http.get_json(
            "http://inverter.lan/api/status",
            into=InverterStatus,
            timeout=Interval(seconds=10),
            retries=Retry(attempts=3, backoff=Interval(seconds=2)),
        )
        self.log.info("Inverter is drawing {watts}W", watts=status.watts)
```

Omit `into=` to get plain Python objects (`dict`/`list`) back instead of a typed
dataclass.

### Typed JSON POST

`post_json()` serializes a pyserde `@serialize` dataclass (or a plain
`dict`/`list`) into the request body and parses the JSON response:

```python
from dataclasses import dataclass
from serde import serialize
from domovoy.applications import SecretRef


@serialize
@dataclass
class NotifyRequest:
    msg: str


await self.http.post_json(
    "https://api.example.com/v1/notify",
    body=NotifyRequest(msg="Garage open"),
    bearer=SecretRef("example_api_key"),
)
```

When the response has no body, `post_json()` returns `None`.

### Raw Requests

`request()` is the escape hatch. It returns a raw `HttpResponse` so you can read
non-JSON bodies, inspect headers/status, or download text (for example an ICS
calendar):

```python
resp = await self.http.request("GET", "https://calendar.example.com/family.ics")
ics_text = resp.text()
```

`HttpResponse` exposes:

| Member         | Description                                |
| -------------- | ------------------------------------------ |
| `status`       | Integer HTTP status code                   |
| `headers`      | Response headers                           |
| `content`      | Raw response body as `bytes`               |
| `text()`       | Body decoded as text                       |
| `json()`       | Body parsed as plain JSON objects          |
| `parse(Type)`  | Body deserialized into a pyserde dataclass |
| `is_success()` | `True` for 2xx status codes                |

The body is read fully before the response is returned so the shared connection
is released immediately.

## Authentication

Auth strategies resolve their secret at request time, so vault hot-reload
rotates credentials without restarting the app. Any secret argument accepts a
plain `str` or a `SecretRef`.

```python
from domovoy.applications import SecretRef
from domovoy.core.services.http import BearerAuth, BasicAuth, HeaderAuth

# Shorthand: bearer= on any request method
await self.http.get_json(url, bearer=SecretRef("api_key"))

# Explicit strategies via auth=
await self.http.request("GET", url, auth=BearerAuth(SecretRef("api_key")))
await self.http.request("GET", url, auth=BasicAuth("user", SecretRef("password")))
await self.http.request("GET", url, auth=HeaderAuth("X-API-Key", SecretRef("api_key")))
```

Pass either `bearer=` or `auth=`, not both.

### Per-App Defaults

Set default headers and auth once (typically in `initialize`) and they are
merged into every subsequent request. Per-request `headers` are layered on top,
and a per-request `bearer`/`auth` overrides the default:

```python
async def initialize(self) -> None:
    self.http.set_defaults(
        headers={"User-Agent": "my-app/1.0"},
        bearer=SecretRef("api_key"),
    )
```

## Timeouts and Retries

Every request has a default timeout of 30 seconds; pass `timeout=Interval(...)`
to override it. Retries are described with the reusable `Retry` policy:

```python
from domovoy.applications.types import Interval, Retry

Retry(
    attempts=3,                       # total attempts (1 initial + 2 retries)
    backoff=Interval(seconds=1),      # base delay between attempts
    backoff_multiplier=2.0,           # exponential backoff (1s, 2s, 4s, ...)
    max_backoff=Interval(seconds=30), # optional ceiling on the delay
)
```

Only transient failures are retried: connection errors, timeouts, HTTP `429`,
and any `5xx`. Deterministic `4xx` client errors are not retried.

`Retry` is deliberately transport-agnostic and is intended for reuse by other
authoring APIs that want bounded retries with backoff.

## Error Handling

Every failure — a non-2xx status, a connection error, or a timeout — raises a
single `HttpRequestError`. It carries the request `method` and `url`, plus a
`status` and a bounded `body_snippet` when the failure came from a response
(both `None` for connection/timeout errors). Because it is a normal exception,
Domovoy's callback exception instrumentation logs it with full context.

```python
from domovoy.core.services.http import HttpRequestError

try:
    status = await self.http.get_json(url, into=InverterStatus)
except HttpRequestError as e:
    self.log.warning(
        "Inverter poll failed: status={status}", status=e.status,
    )
```

## Scheduled API Polling Into Entities (`poll_into`)

Half of the "call an API" automations are really "poll an API and expose the
result as a sensor". `self.callbacks.poll_into` braids together
the pieces you would otherwise wire by hand — `run_every` scheduling,
`self.http.get_json` fetching, value extraction, ServEnt `set_to()` updates,
and a mark-unavailable-on-repeated-error policy — into one call:

```python
from dataclasses import dataclass

from serde import deserialize

from domovoy.applications import AppBase, AppConfigBase, SecretRef
from domovoy.applications.types import Interval, Retry
from domovoy.plugins.callbacks.poll_into import PollErrorPolicy


@deserialize
@dataclass
class PriceResponse:
    cents_per_kwh: float


class ElectricityPrice(AppBase[AppConfigBase]):
    async def initialize(self) -> None:
        price = await self.servents.create_sensor(
            "kwh_price",
            "Electricity Price",
            unit_of_measurement="¢/kWh",
        )

        self._poll_id = self.callbacks.poll_into(
            url="https://api.utility.com/price/now",
            into=PriceResponse,                       # pyserde dataclass
            extract=lambda p: p.cents_per_kwh,
            target=price,
            every=Interval(minutes=15),
            on_error=PollErrorPolicy(mark_unavailable_after=3),
            bearer=SecretRef("utility_api_key"),
        )
```

Every 15 minutes the URL is fetched, the JSON response is parsed into
`PriceResponse`, `extract` pulls out the value, and the sensor is updated with
`set_to()`.

### Behavior

- **Errors never crash the app.** Any failure in the fetch/parse/extract/write
  pipeline is logged as a warning and counted; the next cycle polls again.
- **Availability flip.** After `mark_unavailable_after` *consecutive* failures
  (default 3) the target entity is marked `unavailable` — once per failure
  streak, not on every failing cycle. The next successful poll writes a state
  again, which restores availability automatically and resets the
  counter.
- **Cancellable.** The return value is a normal scheduler callback id; pass it
  to `self.callbacks.cancel_callback(...)` to stop polling. Like every
  callback, it is also cleaned up automatically on app termination and hot
  reload.
- **Optional pieces.** `into=` may be omitted to receive plain
  dicts/lists; `extract=` may be omitted to write the payload as-is.
  `bearer=` accepts a plain string or a `SecretRef` resolved lazily per
  request. `headers=`, `params=`, `timeout=`, and `retries=` are forwarded to
  `get_json` — a `Retry` policy applies *within* a single poll cycle, on top
  of the outer polling schedule.

### Standalone weather example (Open-Meteo)

Open-Meteo is free, keyless, and JSON — ideal for a standalone (no Home
Assistant is required for the fetch; ServEnts entities do require HA):

```python
@deserialize
@dataclass
class OpenMeteoCurrent:
    temperature_2m: float
    wind_speed_10m: float


@deserialize
@dataclass
class OpenMeteoNow:
    current: OpenMeteoCurrent


wind = await self.servents.create_sensor(
    "wind_speed", "Wind Speed", unit_of_measurement="km/h",
)

self.callbacks.poll_into(
    url="https://api.open-meteo.com/v1/forecast",
    params={
        "latitude": "52.52",
        "longitude": "13.41",
        "current": "temperature_2m,wind_speed_10m",
    },
    into=OpenMeteoNow,
    extract=lambda w: w.current.wind_speed_10m,
    target=wind,
    every=Interval(minutes=10),
)
```
