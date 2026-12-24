"""Prometheus metrics, in the text exposition format (template-python decision 0007, record 0015).

``api.create_app`` builds the app's ``Registry`` (``app.state.metrics``) with
``qbt_rules_build_info``, and a ``Metrics`` on the same registry with qbt-rules' own metrics:

- state gauges, set from the queue, the worker and the schedule on every scrape (``scrape``):
  ``qbt_rules_queue_depth``, ``qbt_rules_jobs_total``, ``qbt_rules_worker_running``,
  ``qbt_rules_worker_last_job_completed_timestamp_seconds`` and ``qbt_rules_scheduler_entries``;
- event counters and histograms: ``qbt_rules_actions_executed_total`` (engine.py, in the worker
  thread), ``qbt_rules_job_duration_seconds`` (worker.py), ``qbt_rules_scheduler_fires_total``
  (scheduler.py, in the scheduler thread), and ``qbt_rules_http_requests_total`` with
  ``qbt_rules_http_request_duration_seconds`` (api.HttpMetrics, on the event loop).

The names and label sets are prometheus_client's from 0.10.x, so dashboards and alerts keep working.
Labels are in prometheus_client's multiprocess order (sorted by name), so even the sample lines
read the same. A label takes its values from a set declared up front: the action types
(schema.ACTION_TYPES), the HTTP methods and status codes, and the app's route names (declared by
create_app). An event with a value outside its set (an unknown action type, an unusual HTTP
method) isn't counted; an undeclared route name counts as ``unknown``.

**The mechanism** (``Label``, ``Counter``, ``Gauge``, ``Histogram``, ``Registry``) is this
module's own (record 0015 removed interpose, whose metrics 0.11.6 and before used; record 0004:
no prometheus_client). It writes the same text, so the goldens pin it unchanged.

**Threads.** The metric classes aren't locked, and three threads change these: the worker, the
scheduler and the event loop, while a scrape renders in the threadpool. Every change and every
render here holds the one ``LOCK``, so a scrape never iterates a dict another thread is growing;
each holds it for microseconds, never across I/O.

**Recording.** engine.py, worker.py and scheduler.py call the module-level ``record_*`` functions,
which go to the ``Metrics`` the last ``create_app`` activated (``activate``): one app per process in
production. They are no-ops while metrics are off.
"""

from __future__ import annotations

import bisect
import math
import re
import threading
from collections.abc import Iterable, Iterator, Mapping, Sequence
from datetime import datetime
from typing import TypeVar

__all__ = [
    "CONTENT_TYPE",
    "LOCK",
    "Counter",
    "Gauge",
    "Histogram",
    "Label",
    "Metric",
    "Metrics",
    "Registry",
    "activate",
    "active",
    "build_registry",
    "record_action_executed",
    "record_job_duration",
    "record_scheduler_fire",
]

# -- the mechanism: label sets, counters, gauges, histograms and their text ----------------------

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

LabelValues = tuple[str, ...]

_METRIC_NAME = re.compile(r"[a-zA-Z_:][a-zA-Z0-9_:]*")
_LABEL_NAME = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")


def _escape_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _escape_help(text: str) -> str:
    return text.replace("\\", "\\\\").replace("\n", "\\n")


def _number(value: float) -> str:
    """A sample value as Prometheus reads it: integers without a point, NaN and +-Inf spelled."""
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    return str(int(value)) if value == int(value) else repr(float(value))


def _sample(name: str, labels: Sequence[str], values: Sequence[str], value: float) -> str:
    if labels:
        pairs = ",".join(f'{k}="{_escape_value(v)}"' for k, v in zip(labels, values, strict=True))
        name = f"{name}{{{pairs}}}"
    return f"{name} {_number(value)}"


class Label:
    """A label name and the only values it may take, so the series count is fixed by the code
    and its configuration, never by traffic. ``declare`` adds values; none is ever removed."""

    __slots__ = ("_values", "name")

    def __init__(self, name: str, values: Iterable[str] = ()) -> None:
        if not _LABEL_NAME.fullmatch(name) or name.startswith("__"):
            raise ValueError(f"label name {name!r} must match [a-zA-Z_][a-zA-Z0-9_]*, not __*")
        if isinstance(values, str):
            # A bare str is an iterable of characters: Label("kind", "ca") would allow "c", "a".
            raise TypeError(f"label {name!r}: values must be an iterable of str, not a str")
        self.name = name
        self._values: set[str] = set()
        self.declare(*values)

    def declare(self, *values: str) -> None:
        """Allow these values from now on."""
        for value in values:
            # Checked here, at startup, not at the first request or scrape that uses it
            if not isinstance(value, str):
                raise TypeError(f"label {self.name!r}: values must be str")
        self._values.update(values)

    def __contains__(self, value: object) -> bool:
        return value in self._values


