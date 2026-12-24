"""
Worker Process - Background job processor

Consumes jobs from queue and executes them using RulesEngine.
Runs in separate thread with graceful shutdown support.
"""

import logging
import threading
import time
from datetime import UTC, datetime
from typing import Any

from qbt_rules import metrics
from qbt_rules.config_loader import Config
from qbt_rules.engine import RulesEngine
from qbt_rules.errors import QBittorrentError
from qbt_rules.qbittorrent import QBittorrentAPI
from qbt_rules.queue_manager import JobStatus, QueueManager
from qbt_rules.state import StateDB

logger = logging.getLogger(__name__)

# The longest a failed job's error message gets (the traceback is in the server log)
MAX_ERROR_LENGTH = 500


def job_error(e: BaseException) -> str:
    """A failed job's ``error``: one line naming the exception, never its traceback (#41).

    A QBittorrentError's details and fix are folded onto the line, so ``Cannot reach
    qBittorrent server`` keeps its host and what to check.
    """
    if isinstance(e, QBittorrentError):
        extra = [f"{key}: {value}" for key, value in e.details.items()]
        if e.fix:
            extra.append(f"Fix: {e.fix}")
        text = f"{e.message} ({'; '.join(extra)})" if extra else e.message
    else:
        text = str(e)
    text = "; ".join(line.strip() for line in text.splitlines() if line.strip())
    line = f"{type(e).__name__}: {text}" if text else type(e).__name__
    if len(line) > MAX_ERROR_LENGTH:
        line = line[: MAX_ERROR_LENGTH - 1] + "\u2026"
    return line


