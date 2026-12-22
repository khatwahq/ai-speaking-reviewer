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


def to_extensible(wav: bytes, subformat: int = 1, valid_bits: int = 16) -> bytes:
    """Rewrite a plain 44-byte-header WAV with a WAVE_FORMAT_EXTENSIBLE fmt chunk."""
    _, channels, rate, byte_rate, align, bits = struct.unpack_from("<HHIIHH", wav, 20)
    fmt = struct.pack("<HHIIHHHHI", 0xFFFE, channels, rate, byte_rate, align, bits, 22, valid_bits, 4)
    fmt += struct.pack("<H", subformat) + bytes.fromhex("000000001000800000aa00389b71")
    body = b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt + wav[36:]
    return b"RIFF" + struct.pack("<I", len(body)) + body
