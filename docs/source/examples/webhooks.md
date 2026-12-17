# Webhook Example

This runnable example accepts an authenticated plain-text webhook and mirrors
the last payload into a ServEnt sensor. It demonstrates:

- `listen_webhook`
- `PlainTextBody`
- per-path bearer-token auth
- returning a JSON-compatible response

Run it directly:

```bash
domovoy run-app examples/webhook_ingester_apps.py
```

Or copy it into your app path:

```bash
domovoy new-app --from-example webhook_ingester
```

```{literalinclude} ../../../examples/webhook_ingester_apps.py
:language: python
```

Send a test request after configuring the `example_alert_webhook_token` secret:

```bash
curl -X POST http://localhost:8081/apps/webhook_ingester/alerts \
  -H "Authorization: Bearer YOUR_TOKEN" \
  -H "Content-Type: text/plain" \
  --data "garage opened"
```
