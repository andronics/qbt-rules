"""metrics.py: qbt-rules' metrics, and the in-repo Prometheus text mechanism (record 0015).

/metrics through the app (auth, content type, the route's 404 when off) is tests/unit/test_web.py's;
the exact exposition is pinned by tests/golden (metrics_200, metrics_200_events).
"""

import threading

import pytest

from qbt_rules import metrics
from qbt_rules.schema import ACTION_TYPES

STATE = {
    "queue_backend": "SQLiteQueue",
    "queue_depth": 3,
    "job_counts": {"pending": 3, "completed": 7, "failed": 1},
    "worker_running": True,
    "worker_last_job_completed": "2026-11-03T12:00:00+00:00",
    "schedule_entry_count": 2,
}


@pytest.fixture
def recorder() -> metrics.Metrics:
    found = metrics.Metrics(metrics.build_registry("1.2.3"))
    found.declare_backend("SQLiteQueue")
    found.declare_endpoints(["list_jobs"])
    return found


def scrape(recorder: metrics.Metrics, **changes: object) -> str:
    return recorder.scrape(**{**STATE, **changes})  # type: ignore[arg-type]


def lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if not line.startswith("#")]


def test_build_info() -> None:
    assert metrics.build_registry("1.2.3").render() == (
        "# HELP qbt_rules_build_info The running version: always 1\n"
        "# TYPE qbt_rules_build_info gauge\n"
        'qbt_rules_build_info{version="1.2.3"} 1\n'
    )


def test_the_metric_names_and_types_of_0_10(recorder: metrics.Metrics) -> None:
    """The names and label sets prometheus_client exported in 0.10.x, kept for dashboards."""
    found = {m.name: (m.kind, m.label_names) for m in recorder.registry}
    assert found == {
        "qbt_rules_build_info": ("gauge", ("version",)),
        "qbt_rules_queue_depth": ("gauge", ("backend",)),
        "qbt_rules_jobs_total": ("gauge", ("status",)),
        "qbt_rules_worker_running": ("gauge", ()),
        "qbt_rules_worker_last_job_completed_timestamp_seconds": ("gauge", ()),
        "qbt_rules_scheduler_entries": ("gauge", ()),
        "qbt_rules_actions_executed_total": ("counter", ("action_type", "result")),
        "qbt_rules_job_duration_seconds": ("histogram", ()),
        "qbt_rules_scheduler_fires_total": ("counter", ("result",)),
        "qbt_rules_http_requests_total": ("counter", ("endpoint", "method", "status")),
        "qbt_rules_http_request_duration_seconds": ("histogram", ("endpoint", "method")),
    }


class TestStateGauges:
    def test_values(self, recorder: metrics.Metrics) -> None:
        samples = lines(scrape(recorder))
        assert 'qbt_rules_queue_depth{backend="SQLiteQueue"} 3' in samples
        assert 'qbt_rules_jobs_total{status="completed"} 7' in samples
        assert 'qbt_rules_jobs_total{status="processing"} 0' in samples  # missing: 0
        assert "qbt_rules_worker_running 1" in samples
        assert "qbt_rules_worker_last_job_completed_timestamp_seconds 1793707200" in samples
        assert "qbt_rules_scheduler_entries 2" in samples

    def test_every_job_status(self, recorder: metrics.Metrics) -> None:
        statuses = [s for s in lines(scrape(recorder)) if s.startswith("qbt_rules_jobs_total")]
        assert len(statuses) == len(metrics.JOB_STATUSES)

    def test_worker_stopped(self, recorder: metrics.Metrics) -> None:
        assert "qbt_rules_worker_running 0" in lines(scrape(recorder, worker_running=False))

    @pytest.mark.parametrize("last", [None, "", "not a timestamp"])
    def test_no_last_job_no_sample(self, recorder: metrics.Metrics, last: str | None) -> None:
        scrape(recorder)  # a value from an earlier scrape doesn't linger
        text = scrape(recorder, worker_last_job_completed=last)
        # a metric's HELP and TYPE are written even with no sample
        assert not any(s.startswith("qbt_rules_worker_last_job") for s in lines(text))

    def test_an_undeclared_backend_is_left_out(self, recorder: metrics.Metrics) -> None:
        assert "qbt_rules_queue_depth{" not in scrape(recorder, queue_backend="Other")


