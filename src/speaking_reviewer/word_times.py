"""The words of a text and when each was said, from the word times the provider sends with every score.

Both sides number the words by docs/PRONUNCIATION.md. The provider may count otherwise (`well-known` as two words, `5`
as `five`), so its words are laid over ours, and a word that cannot be placed with certainty has no time.
"""

import unicodedata
from collections.abc import Sequence
from typing import Any

from speaking_reviewer.providers import WordResult

Spans = dict[int, tuple[int, int]]  # our word -> the provider's words [from, to) that make it up


NONE_PLACED = "no word of the text could be given a time"  # stored as the reason; the client sees not_available


def split(text: str) -> list[str]:
    """The numbered words: the pieces between white space that have a letter or a digit."""
    return [piece for piece in text.split() if any(c.isalnum() for c in piece)]


def _bare(word: str) -> str:
    """Only what both sides write alike: no case, punctuation or accent marks that stand alone."""
    return "".join(c for c in unicodedata.normalize("NFKC", word.casefold()) if c.isalnum())


def _tiles(ours: Sequence[str], theirs: Sequence[str]) -> tuple[Spans, int, int]:
    """Walk from the start while both spell the same. Returns the spans and where the walk ended on each side."""
    spans: Spans = {}
    i = j = 0
    while i < len(ours) and j < len(theirs):
        p, q, a, b = i + 1, j + 1, ours[i], theirs[j]
        while a != b:
            if a.startswith(b) and q < len(theirs):
                b, q = b + theirs[q], q + 1
            elif b.startswith(a) and p < len(ours):
                a, p = a + ours[p], p + 1
            else:
                return spans, i, j
        if p == i + 1:  # else the provider wrote several of our words as one: no time for any of them
            spans[i] = (j, q)
        i, j = p, q
    return spans, i, j


def _mirror(spans: Spans, ours: int, theirs: int) -> Spans:
    return {ours - 1 - i: (theirs - q, theirs - j) for i, (j, q) in spans.items()}


def _backwards(words: Sequence[str]) -> list[str]:
    return [w[::-1] for w in reversed(words)]


def _lay(ours: Sequence[str], theirs: Sequence[str]) -> Spans:
    """From the start, then from the end, then between words that stand once in what is left of both."""
    spans, i, j = _tiles(ours, theirs)
    ours, theirs = ours[i:], theirs[j:]
    tail, a, b = _tiles(_backwards(ours), _backwards(theirs))
    rest = _mirror(tail, len(ours), len(theirs))
    ours, theirs = ours[: len(ours) - a], theirs[: len(theirs) - b]
    if len(ours) == 1 and theirs:  # one word of ours in the gap, written otherwise (5 / five)
        rest[0] = (0, len(theirs))
    elif ours and theirs:
        once = [(k, theirs.index(w)) for k, w in enumerate(ours) if ours.count(w) == 1 and theirs.count(w) == 1]
        if once and [v for _, v in once] == sorted(v for _, v in once):
            k, v = once[len(once) // 2]
            rest |= _lay(ours[:k], theirs[:v]) | {k: (v, v + 1)}
            rest |= {k + 1 + n: (v + 1 + x, v + 1 + y) for n, (x, y) in _lay(ours[k + 1 :], theirs[v + 1 :]).items()}
    return spans | {i + n: (j + x, j + y) for n, (x, y) in rest.items()}


def _spans(ours: Sequence[str], theirs: Sequence[str]) -> Spans:
    """Laid from both ends: where the two disagree (a repeated word that one side has once less) nothing is certain.
    Nor is a word that also stands among those left without a place: the provider may have meant that one."""
    forward = _lay(ours, theirs)
    back = _mirror(_lay(_backwards(ours), _backwards(theirs)), len(ours), len(theirs))
    sure = {i: span for i, span in forward.items() if back.get(i) == span}
    left = {w for i, w in enumerate(ours) if i not in sure}
    return {i: span for i, span in sure.items() if ours[i] not in left}


def _of_the_text(heard: Sequence[WordResult]) -> list[WordResult]:
    return [w for w in heard if w.error_type.lower() != "insertion" and _bare(w.word)]


def _said(word: WordResult) -> bool:
    return word.error_type.lower() != "omission"


def same_text(heard: Sequence[WordResult]) -> bool:
    """Was at least half of the text said? By the provider's own count: that a word cannot be placed proves nothing."""
    words = _of_the_text(heard)
    return bool(words) and 2 * sum(map(_said, words)) >= len(words)


def place(text: str, heard: Sequence[WordResult], cut_ms: int, audio_ms: int) -> list[dict[str, Any]]:
    """One entry per word of the text. `cut_ms`: the silence cut from the start, so the times are in the whole file."""
    pieces, words = split(text), _of_the_text(heard)
    spans = _spans([_bare(p) or p for p in pieces], [_bare(w.word) for w in words])
    out = []
    for index, piece in enumerate(pieces):
        parts = words[slice(*spans.get(index, (0, 0)))]
        start = end = None
        if parts and all(_said(w) and w.start_ms is not None and w.duration_ms for w in parts):
            start = min(cut_ms + parts[0].start_ms, audio_ms)
            end = min(cut_ms + parts[-1].start_ms + parts[-1].duration_ms, audio_ms)
        out.append({"index": index, "word": piece, "start_ms": start, "end_ms": end})
    return out


def number(text: str, heard: Sequence[WordResult]) -> list[tuple[int, bool]]:
    """For each word heard: the number of our word it belongs to, and whether that is certain. A word that is not in the
    text points at the next one. Without certainty the number is the nearest that fits; nothing may be hung on it."""
    last = max(len(split(text)) - 1, 0)
    ours = [_bare(p) or p for p in split(text)]
    theirs = _of_the_text(heard)
    spans = _spans(ours, [_bare(w.word) for w in theirs])
    if len(ours) == len(theirs) and all(span == (i, i + 1) for i, span in spans.items()):
        belongs = {j: j for j in range(len(theirs))}  # one for one, however each side writes them (5 / five)
    else:
        belongs = {j: i for i, (start, end) in spans.items() for j in range(start, end)}
    out, following, j = [], 0, 0
    for word in heard:
        counted = word.error_type.lower() != "insertion" and bool(_bare(word.word))
        if not counted:
            out.append((following, True))
            continue
        sure = j in belongs
        index = belongs[j] if sure else min(following, last)
        # The next piece of the same word of ours ("well" + "known") does not open a new number.
        following = index if sure and belongs.get(j + 1) == index else index + 1
        out.append((index, sure))
        j += 1
    return out
