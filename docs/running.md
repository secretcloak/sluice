# Running the shared service

## On one machine

This starts Sluice, PostgreSQL and Prometheus. It uses the practice tools with fake data until you
mount your own configuration.

```
for name in POSTGRES_PASSWORD SLUICE_SECRET SLUICE_METRICS_KEY; do
  echo "$name=$(openssl rand -hex 24)"
done > .env
docker compose up -d --wait
docker compose exec sluice sluice person add dana    # the key opens http://127.0.0.1:8321
docker compose exec sluice sluice agent add helper   # the key for the app that hosts an agent
```

To protect your own tools, mount `sluice.yaml` and `sluice.lock` into `/etc/sluice`. Tool servers
that need another language, such as Node.js, need an image of their own that starts with
`FROM` this one, or run elsewhere and are reached with `url`.

## In the cloud

`render.yaml` describes a small deployment on Render. Any platform that runs a container and has
PostgreSQL will do. Keep to these rules:

- Render wants a payment method on the account before it starts anything, even on the free plan.
- Put TLS in front. Render does that itself.
- Use `/livez` to decide about restarts. `/healthz` also fails when the database is away, and a
  restart would only make Sluice forget what the open sessions have read.
- With more than one copy, send each session to the same one. See
  [many agents](../README.md#many-agents).
- Keep `SLUICE_SECRET` the same on all copies. Changing it ends every session.

## When something is down

| What is gone | What happens |
| --- | --- |
| The database | Every call is refused after 5 seconds. Sessions stay in memory, so nothing is forgotten, and held calls are still held when it returns |
| A tool server | Its tools report an error and the others work on. Sluice reconnects by itself. A tool that is different afterwards is blocked |
| Sluice itself | Agents cannot reach any tool. After a restart, every action in an older session needs a person |
| The dashboard | It is part of Sluice. Calls can also be approved with `sluice approve` |

Sluice never lets a call through because it could not check it.

## Monitoring

`/metrics` speaks the Prometheus format. It is off until `SLUICE_METRICS_KEY` is set, and then
needs that key as a bearer token.

| Metric | Meaning |
| --- | --- |
| `sluice_events_total{event}` | Calls that were `allowed`, `held` or `blocked`, and other log entries |
| `sluice_unchecked_calls_total` | Calls refused because they could not be checked |
| `sluice_check_seconds` | Time to decide about a call and to log it |
| `sluice_requests_waiting` | Calls that wait for a person now |
| `sluice_database_up`, `sluice_tool_server_up{server}` | 1 if it answers |

[`deploy/alerts.yml`](../deploy/alerts.yml) has alerts for outages, for calls that nobody answers,
and for many blocked calls in a short time, which can mean that somebody is attacking an agent.
The compose file loads them into Prometheus at http://127.0.0.1:9090/alerts. It does not send
them anywhere yet; that needs an Alertmanager with your own address.