class Worker:
    """
    Background worker that processes queued jobs

    Runs in a separate thread, continuously polling the queue for pending jobs.
    Each job is executed sequentially using the RulesEngine.
    """

    def __init__(
        self,
        queue: QueueManager,
        api: QBittorrentAPI,
        config: Config,
        poll_interval: float = 1.0,
        notifications_config: dict[str, str] | None = None,
        integrations_config: dict[str, dict[str, str]] | None = None,
        cleanup_after: int | None = None,
        cleanup_interval: float = 3600.0,
        state: StateDB | None = None,
    ):
        """
        Initialize worker

        Args:
            queue: Queue manager instance
            api: qBittorrent API client
            config: Configuration object
            poll_interval: Seconds to wait between queue polls (default: 1.0)
            notifications_config: Pre-resolved notifications config (default
                webhook URL/service, already _FILE-resolved) for the notify
                action -- resolved once at server startup, since ActionExecutor
                has no access to CLI args to resolve _FILE secrets itself
            integrations_config: Pre-resolved Sonarr/Radarr config
                ({'sonarr': {'url', 'api_key'}, 'radarr': {...}}, already
                _FILE-resolved) for the arr_blocklist action --
                same rationale as notifications_config
            cleanup_after: Remove finished jobs older than this many seconds
                (queue.cleanup_after). None or 0 disables cleanup
            cleanup_interval: Minimum seconds between cleanup runs. The
                first run happens as soon as the worker loop starts
            state: The state database; each finished job is added to its daily
                rollup (record 0009), which outlives cleanup_after. None: no rollup
        """
        self.queue = queue
        self.api = api
        self.config = config
        self.poll_interval = poll_interval
        self.notifications_config = notifications_config
        self.integrations_config = integrations_config
        self.cleanup_after = cleanup_after
        self.cleanup_interval = cleanup_interval
        self.state = state
        self._next_cleanup = float("-inf")  # monotonic time; run on first loop

        self.running = False
        self.thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.last_job_completed: datetime | None = None

        logger.info("Worker initialized")

    def start(self) -> None:
        """Start the worker in a thread of its own (tests; the server uses run())"""
        # Check if truly running (thread exists and is alive)
        if self.running and self.thread and self.thread.is_alive():
            logger.warning("Worker already running")
            return

        # Reset state and start new thread
        self.running = True
        self._stop = threading.Event()
        self.thread = threading.Thread(
            target=self._run_loop, args=(self._stop,), daemon=False, name="worker"
        )
        self.thread.start()
        logger.info("Worker thread started")

    def stop(self, timeout: float = 30.0) -> None:
        """
        Stop worker thread gracefully

        Args:
            timeout: Maximum seconds to wait for current job to complete
        """
        if not self.running:
            return

        logger.info("Stopping worker...")
        self.running = False
        self._stop.set()

        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=timeout)

            if self.thread.is_alive():
                logger.warning(f"Worker did not stop within {timeout}s timeout")
            else:
                logger.info("Worker stopped gracefully")

    def run(self, stop: threading.Event) -> None:
        """
        The worker loop, in the calling thread, until stop is set

        The server's target for api.BackgroundThreads: the app's lifespan
        starts it and, on shutdown, sets stop and joins the thread. A job
        that is running finishes first (the join waits a few seconds for it).
        """
        self.thread = threading.current_thread()
        self.running = True
        try:
            self._run_loop(stop)
        finally:
            self.running = False

    def is_alive(self) -> bool:
        """Check if worker thread is alive"""
        return self.thread is not None and self.thread.is_alive()

    def get_status(self) -> dict[str, Any]:
        """
        Get worker status

        Returns:
            Dictionary with worker status information
        """
        return {
            "running": self.running,
            "thread_alive": self.is_alive(),
            "last_job_completed": self.last_job_completed.isoformat()
            if self.last_job_completed
            else None,
            "queue_depth": self.queue.get_queue_depth(),
        }

    def _run_loop(self, stop: threading.Event) -> None:
        """Main worker loop: until stop is set"""
        logger.info("Worker loop started")

        while not stop.is_set():
            try:
                self._maybe_cleanup()

                # Try to dequeue a job
                job = self.queue.dequeue()

                if job:
                    # Process job
                    self._process_job(job)
                else:
                    # Queue empty: wait and retry, waking at once on stop
                    stop.wait(self.poll_interval)

            except Exception as e:
                logger.error(f"Unexpected error in worker loop: {e}", exc_info=True)
                stop.wait(self.poll_interval)

        logger.info("Worker loop exited")

    def _maybe_cleanup(self) -> None:
        """
        Remove old finished jobs, at most once per cleanup_interval

        The backends only delete completed, failed and cancelled jobs, and
        log how many they removed.
        """
        if not self.cleanup_after:
            return

        now = time.monotonic()
        if now < self._next_cleanup:
            return

        # Schedule the next run first, so a failing backend isn't retried
        # on every poll
        self._next_cleanup = now + self.cleanup_interval
        try:
            self.queue.cleanup_old_jobs(self.cleanup_after)
        except Exception as e:
            logger.error(f"Job cleanup failed: {e}", exc_info=True)

    def _process_job(self, job: dict[str, Any]) -> None:
        """
        Process a single job

        Args:
            job: Job dictionary from queue
        """
        job_id = job["job_id"]
        context = job.get("context")
        hash_filter = job.get("hash")
        job_dry_run = bool(job.get("dry_run"))

        logger.info(
            f"Processing job {job_id} (context={context}, hash={hash_filter}"
            f"{', dry_run=True' if job_dry_run else ''})"
        )

        started_at = datetime.now(UTC)

        try:
            # Execute job via RulesEngine
            result = self._execute_job(context, hash_filter, job_dry_run)

            # Mark job as completed
            completed_at = datetime.now(UTC)
            self.queue.update_status(
                job_id=job_id,
                status=JobStatus.COMPLETED,
                started_at=started_at,
                completed_at=completed_at,
                result=result,
            )

            self.last_job_completed = completed_at

            execution_time = (completed_at - started_at).total_seconds()
            metrics.record_job_duration(execution_time)
            self._record_rollup(context, completed_at, execution_time, False, result)
            logger.info(
                f"Job {job_id} completed successfully in {execution_time:.2f}s "
                f"(torrents: {result.get('torrents_processed', 0)}, "
                f"rules matched: {result.get('rules_matched', 0)}, "
                f"actions: {result.get('actions_executed', 0)})"
            )

        except Exception as e:
            # Mark job as failed: one line in the job, the traceback in the server log
            error_msg = job_error(e)
            completed_at = datetime.now(UTC)
            self.queue.update_status(
                job_id=job_id,
                status=JobStatus.FAILED,
                started_at=started_at,
                completed_at=completed_at,
                error=error_msg,
            )
            failed_seconds = (completed_at - started_at).total_seconds()
            metrics.record_job_duration(failed_seconds)
            self._record_rollup(context, completed_at, failed_seconds, True, None)

            logger.exception(f"Job {job_id} failed: {error_msg}")

    def _record_rollup(
        self,
        context: str | None,
        completed_at: datetime,
        seconds: float,
        failed: bool,
        result: dict[str, Any] | None,
    ) -> None:
        """Add the job to the daily rollup; a failure here is logged, never the job's"""
        if self.state is None:
            return
        if result and result.get("dry_run"):
            # A dry run did nothing: it counts as a job and its time, not its would-be actions
            result = None
        try:
            self.state.record_job(
                day=completed_at.astimezone(UTC).date().isoformat(),
                context=context,
                failed=failed,
                seconds=seconds,
                result=result,
            )
        except Exception as e:
            logger.error(f"Could not add the job to the daily rollup: {e}")

    def _execute_job(
        self, context: str | None, hash_filter: str | None, job_dry_run: bool = False
    ) -> dict[str, Any]:
        """
        Execute job using RulesEngine

        Args:
            context: Context filter (weekly-cleanup, torrent-imported, etc.)
            hash_filter: Optional torrent hash filter
            job_dry_run: The job asked for dry-run (--dry-run / ?dry_run=true).
                It can only add dry-run: a server configured for dry-run
                stays in dry-run whatever the job says

        Returns:
            Job result dictionary with execution statistics

        Raises:
            Exception: Any error during execution (will be caught and logged)
        """
        # Dry-run if the job asked for it or the server is configured for it
        dry_run = job_dry_run or self.config.is_dry_run()

        # Create RulesEngine instance
        engine = RulesEngine(
            api=self.api,
            config=self.config,
            dry_run=dry_run,
            notifications_config=self.notifications_config,
            integrations_config=self.integrations_config,
        )

        # Execute rules
        engine.run(context=context, torrent_hash=hash_filter)

        # Extract statistics from engine
        stats = engine.stats

        result = {
            "total_torrents": stats.total_torrents,
            "torrents_processed": stats.processed,
            "rules_matched": stats.rules_matched,
            "actions_executed": stats.actions_executed,
            "actions_skipped": stats.actions_skipped,
            "errors": stats.errors,
            "dry_run": dry_run,
            # Per-rule breakdown of the counters above, keyed by rule id (or
            # name when no id is set) -- see RuleStats.by_rule. New key,
            # additive: any existing consumer reading only the aggregate
            # fields above is unaffected by its presence.
            "by_rule": stats.by_rule,
        }

        return result

    def __repr__(self) -> str:
        return f"<Worker running={self.running} alive={self.is_alive()}>"
