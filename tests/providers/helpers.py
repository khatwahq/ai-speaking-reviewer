import math
import struct

from speaking_reviewer.providers.audio import _build_wav


def make_wav(lead_ms=500, tone_ms=1000, trail_ms=500, rate=16000, amp=8000, channels=1) -> bytes:
    def silence(ms):
        return [0] * (rate * ms // 1000)

    tone = [int(amp * math.sin(2 * math.pi * 440 * i / rate)) for i in range(rate * tone_ms // 1000)]
    mono = silence(lead_ms) + tone + silence(trail_ms)
    frames = [s for s in mono for _ in range(channels)]
    return _build_wav(struct.pack(f"<{len(frames)}h", *frames), rate, channels)
