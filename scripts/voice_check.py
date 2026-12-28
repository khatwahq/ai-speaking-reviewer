"""Does this provider speak with the Khatwa voice? 40 made-up readings through the real prompt and the real rules.

    AISR_ANTHROPIC_API_KEY=... make voice-check PROVIDER=anthropic

Run it before a provider or a model goes live. Two questions are answered apart:
- the PROVIDER: how often its own first answer obeys the contract (what we would otherwise pay for twice or repair);
- the STUDENT: whether every text that would be shown obeys the voice. This must be all of them.
It writes build/voice-check-<provider>.md with every text, because a person who speaks Egyptian Arabic must read them:
no script can hear a wrong tone. "fake" needs no key and calls nobody; CI runs it.
"""

import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from speaking_reviewer.config import Settings
from speaking_reviewer.feedback import FeedbackInput, FeedbackResult, WordError
from speaking_reviewer.feedback import voice as v
from speaking_reviewer.feedback.deepseek import FeedbackError
from speaking_reviewer.feedback.service import BUILDERS, TRIES, FeedbackChain, generate_feedback
from speaking_reviewer.feedback.templates import template_reply

ROOT = Path(__file__).resolve().parent.parent
NEEDED = 0.9  # of the provider's own first answers, for each rule
NEVER = "banned words"  # this one must hold in all of them: also promises and scores


class FakeClient:
    """Answers in the contract's shape without a network: the template's sentences as a provider's JSON."""

    name = "fake"

    def generate(self, data: FeedbackInput) -> FeedbackResult:
        r = template_reply(data)
        words = [{"id": i, "note": r.words[i]} for i, _ in v.sent_errors(data)]
        body = {"summary": r.summary, "strengths": r.strengths, "fixes": r.fixes, "words": words}
        return FeedbackResult(json.dumps(body, ensure_ascii=False), "template", provider="fake")


def load() -> list[tuple[dict, FeedbackInput]]:
    out = []
    for c in json.loads((ROOT / "golden" / "feedback.json").read_text(encoding="utf-8")):
        errors = [WordError(**e) for e in c["word_errors"]]
        scores = (c["accuracy"], c["fluency"], c["completeness"])
        out.append(
            (c, FeedbackInput(*scores, c["transcript"], c["reference_text"], errors, target_language=c["language"]))
        )
    return out


def provider_marks(raw: str, data: FeedbackInput) -> dict[str, bool]:
    """The provider's own answer, before anything is repaired."""
    try:
        reply = v.parse(raw)
    except ValueError:
        return {"schema": False}
    fields = [(reply.summary, v.SUMMARY_MAX, True)]
    fields += [(s, v.STRENGTH_MAX, True) for s in reply.strengths] + [(f, v.FIX_MAX, False) for f in reply.fixes]
    fields += [(n, v.NOTE_MAX, False) for n in reply.words.values()]
    found = set()
    for text, _, judges in fields:
        for sentence in v._sentences(text):
            found |= v.problems(sentence, data, judges=judges)
    wrong = {i for i, _ in v.sent_errors(data)}
    counts = 1 <= len(reply.strengths) <= v.MAX_STRENGTHS and 1 <= len(reply.fixes) <= v.MAX_FIXES
    said = " ".join([reply.summary, *reply.fixes])
    return {
        "schema": True,
        "length": counts and all(0 < len(text) <= limit for text, limit, _ in fields),
        NEVER: "banned" not in found and "score" not in found,
        "only the student's words": "other word" not in found,
        "agrees with the scores": "contradicts" not in found,
        "Arabic, no greeting": not found & {"not Arabic", "fixed phrase"},
        "a note for every word": set(reply.words) == wrong,
        "names a word to fix": not wrong or any(data.word_errors[i].word in said for i in wrong),
    }


def student_marks(case: dict, data: FeedbackInput, result: FeedbackResult) -> dict[str, bool]:
    """The text the student would read, whoever wrote it."""
    if case["level"] == v.UNHEARD:
        return {"fixed text": result.text == v.UNHEARD_TEXT and result.source == "template"}
    sentences = v._sentences(result.text)
    greeting = any(result.text.startswith(g) for g in v.GREETINGS[case["level"]])
    closing = any(result.text.endswith(c) for c in v.CLOSINGS[case["level"]])
    found = {p for s in sentences for p in v.problems(s, data)} - {"fixed phrase"}
    texts = [result.text, *result.explanations.values()]
    spoken = {e.word for e in data.word_errors if e.error_type == "insertion"}
    return {
        "level": v.level(data) == case["level"],
        "greeting and closing": greeting and closing,
        "length": 40 <= len(result.text) <= v.TEXT_MAX,
        "rules": not found,
        "western digits": not re.search("[٠-٩۰-۹]", " ".join(texts)),
        "whole sentences": all(t and t[-1] in ".!?؟…" for t in texts),
        "a note for every word": set(result.explanations)
        == {i for i, e in enumerate(data.word_errors) if e.error_type != "none"},
        "nothing the student said": not any(w in t for w in spoken for t in texts),
    }


