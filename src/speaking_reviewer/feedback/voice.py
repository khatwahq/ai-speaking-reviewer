"""The Khatwa voice: the rules every feedback text obeys, whoever wrote it (see docs/KHATWA_VOICE.md).

A provider only fills the fields of Reply. This module cleans them, and our own fixed greeting and closing go around
them. Cleaning drops WHOLE sentences, never words, so what is left is always correct Arabic.
"""

import json
import re
import unicodedata
from dataclasses import dataclass, field

from .models import FeedbackInput, WordError

VERSION = "khatwa-2"  # stored with every result; tests/feedback/test_voice.py fails when the voice changes without it

SUMMARY_MAX, STRENGTH_MAX, FIX_MAX, NOTE_MAX = 140, 90, 120, 90  # characters
MAX_STRENGTHS = MAX_FIXES = 2
TEXT_MAX = 480  # the whole text at most, whatever the settings say; from 420 up one strength and one fix always fit

UNHEARD, EXCELLENT, GOOD, CHOPPY, INCOMPLETE, WEAK = "unheard", "excellent", "good", "choppy", "incomplete", "weak"

GREETINGS = {
    EXCELLENT: ("برافو عليك!", "شغل جميل!"),
    GOOD: ("أحسنت!", "شغل حلو!"),
    CHOPPY: ("بداية كويسة!", "محاولة حلوة!"),
    INCOMPLETE: ("بداية حلوة!", "خطوة كويسة!"),
    WEAK: ("شكرًا على محاولتك!", "كويس إنك جرّبت!"),
}
CLOSINGS = {
    EXCELLENT: ("كمّل بنفس المستوى.", "كمّل كده على طول."),
    GOOD: ("كرّر شوية وهتبقى أحسن وأحسن.", "كمّل تدريب، أنت قريب جدًا."),
    CHOPPY: ("واحدة واحدة وهتبقى أسلس.", "بالتكرار الكلام هيطلع أسهل."),
    INCOMPLETE: ("جرّب تاني على مهلك.", "المرة الجاية كمّل لحد الآخر."),
    WEAK: ("ما تقلقش، بالتدريب هتبقى أحسن.", "خطوة خطوة وهتتحسن."),
}
UNHEARD_TEXT = "ما قدرتش أسمع قراءتك بوضوح. جرّب تسجّل تاني في مكان هادي، وقرّب الميكروفون منك، واقرأ بصوت واضح."

# Never said to a student. Matched as whole words, without diacritics, also after و ف ب ل ال.
BANNED = (
    # hurtful
    "فاشل", "غبي", "ضعيف", "سيئ", "سيء", "وحش", "كارثة", "عيب", "للأسف", "مفيش فايدة", "مفيش أمل",
    # promises about marks and exams
    "هتنجح", "هتقفل", "مضمون", "درجة كاملة", "الدرجة النهائية", "الدرجات النهائية", "الامتحان",
    # too familiar, or not a teacher speaking
    "حبيبي", "حبيبتي", "عزيزي", "عزيزتي", "ذكاء اصطناعي", "الذكاء الاصطناعي", "نموذج لغوي",
)  # fmt: skip

_MARKS = re.compile("[\u064b-\u0652\u0670\u0640]")
_SAME = str.maketrans("أإآةى", "اااهي")  # people write هتجيب الدرجه and الدرجة: the lists below match both
_BEFORE, _AFTER = r"(?<!\w)[وف]?(?:[بل]|ال|بال|لل)?", r"(?:[ها]|ي|ين|وا)?(?!\w)"
_BANNED = re.compile(
    f"{_BEFORE}(?:{'|'.join(BANNED).translate(_SAME)}){_AFTER}"
    # Marks in any words ("هتاخد أعلى درجة") and success as a promise. "قريت بنجاح" and "نجحت تنطقها" are facts: fine.
    rf"|{_BEFORE}درج(?:ه|ات|ت)\w*|(?<!\w)[وف]?ه?تنجح\w*|(?<!\w)[وف]?النجاح(?!\w)|{_BEFORE}امتحان\w*"
)
_SCORE = re.compile(r"\d\s*(?:%|/\s*\d)|\d+\s*(?:من|على)\s*\d+|(?<!\w)درجت(?:ك|ه)(?!\w)|(?:في\s+ال|بال)مي[ةه]")
_FUTURE = re.compile(r"(?<!\w)(?:و|ف)?(?:هت|توصل|تبقى|عشان ت)")
_PRAISE = re.compile(
    r"(?<!\w)(?:و|ال)?(?:ممتاز|رائع|هايل|مثالي|عظيم|مذهل|روعة|برافو)ة?(?!\w)"
    r"|(?:نطقك|قراءتك)\s+(?:\w+\s+)?(?:سليم|كويس|واضح|حلو|جميل)ة?(?!\w)"
)
_BLAME = re.compile(r"(?:غلطات|أخطاء|مشاكل)\s+كتير|محتاج\s+تتدرب|(?:نطقك|قراءتك)\s+(?:مش|متقطع|صعب)")
_QUOTED = re.compile(r"«([^«»]*)»")
_LETTERS = r"[^\W\d_\u0600-\u06ff]"
_FOREIGN = re.compile(rf"{_LETTERS}+(?:['’\-]{_LETTERS}+)*")
_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹٪", "01234567890123456789%")