class Metric:
    """What every metric has: a name, help text, a type (``kind``) and its labels."""

    def __init__(self, name: str, help: str, kind: str, labels: Sequence[Label] = ()) -> None:
        if not _METRIC_NAME.fullmatch(name):
            raise ValueError(f"metric name {name!r} must match [a-zA-Z_:][a-zA-Z0-9_:]*")
        self.name = name
        self.help = help
        self.kind = kind
        self.labels = tuple(labels)
        if not all(isinstance(label, Label) for label in self.labels):
            raise TypeError(f"metric {name!r}: labels must be Label objects")
        if len(set(self.label_names)) != len(self.labels):
            raise ValueError(f"metric {name!r}: a label name appears twice")
        self.values: dict[LabelValues, float] = {}

    @property
    def label_names(self) -> tuple[str, ...]:
        return tuple(label.name for label in self.labels)

    @property
    def series_names(self) -> frozenset[str]:
        """Every sample name this metric writes."""
        return frozenset({self.name})

    def _check(self, values: Sequence[str]) -> LabelValues:
        """The label values, if they fit this metric's labels and their declared sets. The value
        isn't in the message: it's the kind that shouldn't be there at all."""
        if len(values) != len(self.labels):
            raise ValueError(
                f"metric {self.name!r}: {len(values)} label values for {len(self.labels)} labels"
            )
        for label, value in zip(self.labels, values, strict=True):
            if value not in label:
                raise ValueError(
                    f"metric {self.name!r}: label {label.name!r} got a value outside its "
                    "declared set"
                )
        return tuple(values)

    def _header(self) -> list[str]:
        return [f"# HELP {self.name} {_escape_help(self.help)}", f"# TYPE {self.name} {self.kind}"]

    def render(self) -> list[str]:
        """HELP and TYPE, even with no sample, then one line per label set, sorted."""
        lines = self._header()
        for values, value in sorted(self.values.items()):
            lines.append(_sample(self.name, self.label_names, values, value))
        return lines


class Counter(Metric):
    """A value that only goes up."""

    def __init__(self, name: str, help: str, labels: Sequence[Label] = ()) -> None:
        super().__init__(name, help, "counter", labels)

    def inc(self, *values: str, amount: float = 1.0) -> None:
        # NaN and +Inf would poison the series until the process restarts.
        if not (math.isfinite(amount) and amount >= 0):
            raise ValueError(f"counter {self.name!r}: amount must be finite and zero or more")
        key = self._check(values)
        self.values[key] = self.values.get(key, 0.0) + amount


class Gauge(Metric):
    """A value that goes up and down."""

    def __init__(self, name: str, help: str, labels: Sequence[Label] = ()) -> None:
        super().__init__(name, help, "gauge", labels)

    def set(self, value: float, *values: str) -> None:
        self.values[self._check(values)] = value


class Histogram(Metric):
    """A classic histogram: cumulative buckets (``le`` inclusive), a sum and a count, per label
    set."""

    def __init__(
        self, name: str, help: str, buckets: Sequence[float], labels: Sequence[Label] = ()
    ) -> None:
        super().__init__(name, help, "histogram", labels)
        if "le" in self.label_names:
            raise ValueError(f"histogram {name!r}: 'le' is reserved for the buckets")
        bounds = sorted(float(b) for b in buckets)
        if (
            not bounds
            or not all(math.isfinite(b) for b in bounds)
            or len(set(bounds)) != len(bounds)
        ):
            raise ValueError(f"histogram {name!r}: buckets must be finite, distinct, at least one")
        self.buckets = tuple(bounds)
        # Per label set: a count per bucket (the last is +Inf; not cumulative), and the sum.
        self.series: dict[LabelValues, tuple[list[int], list[float]]] = {}

    @property
    def series_names(self) -> frozenset[str]:
        return frozenset({self.name, *(f"{self.name}{s}" for s in ("_bucket", "_sum", "_count"))})

    def observe(self, value: float, *values: str) -> None:
        if math.isnan(value):
            raise ValueError(f"histogram {self.name!r}: can't observe NaN")
        key = self._check(values)
        counts, total = self.series.setdefault(key, ([0] * (len(self.buckets) + 1), [0.0]))
        counts[bisect.bisect_left(self.buckets, value)] += 1
        total[0] += value

    def render(self) -> list[str]:
        lines = self._header()
        names = self.label_names
        with_le = (*names, "le")
        bounds = [*(repr(b) for b in self.buckets), "+Inf"]
        for values, (counts, total) in sorted(self.series.items()):
            running = 0
            for bound, count in zip(bounds, counts, strict=True):
                running += count
                lines.append(_sample(f"{self.name}_bucket", with_le, (*values, bound), running))
            lines.append(_sample(f"{self.name}_sum", names, values, total[0]))
            lines.append(_sample(f"{self.name}_count", names, values, running))
        return lines


