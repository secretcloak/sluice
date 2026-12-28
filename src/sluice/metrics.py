"""What Sluice reports about itself, in the format that Prometheus reads."""

from __future__ import annotations

import hmac
from collections.abc import Iterator
from typing import Any

from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.exposition import CONTENT_TYPE_LATEST

from .database import Database, SessionLog
from .gateway import Tools

_EVENTS = ("allowed", "held", "blocked", "result", "told", "heard")


class Metrics:
    def __init__(self, tools: Tools, database: Database) -> None:
        self._tools, self._database = tools, database
        self._registry = CollectorRegistry()
        self._events = Counter(
            "sluice_events", "Entries written to the logs", ["event"], registry=self._registry
        )
        for event in _EVENTS:
            self._events.labels(event)  # shows up as 0 before it first happens
        self._unchecked = Counter(
            "sluice_unchecked_calls",
            "Calls that were refused because they could not be checked",
            registry=self._registry,
        )
        self._seconds = Histogram(
            "sluice_check_seconds",
            "Time to decide about a call and to log it",
            buckets=(0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 1, 5),
            registry=self._registry,
        )
        self._registry.register(self)

    def log(self, log: SessionLog) -> CountingLog:
        return CountingLog(log, self._events)

    def checked(self, seconds: float, failed: bool) -> None:
        self._seconds.observe(seconds)
        if failed:
            self._unchecked.inc()

    def collect(self) -> Iterator[GaugeMetricFamily]:
        """Looked up at the moment that somebody asks."""
        servers = GaugeMetricFamily(
            "sluice_tool_server_up", "1 if Sluice is connected to the server", labels=["server"]
        )
        for name, up in self._tools.connected().items():
            servers.add_metric([name], up)
        yield servers
        try:
            waiting = self._database.count_waiting()
        except Exception:
            yield GaugeMetricFamily("sluice_database_up", "1 if the database answers", value=0)
            return
        yield GaugeMetricFamily("sluice_database_up", "1 if the database answers", value=1)
        yield GaugeMetricFamily("sluice_requests_waiting", "Calls that wait for a person", waiting)

    def page(self) -> tuple[bytes, str]:
        return generate_latest(self._registry), CONTENT_TYPE_LATEST


class CountingLog:
    def __init__(self, log: SessionLog, events: Counter) -> None:
        self._log, self._events = log, events

    def write(self, event: str, **fields: Any) -> None:
        self._log.write(event, **fields)
        self._events.labels(event).inc()


def same(given: str, expected: str) -> bool:
    return hmac.compare_digest(given.encode(), expected.encode())