@dataclass(frozen=True)
class Reply:
    """What a provider (or our template) writes. `words`: note per id, id = position in FeedbackInput.word_errors."""

    summary: str
    strengths: list[str]
    fixes: list[str]
    words: dict[int, str] = field(default_factory=dict)


def level(data: FeedbackInput) -> str:
    """How well it went, decided here and sent to the provider: every provider judges the same scores the same way."""
    if not data.transcript.strip() or (data.accuracy <= 0 and data.completeness <= 0):
        return UNHEARD
    wrong = sum(e.error_type != "none" for e in data.word_errors)
    if data.accuracy >= 90 and data.fluency >= 80 and data.completeness >= 90 and wrong <= 1:
        return EXCELLENT
    if data.completeness < 70:
        return INCOMPLETE
    if data.accuracy < 60:
        return WEAK
    return CHOPPY if data.fluency < 60 else GOOD


def sent_errors(data: FeedbackInput) -> list[tuple[int, WordError]]:
    """The (id, error) pairs a provider may talk about. Inserted words are the student's own speech: never sent."""
    return [(i, e) for i, e in enumerate(data.word_errors) if e.error_type not in ("insertion", "none")][
        : data.explained_words
    ]


def is_mostly_arabic(text: str) -> bool:
    """Words quoted as «word» are expected and do not count against it."""
    letters = [c for c in _QUOTED.sub(" ", text) if c.isalpha()]
    return bool(letters) and sum("\u0600" <= c <= "\u06ff" for c in letters) / len(letters) >= 0.6


def _norm(word: str) -> str:
    return re.sub(r"[^\w'\-]", "", unicodedata.normalize("NFC", word).casefold().replace("’", "'")).strip("'-")


def _outside_quotes(text: str, change) -> str:
    """Apply `change` to everything that is not between « and »: a quoted word stays exactly as it is."""
    return "".join(p if p.startswith("«") else change(p) for p in re.split(r"(«[^«»]*»)", text))


def _tidy(text: str) -> str:
    text = "".join(c for c in text if c == "\n" or unicodedata.category(c) not in ("Cc", "Cf", "So", "Sk", "Cs", "Co"))
    text = re.sub(r'["“”]([^"“”«»\n]+)["“”]', r"«\1»", text)
    text = _outside_quotes(text, lambda p: re.sub(r"[*_#`\ufe0f\u20e3]", "", p).translate(_DIGITS))
    return re.sub(r"[ \t]+", " ", text).strip()


def _sentences(text: str) -> list[str]:
    out, start, quoted = [], 0, False
    for i, c in enumerate(text):
        quoted = c == "«" or (quoted and c != "»")
        ends = c in ".!?؟…" and (i + 1 == len(text) or text[i + 1].isspace())
        if c == "\n" or (ends and not quoted):
            out.append(text[start : i + 1].strip())
            start = i + 1
    out.append(text[start:].strip())
    return [s if s[-1] in ".!?؟…" else s.rstrip("،؛:- ") + "." for s in out if s.strip("،؛:-. ")]


FIXED = {_MARKS.sub("", s) for group in (GREETINGS, CLOSINGS) for texts in group.values() for s in texts}


