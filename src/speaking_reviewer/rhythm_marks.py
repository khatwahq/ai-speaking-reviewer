"""The teacher's marks and word notes for one text (docs/PRONUNCIATION.md, part 2), and what is wrong with them."""

import json
from typing import Any

from speaking_reviewer.rhythm import words

MARKS = ("short_pause", "long_pause", "link", "end")
MAX_BYTES = 32 * 1024
MAX_ERRORS = 50
_TEXT_MAX = {"hint": 40, "ipa": 60}


def _bare(word: str) -> str:
    """Without the punctuation around it: "two," is two."""
    kept = [i for i, c in enumerate(word) if c.isalnum()]
    return word[kept[0] : kept[-1] + 1].casefold()


def _storable(text: str) -> bool:
    return text.isprintable() and text.encode("utf-8", "ignore").decode() == text


def problems(reference_text: str, given: Any) -> list[dict[str, str]]:
    """`[{path, code}]`, empty when the marks can be used. The codes are in docs/API.md."""
    texts = words(reference_text)
    found: list[dict[str, str]] = []

    def wrong(path: str, code: str) -> None:
        if len(found) < MAX_ERRORS:
            found.append({"path": path, "code": code})

    def place(value: Any, path: str, seen: set[int]) -> bool:
        if type(value) is not int:
            wrong(path, "wrong_type")
        elif not 0 <= value < len(texts):
            wrong(path, "no_such_word")
        elif value in seen:
            wrong(path, "repeated")
        else:
            seen.add(value)
            return True
        return False

    def entries(name: str, keys: set[str]):
        listed = given.get(name, [])
        if not isinstance(listed, list):
            wrong(name, "wrong_type")
            return
        for i, entry in enumerate(listed):
            path = f"{name}[{i}]"
            if isinstance(entry, dict) and entry.keys() <= keys:
                yield path, entry
            else:
                wrong(path, "wrong_type")

    if not isinstance(given, dict) or not given.keys() <= {"marks", "notes", "count_in_fluency"}:
        return [{"path": "", "code": "wrong_type"}]
    if len(json.dumps(given, ensure_ascii=False).encode("utf-8", "replace")) > MAX_BYTES:
        return [{"path": "", "code": "too_big"}]
    if not isinstance(given.get("count_in_fluency", False), bool):
        wrong("count_in_fluency", "wrong_type")

    seen: set[int] = set()
    for path, entry in entries("marks", {"after", "mark"}):
        there = place(entry.get("after"), f"{path}.after", seen)
        if entry.get("mark") not in MARKS:
            wrong(f"{path}.mark", "unknown_mark")
        elif there and entry["after"] == len(texts) - 1 and entry["mark"] != "end":
            wrong(f"{path}.mark", "only_end_here")

    seen = set()
    for path, entry in entries("notes", {"index", "hint", "ipa", "syllables", "stress"}):
        there = place(entry.get("index"), f"{path}.index", seen)
        if entry.keys() <= {"index"}:
            wrong(path, "empty_note")
        for name, most in _TEXT_MAX.items():
            if name not in entry:
                continue
            text = entry[name]
            if not isinstance(text, str) or not _storable(text) or (name == "ipa" and "/" in text):
                wrong(f"{path}.{name}", "wrong_type")
            elif not text.strip():
                wrong(f"{path}.{name}", "empty_note")
            elif len(text) > most:
                wrong(f"{path}.{name}", "too_long")
        if "syllables" in entry or "stress" in entry:
            parts, stress = entry.get("syllables"), entry.get("stress")
            if not isinstance(parts, list) or not parts or not all(isinstance(p, str) and p for p in parts):
                wrong(f"{path}.syllables", "wrong_type")
                continue
            if there and "".join(parts).casefold() != _bare(texts[entry["index"]][0]):
                wrong(f"{path}.syllables", "syllables_do_not_match")
            if type(stress) is not int or not 0 <= stress < len(parts):
                wrong(f"{path}.stress", "no_such_syllable")
    return found


def accept(reference_text: str, raw: str | None) -> dict[str, Any] | None:
    """What to keep with a student's recording: the marks, or `{"error": code}`. None: nothing was sent.

    It never raises: a teacher's mistake must not cost a student the recording."""
    if raw is None or not raw.strip():
        return None
    if len(raw.encode("utf-8", "replace")) > MAX_BYTES:
        return {"error": "too_big"}
    try:
        given = json.loads(raw)
        found = problems(reference_text, given)
    except (ValueError, RecursionError):
        return {"error": "wrong_type"}
    return {"error": found[0]["code"]} if found else given