class TestEvents:
    def test_off_until_activated(self, recorder: metrics.Metrics) -> None:
        metrics.record_action_executed("stop", True)
        metrics.record_job_duration(1.0)
        metrics.record_scheduler_fire(True)
        assert "qbt_rules_actions_executed_total{" not in recorder.registry.render()

    def test_recorded_once_active(self, recorder: metrics.Metrics) -> None:
        metrics.activate(recorder)
        metrics.record_action_executed("stop", True)
        metrics.record_action_executed("stop", False)
        metrics.record_action_executed("stop", False)
        metrics.record_job_duration(0.3)
        metrics.record_scheduler_fire(True)
        metrics.record_scheduler_fire(False)
        samples = lines(recorder.registry.render())
        assert 'qbt_rules_actions_executed_total{action_type="stop",result="success"} 1' in samples
        assert 'qbt_rules_actions_executed_total{action_type="stop",result="failure"} 2' in samples
        assert 'qbt_rules_job_duration_seconds_bucket{le="0.25"} 0' in samples
        assert 'qbt_rules_job_duration_seconds_bucket{le="0.5"} 1' in samples
        assert 'qbt_rules_job_duration_seconds_bucket{le="+Inf"} 1' in samples
        assert "qbt_rules_job_duration_seconds_count 1" in samples
        assert 'qbt_rules_scheduler_fires_total{result="success"} 1' in samples
        assert 'qbt_rules_scheduler_fires_total{result="failure"} 1' in samples

    def test_an_unknown_action_type_is_not_counted(self, recorder: metrics.Metrics) -> None:
        recorder.action_executed("no_such_action", True)  # never raises into the engine
        assert "qbt_rules_actions_executed_total{" not in recorder.registry.render()

    def test_http_request(self, recorder: metrics.Metrics) -> None:
        recorder.http_request("GET", "list_jobs", 200, 0.02)
        recorder.http_request("GET", "not_a_route", 404, 0.01)  # counted as unknown
        recorder.http_request("BREW", "list_jobs", 418, 0.01)  # an unusual method: not counted
        samples = lines(recorder.registry.render())
        assert (
            'qbt_rules_http_requests_total{endpoint="list_jobs",method="GET",status="200"} 1'
            in samples
        )
        assert (
            'qbt_rules_http_requests_total{endpoint="unknown",method="GET",status="404"} 1'
            in samples
        )
        assert not any('method="BREW"' in s for s in samples)
        assert (
            'qbt_rules_http_request_duration_seconds_count{endpoint="list_jobs",method="GET"} 1'
            in samples
        )


