"""Worker process: `python -m speaking_reviewer.worker`. More workers = more throughput (SKIP LOCKED)."""

import logging
import signal
import time

from speaking_reviewer.db import get_session
from speaking_reviewer.jobs import run_once
from speaking_reviewer.pipeline import build_pipeline

log = logging.getLogger("speaking_reviewer.worker")
IDLE_SLEEP = 1.0
_stop = False


def _request_stop(*_: object) -> None:
    global _stop
    _stop = True


def main(max_idle_loops: int | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)
    session_gen = get_session()
    db = next(session_gen)
    pipeline = build_pipeline(db)
    idle = 0
    log.info("worker started")
    while not _stop:
        try:
            worked = run_once(db, pipeline)
        except Exception:  # a database hiccup must not kill the worker; the lease will re-offer the job
            log.exception("worker loop error")
            db.rollback()
            worked = False
        if worked:
            idle = 0
            continue
        idle += 1
        if max_idle_loops is not None and idle >= max_idle_loops:
            break
        time.sleep(IDLE_SLEEP)
    session_gen.close()
    log.info("worker stopped")


if __name__ == "__main__":
    main()
