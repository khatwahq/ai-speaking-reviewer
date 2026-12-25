"""A provider's answer in the contract's shape, for the tests."""

import json

SUMMARY = "الجملة مفهومة في أغلبها."


def reply(summary=SUMMARY, strengths=("سرعتك مناسبة.",), fixes=("كرّر النص بصوت عالي.",), notes=None, **more) -> str:
    words = [{"id": i, "note": n} for i, n in (notes or {}).items()]
    body = {"summary": summary, "strengths": list(strengths), "fixes": list(fixes), "words": words} | more
    return json.dumps(body, ensure_ascii=False)