def check(client, case: dict, data: FeedbackInput) -> dict:
    first, cost = [], 0

    class Watched:
        name = getattr(client, "name", "")

        def generate(self, data):
            nonlocal cost
            result = client.generate(data)
            first.append(result.text)
            cost += result.cost_micro_usd
            return result

    errors = []
    result = generate_feedback(data, FeedbackChain([Watched()], lambda _, code: errors.append(code) if code else None))
    return {
        "case": case,
        "provider": provider_marks(first[0], data) if first else {},
        "student": student_marks(case, data, result),
        "result": result,
        "errors": [e for e in errors if e != "bad_reply"],
        "tries": len(first),
        "cost": cost,
    }


def report(name: str, rows: list[dict]) -> tuple[str, bool]:
    asked = [r for r in rows if r["case"]["level"] != v.UNHEARD]
    lines, ok = [f"# Voice check: {name}", "", f"Voice {v.VERSION}, {len(rows)} made-up readings.", ""], True
    lines += ["## The provider's own first answer", ""]
    rules = list(dict.fromkeys(k for r in asked for k in r["provider"]))
    for rule in rules or ["schema"]:
        good = sum(r["provider"].get(rule, False) for r in asked)
        passed = good >= (1 if rule == NEVER else NEEDED) * len(asked)
        ok &= passed
        lines.append(f"- {'PASS' if passed else 'FAIL'} {rule}: {good} of {len(asked)}")
    failed_calls = sum(bool(r["errors"]) for r in asked)
    templates = sum(r["result"].source == "template" and name != "fake" for r in asked)
    ok &= failed_calls == 0
    lines.append(f"- {'PASS' if not failed_calls else 'FAIL'} calls that failed: {failed_calls}")
    lines += ["", "## What students would read", ""]
    for r in rows:
        if bad := [k for k, good in r["student"].items() if not good]:
            ok = False
            lines.append(f"- FAIL {r['case']['id']}: {', '.join(bad)}")
    clean = sum(all(r["student"].values()) for r in rows)
    cost = sum(r["cost"] for r in rows)
    lines += [
        f"- {'PASS' if clean == len(rows) else 'FAIL'} {clean} of {len(rows)} texts obey every rule",
        f"- {templates} came from the template because the provider had no usable answer in {TRIES} tries",
        f"- cost: {cost} micro-USD in total, {cost // max(1, len(asked))} per reading",
        "",
        f"**{'PASS' if ok else 'FAIL'}** (a person still has to read the texts below)",
        "",
        "## The texts",
        "",
    ]
    for r in rows:
        c = r["case"]
        scores = f"{c['accuracy']}/{c['fluency']}/{c['completeness']}"
        lines += [f"### {c['id']} ({c['level']}, {scores}): {c['about']}", "", f"> {c['reference_text']}", ""]
        lines += [r["result"].text, ""]
        lines += [f"- {c['word_errors'][i]['word']}: {n}" for i, n in sorted(r["result"].explanations.items())] + [""]
        if weak := [k for k, good in r["provider"].items() if not good]:
            lines += [f"_First answer broke: {', '.join(weak)}._", ""]
    return "\n".join(lines), ok


def main(args: list[str], out: Path = ROOT / "build") -> int:
    name = args[0] if len(args) == 1 else ""
    if name == "fake":
        client = FakeClient()
    elif name in BUILDERS:
        client = BUILDERS[name](Settings())
    else:
        print(f"usage: make voice-check PROVIDER={'|'.join([*BUILDERS, 'fake'])}", file=sys.stderr)
        return 2
    if client is None:
        print(
            f"AISR_{name.upper()}_API_KEY is not set (environment only)",
            file=sys.stderr,
        )
        return 2
    with ThreadPoolExecutor(4) as pool:
        rows = list(pool.map(lambda c: check(client, *c), load()))
    text, ok = report(name, rows)
    out.mkdir(exist_ok=True)
    path = out / f"voice-check-{name}.md"
    path.write_text(text + "\n", encoding="utf-8")
    print(text.split("## The texts")[0] + f"Texts to read: {os.path.relpath(path)}")
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except FeedbackError as exc:
        sys.exit(str(exc))