def test_threads_change_metrics_while_scrapes_render(recorder: metrics.Metrics) -> None:
    """The worker, scheduler and event loop record while a scrape renders (metrics.LOCK):
    no 'dictionary changed size during iteration', and nothing lost."""
    metrics.activate(recorder)
    actions = list(ACTION_TYPES)
    statuses = [str(code) for code in range(200, 600)]
    errors: list[BaseException] = []
    rounds = 400

    def worker() -> None:
        for i in range(rounds):
            metrics.record_action_executed(actions[i % len(actions)], i % 2 == 0)
            metrics.record_job_duration(i / 100)

    def loop() -> None:
        for i in range(rounds):
            recorder.http_request("GET", "list_jobs", int(statuses[i % len(statuses)]), 0.001)

    def scraper() -> None:
        try:
            for _ in range(50):
                scrape(recorder)
        except BaseException as e:  # pragma: no cover - the failure being tested for
            errors.append(e)

    threads = [threading.Thread(target=t) for t in (worker, loop, scraper, scraper)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    samples = lines(recorder.registry.render())
    assert f"qbt_rules_job_duration_seconds_count {rounds}" in samples
    total = sum(
        float(s.rsplit(" ", 1)[1])
        for s in samples
        if s.startswith("qbt_rules_http_requests_total{")
    )
    assert total == rounds


def test_registry_is_per_app() -> None:
    """Two apps (two tests) never share counts: no process-global registry."""
    a, b = metrics.Metrics(metrics.Registry()), metrics.Metrics(metrics.Registry())
    a.scheduler_fired(True)
    assert "qbt_rules_scheduler_fires_total{" not in b.registry.render()


# -- the mechanism (record 0015: in-repo, the text 0.11.6 wrote) ------------------------------


def test_the_whole_exposition_of_a_fresh_app() -> None:
    """Every name, HELP, TYPE and label as 0.11 exported them, in registration order."""
    recorder = metrics.Metrics(metrics.build_registry("1.2.3"))
    recorder.declare_backend("SQLiteQueue")
    recorder.job_finished(0.3)
    recorder.http_request("GET", "unknown", 200, 2.0)
    text = recorder.scrape(**{**STATE, "worker_last_job_completed": None})  # type: ignore[arg-type]
    buckets = ["0.005", "0.01", "0.025", "0.05", "0.075", "0.1", "0.25", "0.5", "0.75", "1.0"]
    buckets += ["2.5", "5.0", "7.5", "10.0", "+Inf"]
    job = [0] * 7 + [1] * 8
    http = [0] * 10 + [1] * 5
    expected = [
        "# HELP qbt_rules_build_info The running version: always 1",
        "# TYPE qbt_rules_build_info gauge",
        'qbt_rules_build_info{version="1.2.3"} 1',
        "# HELP qbt_rules_queue_depth Current pending queue depth",
        "# TYPE qbt_rules_queue_depth gauge",
        'qbt_rules_queue_depth{backend="SQLiteQueue"} 3',
        "# HELP qbt_rules_jobs_total Total jobs by status",
        "# TYPE qbt_rules_jobs_total gauge",
        'qbt_rules_jobs_total{status="cancelled"} 0',
        'qbt_rules_jobs_total{status="completed"} 7',
        'qbt_rules_jobs_total{status="failed"} 1',
        'qbt_rules_jobs_total{status="pending"} 3',
        'qbt_rules_jobs_total{status="processing"} 0',
        "# HELP qbt_rules_worker_running Worker thread running (1) or not (0)",
        "# TYPE qbt_rules_worker_running gauge",
        "qbt_rules_worker_running 1",
        "# HELP qbt_rules_worker_last_job_completed_timestamp_seconds Unix timestamp of the "
        "last job the worker completed",
        "# TYPE qbt_rules_worker_last_job_completed_timestamp_seconds gauge",
        "# HELP qbt_rules_scheduler_entries Number of configured schedule entries",
        "# TYPE qbt_rules_scheduler_entries gauge",
        "qbt_rules_scheduler_entries 2",
        "# HELP qbt_rules_actions_executed_total Total actions executed by the rules engine "
        "(excludes dry-run and idempotent skips)",
        "# TYPE qbt_rules_actions_executed_total counter",
        "# HELP qbt_rules_job_duration_seconds Job execution duration in seconds",
        "# TYPE qbt_rules_job_duration_seconds histogram",
        *(
            f'qbt_rules_job_duration_seconds_bucket{{le="{b}"}} {n}'
            for b, n in zip(buckets, job, strict=True)
        ),
        "qbt_rules_job_duration_seconds_sum 0.3",
        "qbt_rules_job_duration_seconds_count 1",
        "# HELP qbt_rules_scheduler_fires_total Total internal cron scheduler fires",
        "# TYPE qbt_rules_scheduler_fires_total counter",
        "# HELP qbt_rules_http_requests_total Total HTTP requests",
        "# TYPE qbt_rules_http_requests_total counter",
        'qbt_rules_http_requests_total{endpoint="unknown",method="GET",status="200"} 1',
        "# HELP qbt_rules_http_request_duration_seconds HTTP request duration in seconds",
        "# TYPE qbt_rules_http_request_duration_seconds histogram",
        *(
            f'qbt_rules_http_request_duration_seconds_bucket{{endpoint="unknown",method="GET",'
            f'le="{b}"}} {n}'
            for b, n in zip(buckets, http, strict=True)
        ),
        'qbt_rules_http_request_duration_seconds_sum{endpoint="unknown",method="GET"} 2',
        'qbt_rules_http_request_duration_seconds_count{endpoint="unknown",method="GET"} 1',
    ]
    assert text == "\n".join(expected) + "\n"


def test_label_values_and_help_are_escaped() -> None:
    registry = metrics.Registry()
    gauge = registry.register(
        metrics.Gauge("g", 'back\\slash\nnewline "q"', [metrics.Label("v", ['a"b\\c\nd'])])
    )
    gauge.set(1.5, 'a"b\\c\nd')
    assert registry.render() == (
        '# HELP g back\\\\slash\\nnewline "q"\n# TYPE g gauge\ng{v="a\\"b\\\\c\\nd"} 1.5\n'
    )


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (3.0, "3"),
        (0.25, "0.25"),
        (float("nan"), "NaN"),
        (float("inf"), "+Inf"),
        (-float("inf"), "-Inf"),
    ],
)
def test_sample_numbers(value: float, text: str) -> None:
    registry = metrics.Registry()
    registry.register(metrics.Gauge("g", "h")).set(value)
    assert registry.render().splitlines()[-1] == f"g {text}"