M = TypeVar("M", bound=Metric)


class Registry:
    """The metrics one endpoint exports, rendered in registration order."""

    def __init__(self) -> None:
        self._metrics: dict[str, Metric] = {}

    def register(self, metric: M) -> M:
        if metric.name in self._metrics:
            raise ValueError(f"metric {metric.name!r} is registered twice")
        # A histogram writes foo_bucket, foo_sum and foo_count: a counter called foo_count next
        # to it would make two families share a sample name, and the scrape would fail.
        for other in self._metrics.values():
            if other.series_names & metric.series_names:
                raise ValueError(
                    f"metric {metric.name!r} clashes with the samples of {other.name!r}"
                )
        self._metrics[metric.name] = metric
        return metric

    def __iter__(self) -> Iterator[Metric]:
        return iter(self._metrics.values())

    def render(self) -> str:
        """The text exposition of every metric, ending in a newline ("" when empty)."""
        lines = [line for metric in self for line in metric.render()]
        return "\n".join(lines) + "\n" if lines else ""


# -- qbt-rules' metrics -------------------------------------------------------------------------

LOCK = threading.Lock()

# prometheus_client's default buckets, which both histograms used in 0.10.x
DEFAULT_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75, 1.0, 2.5, 5.0, 7.5, 10.0)
RESULTS = ("success", "failure")
JOB_STATUSES = ("pending", "processing", "completed", "failed", "cancelled")
HTTP_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT")
HTTP_STATUSES = tuple(str(code) for code in range(100, 600))
# Route names that aren't a route function's own (api.endpoint_name)
EXTRA_ENDPOINTS = ("static", "unknown", "login")

_active: Metrics | None = None


def build_registry(version: str) -> Registry:
    """The app's registry, with the template's ``qbt_rules_build_info{version} 1``."""
    registry = Registry()
    registry.register(
        Gauge(
            "qbt_rules_build_info", "The running version: always 1", [Label("version", [version])]
        )
    ).set(1, version)
    return registry


