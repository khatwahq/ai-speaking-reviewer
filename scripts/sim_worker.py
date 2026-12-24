"""The real worker loop with SIMULATED providers, to rehearse the stack or the load test without keys or cost.

    SIM_SPEECH_SECONDS=3 SIM_FEEDBACK_SECONDS=3 PYTHONPATH=src python scripts/sim_worker.py

Never use it for students: every score is made up. It is not in the Docker image (scripts/ is not copied).
"""

import logging
import os
import signal
import threading
import time

from speaking_reviewer import worker
from speaking_reviewer.feedback import FeedbackResult
from speaking_reviewer.pipeline import AssessmentPipeline
from speaking_reviewer.providers.audio import decode_header, prepare_audio
from speaking_reviewer.providers.stub import FakeProvider
from speaking_reviewer.storage import get_storage


class SlowSpeech(FakeProvider):
    name = "simulated"

    def assess(self, audio, audio_format, reference_text, language, *, prosody=False):
        clip, self.audio_ms = prepare_audio(audio)
        decode_header(clip)
        time.sleep(float(os.environ.get("SIM_SPEECH_SECONDS", "3")))
        return super().assess(audio, audio_format, reference_text, language, prosody=prosody)


class SlowFeedback:
    def generate(self, data):
        time.sleep(float(os.environ.get("SIM_FEEDBACK_SECONDS", "3")))
        return FeedbackResult("محاكاة فقط: دي نتيجة تجريبية مش حقيقية.", "template", provider="template")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())
    worker.run(AssessmentPipeline(SlowSpeech(), get_storage(), SlowFeedback()), stop)
