"""Worker process: `python -m speaking_reviewer.worker`. Run as many as needed; the queue hands each job to one."""

import logging
import signal
import threading
from pathlib import Path

from speaking_reviewer import balances, health, jobs, runtime, uncharged
from speaking_reviewer.config import get_settings
from speaking_reviewer.db import get_session
from speaking_reviewer.models import Reference
from speaking_reviewer.pipeline import AssessmentPipeline
from speaking_reviewer.providers import ProviderInUse
from speaking_reviewer.storage import get_storage

log = logging.getLogger("speaking_reviewer.worker")

IDLE_SECONDS = 1.0
ERROR_SECONDS = 5.0


def run(pipeline: jobs.Pipeline, stop: threading.Event, references: jobs.Pipeline | None = None) -> None:
    """Process jobs until `stop` is set; the job in hand is always finished first.

    `references` takes the teachers' recordings, each only when no student's recording is due."""
    heartbeat = Path(get_settings().heartbeat_file)
    was_paused = False
    while not stop.is_set():
        heartbeat.touch()  # the container healthcheck: a worker stuck for minutes stops touching it
        sessions = get_session()
        try:
            settings = runtime.current()
            paused = settings.service_state == "paused"
            if paused != was_paused:
                log.warning("worker: %s", "paused by the settings, recordings wait" if paused else "going on")
                was_paused = paused
            busy = False
            if not paused:
                db, limit = next(sessions), settings.service_concurrency
                busy = jobs.run_once(db, pipeline, limit=limit)
                if not busy and references is not None:
                    busy = jobs.run_once(db, references, limit=limit, model=Reference)
        except Exception:  # database down and the like: the lease returns an interrupted job to the queue
            log.exception("worker: job loop failed")
            stop.wait(ERROR_SECONDS)
            continue
        finally:
            sessions.close()
        if not busy:
            stop.wait(IDLE_SECONDS)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    get_settings().require_secrets()
    # Built here once already, so a missing key stops the worker at startup instead of making every recording wait.
    provider_for = ProviderInUse()
    pipeline = AssessmentPipeline(
        provider_for(runtime.current()),
        get_storage(),
        observe=health.record,
        lost=uncharged.record,
        pause=health.SHARED_PAUSE,
        settings=runtime.current,
        provider_for=provider_for,
    )
    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())
    log.info("worker started (provider %s)", pipeline.provider.name)
    threading.Thread(target=balances.keep_reading, args=(stop,), name="balances", daemon=True).start()
    run(pipeline, stop, pipeline.reference)
    log.info("worker stopped")


if __name__ == "__main__":
    main()
