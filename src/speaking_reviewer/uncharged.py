"""Provider calls we paid for and charged to no client. In the provider's total, never in a client's cost.

Kinds: connection_test (the panel's test button), model_check (the panel saves a new model), failed_call (an answer we
paid for and could not use, such as a refusal or a recording without speech), dropped_result (a finished attempt whose
result was not stored: a late worker, or a database failure).
A call that timed out is not here: nobody told us whether it was billed.
"""

import logging
from collections.abc import Callable

from speaking_reviewer.db import get_session
from speaking_reviewer.models import UnchargedSpend

log = logging.getLogger(__name__)

Recorder = Callable[[str, str, int], None]  # (provider id, kind, micro-USD)


def ignore(provider: str, kind: str, micro_usd: int) -> None:
    """The default recorder: record nothing."""


def record(provider: str, kind: str, micro_usd: int) -> None:
    """One row in its own short transaction. Never raises: it must not cost a student a result."""
    if micro_usd <= 0:
        return
    sessions = get_session()
    try:
        db = next(sessions)
        name = "azure_speech" if provider == "azure" else provider
        db.add(UnchargedSpend(provider=name, kind=kind, micro_usd=micro_usd))
        db.commit()
    except Exception as exc:
        log.warning("uncharged: could not record %s %s of %s (%s)", provider, kind, micro_usd, type(exc).__name__)
    finally:
        sessions.close()
