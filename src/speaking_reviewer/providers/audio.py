"""Pure-python WAV (PCM16) helpers: header decode, duration, silence trimming, length limits."""

import array
import struct
import sys
from dataclasses import dataclass

MAX_SECONDS = 30
TOLERANCE_SECONDS = 2
PAD_MS = 150
WINDOW_MS = 20
RMS_THRESHOLD = 500  # of 32768 full scale (~ -36 dBFS)
SAMPLE_RATE = 16000  # the only input the provider layer accepts is 16 kHz mono; nothing resamples or downmixes
CHANNELS = 1
FORMAT_PCM = 1
FORMAT_EXTENSIBLE = 0xFFFE
PCM_SUBFORMAT = bytes.fromhex("0100000000001000800000aa00389b71")  # KSDATAFORMAT_SUBTYPE_PCM


class AudioError(ValueError):
    """Unsupported or malformed audio."""


class AudioTooLong(AudioError):
    """Clip exceeds the maximum assessable duration."""


@dataclass(frozen=True)
class WavInfo:
    sample_rate: int
    channels: int
    data_offset: int
    data_size: int

    @property
    def frame_bytes(self) -> int:
        return 2 * self.channels

    @property
    def n_frames(self) -> int:
        return self.data_size // self.frame_bytes


def decode_header(wav: bytes) -> WavInfo:
    if len(wav) < 12 or wav[:4] != b"RIFF" or wav[8:12] != b"WAVE":
        raise AudioError("not a WAV file (only WAV PCM16 is supported)")
    pos = 12
    fmt = None
    while pos + 8 <= len(wav):
        chunk_id = wav[pos : pos + 4]
        size = struct.unpack_from("<I", wav, pos + 4)[0]
        body = pos + 8
        if chunk_id == b"fmt ":
            if size < 16 or body + 16 > len(wav):
                raise AudioError("malformed WAV fmt chunk")
            tag, channels, rate, _, _, bits = struct.unpack_from("<HHIIHH", wav, body)
            if tag == FORMAT_EXTENSIBLE:
                # 40-byte fmt chunk: cbSize, valid bits, channel mask, then the real format as a GUID.
                if size < 40 or body + 40 > len(wav):
                    raise AudioError("malformed WAV fmt chunk")
                valid_bits = struct.unpack_from("<H", wav, body + 18)[0]
                if valid_bits == 16 and wav[body + 24 : body + 40] == PCM_SUBFORMAT:
                    tag = FORMAT_PCM
            if tag != FORMAT_PCM or bits != 16:
                raise AudioError("unsupported WAV encoding (only PCM 16-bit is supported)")
            if channels not in (1, 2) or rate <= 0:
                raise AudioError("unsupported WAV channel count or sample rate")
            fmt = (channels, rate)
        elif chunk_id == b"data":
            if fmt is None:
                raise AudioError("WAV data chunk before fmt chunk")
            size = min(size, len(wav) - body)  # tolerate truncated/streamed length fields
            return WavInfo(sample_rate=fmt[1], channels=fmt[0], data_offset=body, data_size=size)
        pos = body + size + (size & 1)
    raise AudioError("WAV has no data chunk")


def duration_ms(wav: bytes) -> int:
    info = decode_header(wav)
    return round(info.n_frames * 1000 / info.sample_rate)


def _samples(wav: bytes, info: WavInfo) -> array.array:
    raw = wav[info.data_offset : info.data_offset + info.n_frames * info.frame_bytes]
    a = array.array("h")
    a.frombytes(raw)
    if sys.byteorder == "big":
        a.byteswap()
    return a


def _build_wav(pcm: bytes, rate: int, channels: int) -> bytes:
    header = b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVE"
    header += b"fmt " + struct.pack("<IHHIIHH", 16, 1, channels, rate, rate * channels * 2, channels * 2, 16)
    header += b"data" + struct.pack("<I", len(pcm))
    return header + pcm


def _speech_span(info: WavInfo, samples: array.array) -> tuple[int, int]:
    """The first and last frame that trim_silence keeps."""
    ch = info.channels
    win = max(1, info.sample_rate * WINDOW_MS // 1000)  # frames per window
    n = info.n_frames

    def loud(start: int) -> bool:
        end = min(start + win, n)
        chunk = samples[start * ch : end * ch]
        if not chunk:
            return False
        return (sum(s * s for s in chunk) / len(chunk)) ** 0.5 >= RMS_THRESHOLD

    first = last = None
    for start in range(0, n, win):
        if loud(start):
            if first is None:
                first = start
            last = min(start + win, n)
    if first is None:
        raise AudioError("no speech detected (clip is silent)")
    pad = info.sample_rate * PAD_MS // 1000
    return max(0, first - pad), min(n, last + pad)


def cut_from_start_ms(wav: bytes) -> int:
    """How much trim_silence cuts from the start: add it to a time in the trimmed clip for the time in `wav`."""
    info = decode_header(wav)
    return round(_speech_span(info, _samples(wav, info))[0] * 1000 / info.sample_rate)


def trim_silence(wav: bytes) -> tuple[bytes, int]:
    """Trim leading/trailing silence (RMS windows), keeping ~150 ms padding. Returns (wav, duration_ms)."""
    info = decode_header(wav)
    samples = _samples(wav, info)
    ch = info.channels
    lo, hi = _speech_span(info, samples)
    pcm = samples[lo * ch : hi * ch]
    if sys.byteorder == "big":
        pcm = array.array("h", pcm)
        pcm.byteswap()
    out = _build_wav(pcm.tobytes(), info.sample_rate, ch)
    return out, round((hi - lo) * 1000 / info.sample_rate)


def prepare_audio(wav: bytes) -> tuple[bytes, int]:
    """Validate, trim and enforce limits. Returns (trimmed WAV bytes, trimmed duration_ms = billed duration).

    Accepts 16 kHz mono PCM16 only; the returned WAV always has a plain PCM header.
    """
    info = decode_header(wav)
    if (info.sample_rate, info.channels) != (SAMPLE_RATE, CHANNELS):
        raise AudioError(f"audio must be 16 kHz mono, got {info.sample_rate} Hz with {info.channels} channel(s)")
    raw_ms = duration_ms(wav)
    if raw_ms > (MAX_SECONDS + TOLERANCE_SECONDS) * 1000:
        raise AudioTooLong(f"clip is {raw_ms} ms; maximum is {MAX_SECONDS + TOLERANCE_SECONDS} s before trimming")
    trimmed, trimmed_ms = trim_silence(wav)
    if trimmed_ms > MAX_SECONDS * 1000:
        raise AudioTooLong(f"clip is {trimmed_ms} ms after trimming; maximum is {MAX_SECONDS} s")
    return trimmed, trimmed_ms
