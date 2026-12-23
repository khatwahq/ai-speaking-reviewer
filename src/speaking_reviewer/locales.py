"""The one allowlist of locales a question can be assessed in.

Source: Azure AI Speech, "Language and voice support", Pronunciation assessment tab (33 locales; the page gives no
GA/preview split). Prosody scoring exists only for en-US and this service does not use it. Add a locale here only
after it appears on that page; everything else (API validation, GET /v1/locales, the feedback prompt) reads this table.
"""

from dataclasses import dataclass

DEFAULT_LOCALE = "en-US"


@dataclass(frozen=True)
class Locale:
    code: str  # BCP-47, exactly as Azure expects it
    language: str  # English name of the language, shown to the feedback model as the teacher's subject
    label: str  # for a dropdown


def _l(code: str, language: str, region: str = "") -> Locale:
    return Locale(code, language, f"{language} ({region})" if region else language)


# The languages the academy teaches first, then the rest by language name.
_LOCALES: tuple[Locale, ...] = (
    _l("en-US", "English", "United States"),
    _l("en-GB", "English", "United Kingdom"),
    _l("fr-FR", "French", "France"),
    _l("de-DE", "German", "Germany"),
    _l("es-ES", "Spanish", "Spain"),
    _l("ar-EG", "Arabic", "Egypt"),
    _l("ar-SA", "Arabic", "Saudi Arabia"),
    _l("ca-ES", "Catalan"),
    _l("zh-CN", "Chinese", "Mandarin, Simplified"),
    _l("zh-HK", "Chinese", "Cantonese, Traditional"),
    _l("zh-TW", "Chinese", "Taiwanese Mandarin, Traditional"),
    _l("da-DK", "Danish"),
    _l("nl-NL", "Dutch"),
    _l("en-AU", "English", "Australia"),
    _l("en-CA", "English", "Canada"),
    _l("en-IN", "English", "India"),
    _l("fi-FI", "Finnish"),
    _l("fr-CA", "French", "Canada"),
    _l("hi-IN", "Hindi"),
    _l("it-IT", "Italian"),
    _l("ja-JP", "Japanese"),
    _l("ko-KR", "Korean"),
    _l("ms-MY", "Malay"),
    _l("nb-NO", "Norwegian"),
    _l("pl-PL", "Polish"),
    _l("pt-BR", "Portuguese", "Brazil"),
    _l("pt-PT", "Portuguese", "Portugal"),
    _l("ru-RU", "Russian"),
    _l("es-MX", "Spanish", "Mexico"),
    _l("sv-SE", "Swedish"),
    _l("ta-IN", "Tamil"),
    _l("th-TH", "Thai"),
    _l("vi-VN", "Vietnamese"),
)

LOCALES: dict[str, Locale] = {loc.code: loc for loc in _LOCALES}
_BY_LOWER = {code.lower(): code for code in LOCALES}


def canonical(value: str) -> str | None:
    """The allowlisted spelling of `value` (case-insensitive), or None when it is not supported."""
    return _BY_LOWER.get(value.strip().lower().replace("_", "-"))


def language_name(code: str) -> str:
    """English name for the feedback prompt; an unknown code (a row from before the allowlist) is passed as it is."""
    loc = LOCALES.get(code)
    return loc.language if loc else code
