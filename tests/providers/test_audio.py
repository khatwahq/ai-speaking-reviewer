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

from .helpers import make_wav, to_extensible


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


@pytest.mark.parametrize("kwargs", [{"rate": 8000}, {"rate": 44100}, {"rate": 48000}, {"channels": 2}])
def test_only_16khz_mono_accepted(kwargs):
    with pytest.raises(AudioError, match="16 kHz mono"):
        prepare_audio(make_wav(**kwargs))


def test_extensible_pcm16_accepted():
    plain = make_wav()
    ext = to_extensible(plain)
    assert duration_ms(ext) == duration_ms(plain)
    assert prepare_audio(ext) == prepare_audio(plain)  # output is normalized to a plain PCM header


def test_extensible_non_pcm16_rejected():
    for bad in (to_extensible(make_wav(), subformat=3), to_extensible(make_wav(), valid_bits=12)):
        with pytest.raises(AudioError, match="PCM"):
            decode_header(bad)
    short = bytearray(make_wav())
    struct.pack_into("<H", short, 20, 0xFFFE)  # extensible tag on a 16-byte fmt chunk
    with pytest.raises(AudioError, match="malformed"):
        decode_header(bytes(short))


def test_raw_over_limit_rejected():
    with pytest.raises(AudioTooLong):
        prepare_audio(make_wav(lead_ms=0, tone_ms=33_000, trail_ms=0))


def test_within_tolerance_trimmed_ok():
    # raw 31.5 s but only 10 s of speech -> accepted after trimming
    out, ms = prepare_audio(make_wav(lead_ms=10_000, tone_ms=10_000, trail_ms=11_500))
    assert ms < 11_000
    assert duration_ms(out) == ms


def test_trimmed_over_30s_rejected():
    with pytest.raises(AudioTooLong):
        prepare_audio(make_wav(lead_ms=0, tone_ms=31_000, trail_ms=0))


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


def _segments_wav(parts: list[tuple[str, int]], rate: int = 16000) -> bytes:
    """Build a mono WAV from ("silence"|"speech", ms) parts."""
    import math

    from speaking_reviewer.providers.audio import _build_wav

    samples: list[int] = []
    for kind, ms in parts:
        n = rate * ms // 1000
        samples += (
            [0] * n if kind == "silence" else [int(8000 * math.sin(2 * math.pi * 440 * i / rate)) for i in range(n)]
        )
    return _build_wav(struct.pack(f"<{len(samples)}h", *samples), rate, 1)


def test_only_leading_and_trailing_silence_is_trimmed_pauses_between_words_stay():
    """Owner rule (22 Dec 20:55): [1 s silence][speech][0.8 s pause][speech][1 s silence]. The 0.8 s pause is part of
    the student's speech (fluency) and stays, and is billed; the billed length runs from the first speech start to the
    last speech end (plus the fixed edge padding the provider gets)."""
    from speaking_reviewer.providers.audio import PAD_MS, WINDOW_MS

    wav = _segments_wav([("silence", 1000), ("speech", 600), ("silence", 800), ("speech", 600), ("silence", 1000)])
    trimmed, billed_ms = prepare_audio(wav)
    span_ms = 600 + 800 + 600  # first speech start -> last speech end
    assert span_ms <= billed_ms <= span_ms + 2 * (PAD_MS + WINDOW_MS)  # edges trimmed down to the padding
    assert billed_ms == duration_ms(trimmed)
    info = decode_header(trimmed)
    pcm = struct.unpack(f"<{info.n_frames}h", trimmed[info.data_offset : info.data_offset + info.n_frames * 2])
    # the interior pause survived intact: a silent run of at least 0.8 s inside the clip
    longest = run = 0
    for s in pcm:
        run = run + 1 if abs(s) < 50 else 0
        longest = max(longest, run)
    pause_ms = longest * 1000 // 16000
    assert 800 <= pause_ms <= 800 + 2 * (PAD_MS + WINDOW_MS)  # the pause itself (plus at most the edge padding)
    # and the 0.8 s pause really is in the middle, not at an edge: both halves still contain speech
    half = len(pcm) // 2
    assert max(map(abs, pcm[:half])) > 1000 and max(map(abs, pcm[half:])) > 1000


def test_a_long_internal_pause_is_not_cut_by_the_30_second_cap_logic():
    wav = _segments_wav([("speech", 500), ("silence", 5000), ("speech", 500)])
    _, billed_ms = prepare_audio(wav)
    assert billed_ms >= 6000  # all 6 s are speech time for billing
