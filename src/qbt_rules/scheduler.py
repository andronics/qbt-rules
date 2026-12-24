"""
Scheduler - Internal cron scheduler for recurring jobs

Reads a list of {cron, context} entries and enqueues a job for each one
when its cron expression fires, replacing the need for an external cron
job / systemd timer / sidecar container hitting the HTTP API on a schedule.

Runs in a separate thread, structurally parallel to Worker. Calls
queue.enqueue() directly -- no HTTP round-trip, no request context
needed, since QueueManager.enqueue() has no such coupling.

Given a ``source`` (the rules config's schedule, from the state database), it reads the
entries again on every poll tick, so a schedule edit takes effect without a restart: the
config checks the ruleset revision, which is one indexed read when nothing changed.
"""

import logging
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from croniter import croniter

from qbt_rules import metrics
from qbt_rules.queue_manager import QueueManager

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Task:
    """Work the scheduler runs itself on a cron (the scheduled backup), not a queued job"""

    name: str
    cron: str
    run: Callable[[], object]


class Scheduler:
    """
    Background scheduler that enqueues jobs on a cron schedule

    Runs in a separate thread, checking each configured entry's next-fire
    time on every poll tick and enqueuing a job when it's due.

    The server runs one process (template-python decision 0008), and the
    app's lifespan runs this once, in a thread (run()), so it fires once
    per cron tick. A second replica would fire every entry a second time.
    """

    def __init__(
        self,
        queue: QueueManager,
        entries: list[dict[str, str]],
        poll_interval: float = 30.0,
        tasks: Sequence[Task] = (),
        source: Callable[[], Sequence[Mapping[str, str]]] | None = None,
    ):
        """
        Initialize scheduler

        Args:
            queue: Queue manager instance
            entries: List of {'cron': str, 'context': str} dicts, already
                     validated (config.SETTINGS' schedule)
            poll_interval: Seconds between checks for due entries (default: 30.0)
            tasks: Work run in this thread on a cron (backup.schedule), each fire logged
            source: Gives the current entries, read every tick (the state database's
                    schedule); None keeps ``entries`` for the run
        """
        self.queue = queue
        self.poll_interval = poll_interval

        self.running = False
        self.thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.last_fire: dict[str, Any] | None = None

        self._source = source
        now = time.time()
        self._entries: list[dict[str, Any]] = []
        self._set_entries(entries, now)

        self._tasks: list[dict[str, Any]] = []
        self.set_tasks(tasks, now)

        logger.info(
            f"Scheduler initialized with {len(self._entries)} entries and {len(self._tasks)} "
            "task(s)"
        )

    def start(self) -> None:
        """Start scheduler thread"""
        if not (self.has_entries or self.live):
            logger.info("No schedule entries configured, scheduler not started")
            return

        if self.running and self.thread and self.thread.is_alive():
            logger.warning("Scheduler already running")
            return

        self.running = True
        self._stop = threading.Event()
        self.thread = threading.Thread(
            target=self._run_loop, args=(self._stop,), daemon=False, name="scheduler"
        )
        self.thread.start()
        logger.info("Scheduler thread started")

    def stop(self, timeout: float = 30.0) -> None:
        """
        Stop scheduler thread gracefully

        Args:
            timeout: Maximum seconds to wait for the thread to exit
        """
        if not self.running:
            return

        logger.info("Stopping scheduler...")
        self.running = False
        self._stop.set()

        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=timeout)

            if self.thread.is_alive():
                logger.warning(f"Scheduler did not stop within {timeout}s timeout")
            else:
                logger.info("Scheduler stopped gracefully")

    @property
    def has_entries(self) -> bool:
        return bool(self._entries or self._tasks)

    @property
    def live(self) -> bool:
        """Whether the entries follow a source, so the loop must run even with none yet"""
        return self._source is not None

    def _set_entries(self, entries: Sequence[Mapping[str, str]], now: float) -> bool:
        """
        Make ``entries`` the schedule; returns whether it changed

        An entry that is still there (the same cron and context) keeps its next fire time, so
        an edit elsewhere in the schedule neither skips nor repeats it; a new one fires from now.
        """
        wanted = [(str(e["cron"]), str(e["context"])) for e in entries]
        if wanted == [(e["cron"], e["context"]) for e in self._entries]:
            return False
        kept: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for old in self._entries:
            kept.setdefault((old["cron"], old["context"]), []).append(old)
        fresh = []
        for cron, context in wanted:
            same = kept.get((cron, context))
            if same:
                fresh.append(same.pop(0))
                continue
            cron_iter = croniter(cron, now)
            fresh.append(
                {
                    "cron": cron,
                    "context": context,
                    "iter": cron_iter,
                    "next_fire": cron_iter.get_next(float),
                }
            )
        self._entries = fresh
        return True

    def set_tasks(self, tasks: Sequence[Task], now: float | None = None) -> None:
        """
        Make ``tasks`` the scheduler's own work (a stored backup.* setting changed, record 0009)

        A task with the same name and cron keeps its next fire time; the list is swapped whole,
        so the loop sees the old list or the new one, never a mix.
        """
        now = time.time() if now is None else now
        kept = {(slot["task"].name, slot["task"].cron): slot for slot in self._tasks}
        fresh = []
        for task in tasks:
            slot = kept.get((task.name, task.cron))
            if slot is not None:
                # The same dict, not a copy: the loop may be running this task now and sets
                # its next_fire on the dict it holds when the task returns
                slot["task"] = task
                fresh.append(slot)
                continue
            cron_iter = croniter(task.cron, now)
            fresh.append({"task": task, "iter": cron_iter, "next_fire": cron_iter.get_next(float)})
        self._tasks = fresh

    def _refresh(self, now: float) -> None:
        """Read the source's entries; a bad one is logged and the schedule left as it was"""
        if self._source is None:
            return
        try:
            changed = self._set_entries(self._source(), now)
        except Exception as e:  # a cron croniter refuses: the rest of the loop still runs
            logger.error(f"Schedule not changed, its new entries are not usable: {e}")
            return
        if changed:
            logger.info(
                f"Schedule changed: {len(self._entries)} entr(ies): "
                + (", ".join(f"{e['cron']} -> {e['context']}" for e in self._entries) or "none")
            )

    def run(self, stop: threading.Event) -> None:
        """
        The scheduler loop, in the calling thread, until stop is set

        The server's target for api.BackgroundThreads (registered only when
        there are entries)
        """
        self.thread = threading.current_thread()
        self.running = True
        try:
            self._run_loop(stop)
        finally:
            self.running = False

    def is_alive(self) -> bool:
        """Check if scheduler thread is alive"""
        return self.thread is not None and self.thread.is_alive()

    def get_status(self) -> dict[str, Any]:
        """
        Get scheduler status

        Returns:
            Dictionary with scheduler status information
        """
        return {
            "running": self.running,
            "thread_alive": self.is_alive(),
            "entry_count": len(self._entries),
            "task_count": len(self._tasks),
            "last_fire": self.last_fire,
            "next_fires": [
                {"context": e["context"], "cron": e["cron"], "next_fire": e["next_fire"]}
                for e in self._entries
            ],
        }

    def _run_loop(self, stop: threading.Event) -> None:
        """Main scheduler loop: until stop is set"""
        logger.info("Scheduler loop started")

        while not stop.is_set():
            try:
                now = time.time()
                self._refresh(now)
                for entry in self._entries:
                    if now >= entry["next_fire"]:
                        self._fire(entry)
                        entry["next_fire"] = entry["iter"].get_next(float)
                for slot in self._tasks:
                    if now >= slot["next_fire"]:
                        self._run_task(slot["task"])
                        slot["next_fire"] = slot["iter"].get_next(float)

                stop.wait(self.poll_interval)

            except Exception as e:
                logger.error(f"Unexpected error in scheduler loop: {e}", exc_info=True)
                stop.wait(self.poll_interval)

        logger.info("Scheduler loop exited")

    def _fire(self, entry: dict[str, Any]) -> None:
        """
        Enqueue a job for a due schedule entry

        No misfire catch-up: if the process was down when a fire time
        passed, it's simply skipped, matching the external-cron behavior
        this replaces.
        """
        try:
            job_id = self.queue.enqueue(context=entry["context"])
            logger.info(
                f"Scheduled job enqueued: {job_id} (context={entry['context']}, "
                f"cron={entry['cron']})"
            )
            self.last_fire = {"context": entry["context"], "job_id": job_id, "at": time.time()}
            metrics.record_scheduler_fire(True)
        except Exception as e:
            logger.error(
                f"Failed to enqueue scheduled job (context={entry['context']}): {e}", exc_info=True
            )
            metrics.record_scheduler_fire(False)

    def _run_task(self, task: Task) -> None:
        """Run a due task; a failure is logged and the next fire still comes"""
        try:
            task.run()
            logger.info(f"Scheduled task done: {task.name} (cron={task.cron})")
        except Exception as e:
            logger.error(f"Scheduled task failed: {task.name}: {e}", exc_info=True)

    def __repr__(self) -> str:
        return f"<Scheduler running={self.running} entries={len(self._entries)}>"
