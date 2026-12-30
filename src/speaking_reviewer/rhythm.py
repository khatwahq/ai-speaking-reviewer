"""Where the student paused, against what the text's punctuation expects. No extra call: the provider already says where
each word starts and how long it takes. The contract is in docs/API.md (`rhythm`)."""

import re
from typing import Any

from speaking_reviewer.providers import WordResult

VERSION = 1
EXPECTED_MS = 200  # a shorter silence where the text expects a pause counts as none
UNEXPECTED_MS = 400  # this much silence where the text expects nothing is a pause

_END, _SHORT = ".!?؟…", ",;:،؛"
_OPENING = "\"'«“‘([{"
_CLOSING = "\"'»”’)]}"
# A full stop that may or may not end a sentence: after a number ("in 1990." but "am 3. Mai"), after single letters
# ("U.S.", "a.m.", "J.") and after these. Neither a pause nor its absence there is held against the student.
_UNSURE = "unsure"
_SHORTENED = {"mr.", "mrs.", "ms.", "dr.", "prof.", "st.", "vs.", "etc.", "no.", "jr.", "sr."}
_MAYBE_END = re.compile(r"\d[\d.,]*\.|(?:[^\W\d_]\.)+")


def words(text: str) -> list[list]:
    """[word, mark expected after it], numbered as `word_errors` are: a piece without a letter or digit is no word."""
    out: list[list] = []
    for piece in text.split():
        if not any(c.isalnum() for c in piece):
            if out and re.fullmatch(r"[—–-]+", piece):
                if out[-1][1] in (None, _UNSURE):
                    out[-1][1] = "short_pause"
            continue
        bare = piece.lstrip(_OPENING).rstrip(_CLOSING)
        mark = None
        if bare.lower() in _SHORTENED or _MAYBE_END.fullmatch(bare):
            mark = _UNSURE
        elif bare.endswith(tuple(_END)):
            mark = "end"
        elif bare.endswith(tuple(_SHORT)) or bare.endswith(("—", "–")):
            mark = "short_pause"
        out.append([piece, mark])
    return out


def _read(word: WordResult) -> bool:
    return word.error_type.lower() != "omission" and word.start_ms is not None and bool(word.duration_ms)


def _judge(mark: str | None, pause: int, marked_by_teacher: bool, short: int, long: int) -> str | None:
    if mark == _UNSURE:
        return None
    if mark == "link":
        return "matched" if pause < short else "unexpected"
    if mark:
        return "matched" if pause >= (long if mark == "long_pause" else short) else "missed"
    if marked_by_teacher:
        return None  # a place the teacher left open is not judged
    return "unexpected" if pause >= long else "matched"


def assess(
    reference_text: str,
    heard: tuple[WordResult, ...],
    marks: list[dict[str, Any]] | None = None,
    short: int = EXPECTED_MS,
    long: int = UNEXPECTED_MS,
) -> dict[str, Any] | None:
    """`{rhythm_version, rhythm_score, rhythm}`, or None when nothing can be said: no word times, or the provider counts
    the words differently from us. `marks`: the teacher's, checked by rhythm_marks; they replace the punctuation."""
    expected = words(reference_text)
    if marks:
        by_place = {m["after"]: m["mark"] for m in marks}
        expected = [[word, by_place.get(i)] for i, (word, _) in enumerate(expected)]
    said: list[tuple[WordResult, bool]] = []  # each word of the text, and whether something was said right after it
    for word in heard:
        if word.error_type.lower() != "insertion":
            said.append((word, False))
        elif said:
            said[-1] = (said[-1][0], True)
    if len(said) != len(expected) or not any(_read(w) for w, _ in said):
        return None
    items = []
    for index, ((_, mark), (word, then_more)) in enumerate(zip(expected, said, strict=True)):
        status = pause = None
        if index + 1 == len(said):
            if marks and mark:  # the teacher's last mark: did the student get there? Shown, never counted
                status = "matched" if _read(word) else "missed"
        elif not then_more and _read(word) and _read(said[index + 1][0]):
            pause = max(said[index + 1][0].start_ms - word.start_ms - word.duration_ms, 0)
            status = _judge(mark, pause, bool(marks), short, long)
        items.append(
            {
                "index": index,
                "mark": None if mark == _UNSURE else mark,
                "status": status,
                "pause_ms": pause,
                "azure_break": word.heard_break,
            }
        )
    judged = [i for i in items[:-1] if i["status"]]
    score = round(100 * sum(i["status"] == "matched" for i in judged) / len(judged)) if judged else None
    return {"rhythm_version": VERSION, "rhythm_score": score, "rhythm": items}