def test_an_empty_registry_renders_nothing() -> None:
    assert metrics.Registry().render() == ""


def test_a_value_outside_the_declared_set_is_refused() -> None:
    counter = metrics.Counter("c_total", "h", [metrics.Label("k", ["a"])])
    with pytest.raises(ValueError, match="outside its declared set"):
        counter.inc("b")
    with pytest.raises(ValueError, match="1 label values for 0 labels"):
        metrics.Counter("d_total", "h").inc("a")


def test_a_counter_only_goes_up() -> None:
    counter = metrics.Counter("c_total", "h")
    for amount in (-1.0, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="finite and zero or more"):
            counter.inc(amount=amount)


def test_a_histogram_refuses_nan_and_bad_buckets() -> None:
    with pytest.raises(ValueError, match="can't observe NaN"):
        metrics.Histogram("h", "h", [1.0]).observe(float("nan"))
    for buckets in ([], [1.0, 1.0], [float("inf")]):
        with pytest.raises(ValueError, match="buckets"):
            metrics.Histogram("h", "h", buckets)
    with pytest.raises(ValueError, match="'le' is reserved"):
        metrics.Histogram("h", "h", [1.0], [metrics.Label("le")])


def test_bad_names_are_refused() -> None:
    with pytest.raises(ValueError, match="metric name"):
        metrics.Gauge("1bad", "h")
    with pytest.raises(ValueError, match="label name"):
        metrics.Label("__reserved")
    with pytest.raises(TypeError, match="not a str"):
        metrics.Label("k", "ab")
    with pytest.raises(TypeError, match="values must be str"):
        metrics.Label("k", [None])  # type: ignore[list-item]  # the wrong type, on purpose
    with pytest.raises(TypeError, match="Label objects"):
        metrics.Gauge("g", "h", ["k"])  # type: ignore[list-item]  # the wrong type, on purpose
    with pytest.raises(ValueError, match="appears twice"):
        metrics.Gauge("g", "h", [metrics.Label("k"), metrics.Label("k")])


def test_the_registry_refuses_a_name_twice_and_clashing_samples() -> None:
    registry = metrics.Registry()
    registry.register(metrics.Histogram("foo", "h", [1.0]))
    with pytest.raises(ValueError, match="registered twice"):
        registry.register(metrics.Gauge("foo", "h"))
    with pytest.raises(ValueError, match="clashes with the samples"):
        registry.register(metrics.Counter("foo_count", "h"))
