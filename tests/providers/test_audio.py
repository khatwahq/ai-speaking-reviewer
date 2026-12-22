import struct

import pytest

from speaking_reviewer.providers.audio import (
    AudioError,
    AudioTooLong,
    decode_header,
    duration_ms,
    prepare_audio,
    trim_silence,
)

from .helpers import make_wav


def test_header_and_duration():
    wav = make_wav(lead_ms=100, tone_ms=300, trail_ms=100, rate=8000)
    info = decode_header(wav)
    assert (info.sample_rate, info.channels) == (8000, 1)
    assert duration_ms(wav) == 500


def test_trim_keeps_padding():
    wav = make_wav(lead_ms=1000, tone_ms=1000, trail_ms=1000)
    out, ms = trim_silence(wav)
    assert duration_ms(out) == ms
    assert 1250 <= ms <= 1400  # 1000 tone + ~150 pad each side, window granularity
    assert ms < 3000


def test_trim_noop_when_no_silence():
    wav = make_wav(lead_ms=0, tone_ms=1000, trail_ms=0)
    _, ms = trim_silence(wav)
    assert ms == 1000


def test_silent_clip_rejected():
    with pytest.raises(AudioError, match="silent"):
        trim_silence(make_wav(tone_ms=0))


def test_stereo_supported():
    out, ms = prepare_audio(make_wav(channels=2))
    assert decode_header(out).channels == 2
    assert ms > 1000


def test_raw_over_limit_rejected():
    with pytest.raises(AudioTooLong):
        prepare_audio(make_wav(lead_ms=0, tone_ms=33_000, trail_ms=0, rate=8000))


def test_within_tolerance_trimmed_ok():
    # raw 31.5 s but only 10 s of speech -> accepted after trimming
    out, ms = prepare_audio(make_wav(lead_ms=10_000, tone_ms=10_000, trail_ms=11_500, rate=8000))
    assert ms < 11_000
    assert duration_ms(out) == ms


def test_trimmed_over_30s_rejected():
    with pytest.raises(AudioTooLong):
        prepare_audio(make_wav(lead_ms=0, tone_ms=31_000, trail_ms=0, rate=8000))


def test_rejects_non_wav_and_non_pcm16():
    with pytest.raises(AudioError):
        decode_header(b"ID3" + b"\x00" * 100)
    wav = bytearray(make_wav())
    struct.pack_into("<H", wav, 20, 3)  # float format tag
    with pytest.raises(AudioError, match="PCM"):
        decode_header(bytes(wav))
    wav = bytearray(make_wav())
    struct.pack_into("<H", wav, 34, 8)  # 8 bits
    with pytest.raises(AudioError):
        decode_header(bytes(wav))
