# LLM Helper (`self.llm`)

Call large language models directly from apps without managing HTTP
sessions, credentials, or provider differences. `self.llm` exposes two
operations:

- **`complete(prompt, system=, max_tokens=) -> str`** — single-turn chat call;
  returns the model's text reply.
- **`extract(text, into=DataclassType, instructions=) -> T`** — structured
  extraction: the model is told to output JSON matching your dataclass schema,
  which is then parsed by pyserde.

Delivery goes over Domovoy's shared outbound HTTP session and never requires
Home Assistant. Three providers are supported: Anthropic, OpenAI, and Ollama
(local).

## Quick Start

Add an `llm:` block to `config.yml`:

```yaml
llm:
  provider: anthropic
  model: claude-haiku-4-5
  api_key: { secret: anthropic_api_key }
```

Then use it in any app:

```python
class SummaryApp(AppBase[SummaryConfig]):
    async def initialize(self) -> None:
        summary = await self.llm.complete(
            "Summarise this in one sentence: " + long_text
        )
        self.log.info("Summary: {s}", s=summary)
```

## Configuration

The `llm:` block goes at the top level of `config.yml`. When it is absent,
`self.llm.complete()` and `self.llm.extract()` raise `LlmError` immediately
without making any network call.

| Key        | Required?             | Description                                          |
| ---------- | --------------------- | ---------------------------------------------------- |
| `provider` | Yes                   | One of `anthropic`, `openai`, `ollama`               |
| `model`    | Yes                   | Model name as accepted by the provider API           |
| `api_key`  | Yes (except `ollama`) | API key — plain string or `{secret: <vault-key>}`    |
| `base_url` | No                    | Override the provider base URL (required for Ollama) |

### Anthropic

```yaml
llm:
  provider: anthropic
  model: claude-haiku-4-5          # or claude-opus-4-8, claude-sonnet-4-6, …
  api_key: { secret: anthropic_api_key }
```

Uses the Anthropic Messages API (`POST /v1/messages`). The `system` parameter
in `complete()` maps to the top-level `system` field in the request body.

### OpenAI

```yaml
llm:
  provider: openai
  model: gpt-4o-mini
  api_key: { secret: openai_api_key }
```

Uses the OpenAI Chat Completions API (`POST /v1/chat/completions`). The
`system` parameter is sent as a `{"role": "system"}` message prepended to the
conversation.

### Ollama (local)

```yaml
llm:
  provider: ollama
  model: llama3.2
  base_url: http://localhost:11434   # default if omitted
```

Ollama exposes an OpenAI-compatible API. No `api_key` is needed. Point
`base_url` at your Ollama instance.

## `complete()` — Single-turn prompt

```python
text = await self.llm.complete(prompt)
text = await self.llm.complete(prompt, system="You are a terse assistant.")
text = await self.llm.complete(prompt, max_tokens=2048)
```

| Parameter    | Default | Description                           |
| ------------ | ------- | ------------------------------------- |
| `prompt`     | —       | The user message to send to the model |
| `system`     | `None`  | Optional system prompt                |
| `max_tokens` | `1024`  | Maximum tokens in the model's reply   |

Returns the model's response as a plain string (whitespace-stripped). Raises
`LlmError` on HTTP error or unexpected provider response.

## `extract()` — Structured extraction

```python
from dataclasses import dataclass
from serde import deserialize

@deserialize
@dataclass
class Invoice:
    vendor: str
    total: float
    currency: str

invoice = await self.llm.extract(raw_email_body, into=Invoice)
self.log.info("Vendor: {v}", v=invoice.vendor)
```

The method builds a JSON schema hint from the dataclass fields and instructs
the model to output a JSON object. The response is parsed by pyserde's
`from_dict`. Both JSON parse failures and pyserde deserialization errors raise
`LlmError`.

| Parameter      | Default | Description                                             |
| -------------- | ------- | ------------------------------------------------------- |
| `text`         | —       | Source text to extract information from                 |
| `into`         | —       | A `@deserialize` pyserde dataclass type to populate     |
| `instructions` | `None`  | Extra guidance appended to the extraction system prompt |
| `max_tokens`   | `1024`  | Maximum tokens in the model's JSON reply                |

### Dataclass requirements

The `into` class must be decorated with `@deserialize` from pyserde. Scalar
field types (`str`, `int`, `float`, `bool`) and `Optional` variants are
reflected into the schema hint. Nested or collection types are supported by
pyserde at parse time but are not included in the schema hint — add
`instructions` to guide the model for complex types.

## Secrets and hot-reload

`api_key` can be a plain string or the `{secret: <vault-key>}` mapping form.
The mapping form is coerced into a `SecretRef` at engine startup. The actual
key value is resolved on every call, so vault hot-reload rotates credentials
without restarting apps.

```yaml
# In config.yml
llm:
  provider: openai
  model: gpt-4o-mini
  api_key: { secret: openai_api_key }

# In secrets.yml
openai_api_key: sk-…
```

## Error handling

All failures raise `LlmError`:

```python
from domovoy.plugins.llm import LlmError

try:
    result = await self.llm.complete(prompt)
except LlmError as exc:
    self.log.error("LLM call failed ({provider}): {err}", provider=exc.provider, err=exc)
```

`LlmError.provider` is one of `anthropic`, `openai`, `ollama`, or `<none>`
(when the LLM is not configured). Credential values are never included in error
messages or tracebacks.

Exceptions in app callbacks (including `LlmError`) are caught by the framework
and logged — they do not crash the app or affect other apps.

## Scope

`self.llm` provides `complete` and `extract` only. There is no built-in
conversation memory, streaming, agent loop, or tool-call integration. These
can be built on top using `complete` in application code.
