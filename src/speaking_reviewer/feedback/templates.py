"""Deterministic Arabic feedback built from scores and the most important errors."""

from .models import FeedbackInput, WordError

MAX_WORDS = 3


def top_errors(data: FeedbackInput, limit: int = MAX_WORDS) -> list[WordError]:
    """Most important errors: lowest accuracy first, original order breaks ties, no duplicate words."""
    errors = [e for e in data.word_errors if e.error_type != "none"]
    ranked = sorted(enumerate(errors), key=lambda p: (p[1].accuracy, p[0]))
    out: list[WordError] = []
    seen: set[str] = set()
    for _, e in ranked:
        if e.word in seen:
            continue
        seen.add(e.word)
        out.append(e)
        if len(out) == limit:
            break
    return out


def _join(words: list[str]) -> str:
    quoted = [f"«{w}»" for w in words]
    if len(quoted) == 1:
        return quoted[0]
    return "، ".join(quoted[:-1]) + " و" + quoted[-1]


def _words_of(data: FeedbackInput, *types: str) -> list[str]:
    errs = [e for e in top_errors(data, 50) if e.error_type in types]
    return [e.word for e in errs[:MAX_WORDS]]


def render_template(data: FeedbackInput) -> str:
    top = top_errors(data)
    top_words = [e.word for e in top]

    # 1. nothing recognised
    if not data.transcript.strip() or (data.accuracy <= 0 and data.completeness <= 0):
        return "ما قدرتش أسمع قراءتك بوضوح. جرّب تسجّل تاني في مكان هادي، وقرّب الميكروفون منك، واقرأ بصوت واضح."

    # 2. excellent
    if data.accuracy >= 90 and data.fluency >= 80 and data.completeness >= 90 and len(top) <= 1:
        text = "ممتاز! قراءتك واضحة وسلسة ونطقك سليم جدًا."
        if top_words:
            text += f" بس ركّز شوية على كلمة {_join(top_words)}."
        return text + " كمّل بنفس المستوى، أنت ماشي صح!"

    # 3. incomplete reading
    if data.completeness < 70:
        omitted = _words_of(data, "omission")
        text = "بداية حلوة، بس ما قرأتش النص كله."
        if omitted:
            text += f" فاتتك كلمات زي {_join(omitted)}."
        return text + " حاول تقرا النص من أوله لآخره بهدوء، وهتتحسن بسرعة."

    # 4. weak accuracy
    if data.accuracy < 60:
        text = "شكرًا على محاولتك، ولسه محتاج تتدرّب على النطق."
        if top_words:
            text += f" ركّز على كلمات زي {_join(top_words)}، وكرّرها بصوت عالي أكتر من مرة."
        else:
            text += " اسمع النص كذا مرة وكرّره بصوت عالي."
        return text + " ما تقلقش، بالتدريب هتبقى أحسن."

    # 5. fluency issue
    if data.fluency < 60:
        text = "نطقك كويس، بس قراءتك كانت متقطّعة شوية."
        if top_words:
            text += f" راجع كلمات زي {_join(top_words)}."
        return text + " جرّب تقرا بإيقاع ثابت من غير وقفات كتير، وهتبقى أسلس."

    # 6. good, a few words to fix
    if top_words:
        return f"أحسنت! قراءتك كويسة وواضحة. بس محتاج تراجع نطق {_join(top_words)}. كرّر الكلمات دي شوية وهتبقى ممتاز."
    return "أحسنت! قراءتك كويسة وواضحة. كمّل تدريب وهتوصل لمستوى ممتاز."


_GENERIC = {
    "mispronunciation": "النطق مش واضح كفاية، اسمعها تاني وكرّرها بالراحة.",
    "omission": "الكلمة دي فاتتك، حاول تنطقها.",
    "insertion": "الكلمة دي زيادة عن النص، اقرأ النص زي ما هو.",
}


def generic_explanation(error_type: str) -> str:
    """One fixed Egyptian-Arabic sentence per error type: the fallback when the model gave none for a word."""
    return _GENERIC.get(error_type, _GENERIC["mispronunciation"])
