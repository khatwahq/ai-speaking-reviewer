"""Side-by-side feedback quality check: the same 20 fixed attempts through every provider that has a key.

Run by hand, never in CI (it calls the real providers and costs a few cents):

    AISR_ANTHROPIC_API_KEY=... AISR_DEEPSEEK_API_KEY=... PYTHONPATH=src python scripts/feedback_eval.py

Writes docs/feedback-eval.md: per attempt, each provider's Arabic text, its length, whether the service would accept
it (mostly Arabic, at most 400 characters) and its cost; then totals per provider. Keys come from the environment only.
Without any key it refuses to run.
"""

import sys
from pathlib import Path

from speaking_reviewer.config import Settings
from speaking_reviewer.feedback import FeedbackInput, WordError
from speaking_reviewer.feedback.anthropic_client import AnthropicFeedbackClient
from speaking_reviewer.feedback.deepseek import DeepSeekFeedbackClient
from speaking_reviewer.feedback.service import MAX_CHARS, finalize

M, OM = "mispronunciation", "omission"
# (language, reference text, accuracy, fluency, completeness, [(word, error type, accuracy)])
SAMPLES = [
    ("English", "The boy read the lesson.", 95, 92, 98, []),
    ("English", "She sells sea shells by the sea shore.", 72, 80, 100, [("shells", M, 45), ("shore", M, 60)]),
    (
        "English",
        "I would like a glass of water, please.",
        60,
        70,
        85,
        [("would", M, 40), ("glass", M, 35), ("water", M, 50)],
    ),
    ("English", "The weather is beautiful today.", 55, 45, 70, [("weather", M, 30), ("beautiful", OM, 0)]),
    ("English", "We visited the museum on Sunday.", 88, 60, 100, [("museum", M, 65)]),
    ("English", "My favourite vegetable is broccoli.", 40, 55, 60, [("vegetable", M, 20), ("broccoli", M, 25)]),
    ("English", "Please open your books.", 0, 0, 0, []),
    ("French", "Bonjour, je m'appelle Marie.", 90, 85, 100, [("appelle", M, 70)]),
    ("French", "Il fait beau aujourd'hui.", 65, 70, 100, [("aujourd'hui", M, 35), ("beau", M, 55)]),
    ("French", "Nous allons à l'école ensemble.", 50, 60, 80, [("l'école", M, 30), ("ensemble", OM, 0)]),
    ("French", "Je voudrais un croissant, s'il vous plaît.", 82, 78, 100, [("croissant", M, 58)]),
    ("German", "Ich wohne in einer kleinen Stadt.", 85, 80, 100, [("wohne", M, 60)]),
    ("German", "Das Wetter ist heute schön.", 58, 62, 90, [("Wetter", M, 38), ("schön", M, 30)]),
    ("German", "Wir essen gern Brot mit Käse.", 45, 50, 75, [("Käse", M, 20), ("gern", OM, 0)]),
    ("German", "Guten Morgen, wie geht es Ihnen?", 93, 90, 100, []),
    ("Spanish", "Me gusta leer libros por la tarde.", 91, 88, 100, [("tarde", M, 75)]),
    ("Spanish", "El perro corre en el parque.", 62, 68, 100, [("perro", M, 33), ("corre", M, 48)]),
    ("Spanish", "Quiero un vaso de agua fría.", 48, 52, 70, [("vaso", M, 28), ("fría", OM, 0)]),
    ("Spanish", "Mi hermana trabaja en un hospital.", 77, 74, 95, [("hermana", M, 52), ("hospital", M, 61)]),
    ("English", "Thank you for your help.", 98, 96, 100, []),
]


def inputs() -> list[FeedbackInput]:
    return [
        FeedbackInput(a, f, c, "", ref, [WordError(w, t, acc) for w, t, acc in errs], [], target_language=lang)
        for lang, ref, a, f, c, errs in SAMPLES
    ]


def main() -> int:
    s = Settings()
    clients = {
        name: c
        for name, c in (
            ("anthropic", AnthropicFeedbackClient.from_settings(s)),
            ("deepseek", DeepSeekFeedbackClient.from_settings(s)),
        )
        if c is not None
    }
    if not clients:
        print("set AISR_ANTHROPIC_API_KEY and/or AISR_DEEPSEEK_API_KEY (environment only)", file=sys.stderr)
        return 2
    rows, totals = [], {n: {"ok": 0, "bad": 0, "err": 0, "words": 0, "cost": 0} for n in clients}
    for i, data in enumerate(inputs(), 1):
        cells = []
        for name, client in clients.items():
            t = totals[name]
            try:
                raw = client.generate(data)
            except Exception as exc:
                t["err"] += 1
                cells.append(f"ERROR {type(exc).__name__}: {exc}")
                continue
            # What the service would store: the JSON reply parsed, explanations completed, bad replies -> template.
            r = finalize(data, raw)
            ok = r.source != "template"
            t["ok" if ok else "bad"] += 1
            t["words"] += len(r.text.split())
            t["cost"] += r.cost_micro_usd
            verdict = "accepted" if ok else "REJECTED (template used)"
            notes = "".join(f"<br>• «{data.word_errors[i].word}»: {text}" for i, text in sorted(r.explanations.items()))
            cells.append(f"{r.text}{notes}<br>_{len(r.text.split())} words, {verdict}, {r.cost_micro_usd} µUSD_")
        scores = f"{data.accuracy:.0f}/{data.fluency:.0f}/{data.completeness:.0f}"
        rows.append(f"| {i} | {data.target_language}: {data.reference_text}<br>{scores} | " + " | ".join(cells) + " |")
    head = (
        "| # | attempt (accuracy/fluency/completeness) | "
        + " | ".join(clients)
        + " |\n|---|---|"
        + "---|" * len(clients)
    )
    summary = "\n".join(
        f"- **{n}**: {t['ok']} accepted, {t['bad']} rejected, {t['err']} errors; "
        f"{t['words'] / max(1, t['ok'] + t['bad']):.0f} words on average; {t['cost']} µUSD in total "
        f"({t['cost'] / max(1, t['ok'] + t['bad']):.0f} µUSD per attempt)"
        for n, t in totals.items()
    )
    out = Path(__file__).resolve().parent.parent / "docs" / "feedback-eval.md"
    out.write_text(
        "# Feedback provider comparison\n\nGenerated by `scripts/feedback_eval.py` (20 fixed attempts, same prompt). "
        "Read the Arabic yourself: *accepted* only means the service's own checks (mostly Arabic, at most "
        f"{MAX_CHARS} characters, valid JSON) would let it through. Each cell is the evaluation, then the per-word "
        "explanations the service would store (a generic sentence where the model gave none).\n\n"
        f"{summary}\n\n{head}\n" + "\n".join(rows) + "\n"
    )
    print(f"wrote {out}\n{summary}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