class Metrics:
    """qbt-rules' metrics, registered on ``registry`` (decision 0007's hook)."""

    def __init__(self, registry: Registry) -> None:
        # Here, not at the top: schema.py imports engine.py, which imports this module
        from qbt_rules.schema import ACTION_TYPES

        self.registry = registry
        self._action_type = Label("action_type", ACTION_TYPES)
        self._backend = Label("backend")
        self._endpoint = Label("endpoint", EXTRA_ENDPOINTS)
        method = Label("method", HTTP_METHODS)
        result = Label("result", RESULTS)

        # State gauges: set by scrape()
        self.queue_depth = registry.register(
            Gauge("qbt_rules_queue_depth", "Current pending queue depth", [self._backend])
        )
        self.jobs = registry.register(
            Gauge("qbt_rules_jobs_total", "Total jobs by status", [Label("status", JOB_STATUSES)])
        )
        self.worker_running = registry.register(
            Gauge("qbt_rules_worker_running", "Worker thread running (1) or not (0)")
        )
        self.last_job_completed = registry.register(
            Gauge(
                "qbt_rules_worker_last_job_completed_timestamp_seconds",
                "Unix timestamp of the last job the worker completed",
            )
        )
        self.scheduler_entries = registry.register(
            Gauge("qbt_rules_scheduler_entries", "Number of configured schedule entries")
        )

        # Events
        self.actions_executed = registry.register(
            Counter(
                "qbt_rules_actions_executed_total",
                "Total actions executed by the rules engine (excludes dry-run and idempotent "
                "skips)",
                [self._action_type, result],
            )
        )
        self.job_duration = registry.register(
            Histogram(
                "qbt_rules_job_duration_seconds",
                "Job execution duration in seconds",
                DEFAULT_BUCKETS,
            )
        )
        self.scheduler_fires = registry.register(
            Counter(
                "qbt_rules_scheduler_fires_total", "Total internal cron scheduler fires", [result]
            )
        )
        self.http_requests = registry.register(
            Counter(
                "qbt_rules_http_requests_total",
                "Total HTTP requests",
                [self._endpoint, method, Label("status", HTTP_STATUSES)],
            )
        )
        self.http_duration = registry.register(
            Histogram(
                "qbt_rules_http_request_duration_seconds",
                "HTTP request duration in seconds",
                DEFAULT_BUCKETS,
                [self._endpoint, method],
            )
        )

    # -- declared before the app serves (create_app), so never while a scrape runs ---------------

    def declare_endpoints(self, names: Iterable[str]) -> None:
        self._endpoint.declare(*names)

    def declare_backend(self, name: str) -> None:
        self._backend.declare(name)

    # -- events --------------------------------------------------------------------------------

    def action_executed(self, action_type: str, success: bool) -> None:
        if action_type in self._action_type:
            with LOCK:
                self.actions_executed.inc(action_type, _result(success))

    def job_finished(self, seconds: float) -> None:
        with LOCK:
            self.job_duration.observe(seconds)

    def scheduler_fired(self, success: bool) -> None:
        with LOCK:
            self.scheduler_fires.inc(_result(success))

    def http_request(self, method: str, endpoint: str, status: int, seconds: float) -> None:
        if method not in HTTP_METHODS:
            return
        if endpoint not in self._endpoint:
            endpoint = "unknown"
        code = str(status) if 100 <= status < 600 else "500"
        with LOCK:
            self.http_requests.inc(endpoint, method, code)
            self.http_duration.observe(seconds, endpoint, method)

    # -- the scrape ----------------------------------------------------------------------------

    def scrape(
        self,
        queue_backend: str,
        queue_depth: int,
        job_counts: Mapping[str, int],
        worker_running: bool,
        worker_last_job_completed: str | None,
        schedule_entry_count: int,
    ) -> str:
        """Set the state gauges from values read just before (outside the lock), then render
        the whole registry in Prometheus text exposition format."""
        last_completed = _iso_to_unix_timestamp(worker_last_job_completed)
        with LOCK:
            if queue_backend in self._backend:
                self.queue_depth.set(queue_depth, queue_backend)
            for status in JOB_STATUSES:
                self.jobs.set(job_counts.get(status, 0), status)
            self.worker_running.set(1 if worker_running else 0)
            if last_completed is None:
                self.last_job_completed.values.pop((), None)
            else:
                self.last_job_completed.set(last_completed)
            self.scheduler_entries.set(schedule_entry_count)
            return self.registry.render()


def _result(success: bool) -> str:
    return "success" if success else "failure"


def _iso_to_unix_timestamp(iso_string: str | None) -> float | None:
    """Parse an ISO 8601 timestamp (Worker.get_status()'s) to Unix seconds."""
    if not iso_string:
        return None
    try:
        return datetime.fromisoformat(iso_string).timestamp()
    except ValueError:
        return None


# -- the module-level recorders engine.py, worker.py and scheduler.py call ----------------------


def activate(metrics: Metrics | None) -> None:
    """Send the ``record_*`` calls to ``metrics`` (None: metrics are off, they're no-ops)."""
    global _active
    _active = metrics


def active() -> Metrics | None:
    return _active


def record_action_executed(action_type: str, success: bool) -> None:
    """One action the engine ran (not a dry run or an idempotent skip)."""
    if _active is not None:
        _active.action_executed(action_type, success)


def record_job_duration(seconds: float) -> None:
    """One finished job's run time, completed or failed."""
    if _active is not None:
        _active.job_finished(seconds)


def record_scheduler_fire(success: bool) -> None:
    """One scheduler fire: the job was queued, or queueing it failed."""
    if _active is not None:
        _active.scheduler_fired(success)
