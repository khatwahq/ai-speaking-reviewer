"""The same feedback without any AI, from the scores and the wrong words. It also fills what a provider left out."""

from .models import FeedbackInput, WordError
from .voice import CHOPPY, EXCELLENT, GOOD, INCOMPLETE, WEAK, Reply, level

MAX_WORDS = 3
MAX_WORD_CHARS = 30  # a longer "word" is not named, only counted


def top_errors(data: FeedbackInput, limit: int = MAX_WORDS) -> list[WordError]:
    """The most important wrong words of the text: lowest accuracy first, then in reading order, each once."""
    errors = [e for e in data.word_errors if e.error_type not in ("none", "insertion")]
    out: dict[str, WordError] = {}
    for e in sorted(errors, key=lambda e: e.accuracy):
        if 0 < len(e.word) <= MAX_WORD_CHARS:
            out.setdefault(e.word, e)
    return list(out.values())[:limit]


def _join(errors: list[WordError]) -> str:
    quoted = [f"«{e.word}»" for e in errors]
    return quoted[0] if len(quoted) == 1 else "، ".join(quoted[:-1]) + " و" + quoted[-1]


_SUMMARY = {
    EXCELLENT: "قراءتك واضحة وسلسة ونطقك سليم.",
    GOOD: "قراءتك واضحة ومفهومة.",
    CHOPPY: "الكلام مفهوم، بس فيه وقفات كتير بين الكلمات.",
    INCOMPLETE: "النص لسه ما كملش للآخر.",
    WEAK: "النطق لسه محتاج شوية تدريب.",
}
_STRENGTH = {
    EXCELLENT: "إيقاعك ثابت ومريح في السمع.",
    GOOD: "ماشي في النص بثقة.",
    CHOPPY: "بتحاول تنطق كل كلمة لوحدها، ودي حاجة كويسة.",
    INCOMPLETE: "بدأت وجرّبت، ودي أهم خطوة.",
    WEAK: "سجّلت بصوتك وجرّبت، ودي أهم خطوة.",
}
_FIX = {
    EXCELLENT: "جرّب نص أطول المرة الجاية.",
    GOOD: "اسمع النص مرة كمان وقلّده.",
    CHOPPY: "اقرأ الجملة كلها على نفس واحد من غير استعجال.",
    INCOMPLETE: "اقرأ النص من أوله لآخره على مهلك.",
    WEAK: "اسمع النص كذا مرة وكرّره بصوت عالي.",
}
_NOTE = {
    "mispronunciation": "النطق مش واضح كفاية، اسمعها تاني وكرّرها بالراحة.",
    "omission": "الكلمة دي فاتتك، حاول تنطقها.",
    "insertion": "الكلمة دي زيادة عن النص، اقرأ النص زي ما هو.",
}


def template_reply(data: FeedbackInput) -> Reply:
    """Fixed sentences for the level, naming at most three words. A note for every wrong word, inserted ones too."""
    now = level(data)
    fixes = [_FIX[now]]
    if top := top_errors(data):
        named = f"راجع {'كلمة' if len(top) == 1 else 'كلمات زي'} {_join(top)} وكرّرها بصوت عالي."
        fixes = [named] if now in (EXCELLENT, GOOD) else [named, _FIX[now]]
    notes = {
        i: _NOTE.get(e.error_type, _NOTE["mispronunciation"])
        for i, e in enumerate(data.word_errors)
        if e.error_type != "none"
    }
    return Reply(_SUMMARY[now], [_STRENGTH[now]], fixes, notes)