def problems(sentence: str, data: FeedbackInput, *, judges: bool = False) -> set[str]:
    """Why this sentence must not be shown. `judges`: it says how the reading went, so it must agree with the level."""
    plain = _MARKS.sub("", sentence)
    known = {_norm(e.word) for _, e in sent_errors(data)}
    found = set()
    if _BANNED.search(_QUOTED.sub(" ", plain).translate(_SAME)):  # a quoted word is checked below: "other word"
        found.add("banned")
    if _SCORE.search(plain):
        found.add("score")
    if plain in FIXED:
        found.add("fixed phrase")
    # A sound is one or two letters ("th"); anything longer is a word and must be one the student got wrong.
    loose = [w for w in _FOREIGN.findall(_QUOTED.sub(" ", sentence)) if len(w) > 2]
    if any(_norm(w) not in known for w in _QUOTED.findall(sentence) + loose):
        found.add("other word")
    if not is_mostly_arabic(_QUOTED.sub(" ", _FOREIGN.sub(lambda m: "" if _norm(m[0]) in known else m[0], sentence))):
        found.add("not Arabic")
    if judges:
        now = level(data)
        if now in (WEAK, INCOMPLETE) and _PRAISE.search(plain) and not _FUTURE.search(plain):
            found.add("contradicts")
        if now == EXCELLENT and _BLAME.search(plain):
            found.add("contradicts")
    return found


def clean(text: str, data: FeedbackInput, limit: int, *, judges: bool = False) -> str:
    """The sentences that may be shown, as many whole ones as fit. Empty when none is left."""
    known = {_norm(e.word) for _, e in sent_errors(data)}
    out = ""
    for sentence in _sentences(_tidy(text)):
        if problems(sentence, data, judges=judges):
            continue
        quote = lambda part: _FOREIGN.sub(lambda m: f"«{m[0]}»" if _norm(m[0]) in known else m[0], part)  # noqa: E731
        longer = f"{out} {_outside_quotes(sentence, quote)}".strip()
        if len(longer) > limit:
            break
        out = longer
    return out


def parse(raw: str) -> Reply:
    """The provider's JSON, strictly: exactly our fields with our types. Raises ValueError (never with its text)."""
    text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", raw.strip())
    try:
        body = json.loads(text)
    except (ValueError, RecursionError):
        raise ValueError("not JSON") from None
    if not isinstance(body, dict) or set(body) != {"summary", "strengths", "fixes", "words"}:
        raise ValueError("wrong fields")
    lists_ok = all(
        isinstance(body[k], list) and all(isinstance(x, str) for x in body[k]) for k in ("strengths", "fixes")
    )
    if not isinstance(body["summary"], str) or not lists_ok or not isinstance(body["words"], list):
        raise ValueError("wrong types")
    words: dict[int, str] = {}
    for w in body["words"]:
        if (
            not isinstance(w, dict)
            or set(w) != {"id", "note"}
            or type(w["id"]) is not int
            or type(w["note"]) is not str
        ):
            raise ValueError("wrong types")
        words.setdefault(w["id"], w["note"])
    return Reply(body["summary"], body["strengths"], body["fixes"], words)


def enforce(reply: Reply, data: FeedbackInput, template: Reply) -> Reply:
    """The reply as it may be shown. A list or note left empty is filled from the template; no summary: ValueError."""

    def items(texts: list[str], limit: int, most: int, judges: bool) -> list[str]:
        cleaned = [clean(t, data, limit, judges=judges) for t in texts]
        return list(dict.fromkeys(c for c in cleaned if c))[:most]

    summary = clean(reply.summary, data, SUMMARY_MAX, judges=True)
    if not summary:
        raise ValueError("no usable summary")
    notes = {i: clean(reply.words.get(i, ""), data, NOTE_MAX) for i, _ in sent_errors(data)}
    return Reply(
        summary,
        items(reply.strengths, STRENGTH_MAX, MAX_STRENGTHS, True) or template.strengths,
        items(reply.fixes, FIX_MAX, MAX_FIXES, False) or template.fixes,
        template.words | {i: n for i, n in notes.items() if n},
    )


def compose(reply: Reply, data: FeedbackInput) -> str:
    """The text the student reads: our greeting, the provider's sentences, our closing."""
    now = level(data)
    pick = round(data.accuracy + data.fluency + data.completeness)  # the same attempt always gets the same words
    greeting, closing = GREETINGS[now][pick % 2], CLOSINGS[now][pick // 2 % 2]
    strengths, fixes = list(reply.strengths), list(reply.fixes)
    while True:
        text = " ".join([greeting, reply.summary, *strengths, *fixes, closing])
        if len(text) <= min(data.max_characters, TEXT_MAX) or (len(strengths) <= 1 and len(fixes) <= 1):
            return text
        (strengths if len(strengths) > 1 else fixes).pop()
