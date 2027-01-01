"""The first real recording, step by step, with what to do about each failure. Part 6 of docs/DEPLOY_1JAN.md runs it.

It works with the image from v1.0.1 on, makes the same calls as a worker, with the server's own keys, and charges no
client. It never prints a key. Exit code 0: everything a student needs works. The last lines are Azure's raw answer:
send them to the AI session either way.
"""

import contextlib
import json
import logging
import sys
import time

import httpx

from speaking_reviewer import uncharged
from speaking_reviewer.config import Settings, get_settings
from speaking_reviewer.feedback import FeedbackInput
from speaking_reviewer.feedback.anthropic_client import AnthropicFeedbackClient
from speaking_reviewer.feedback.deepseek import FeedbackError
from speaking_reviewer.feedback.service import in_our_voice
from speaking_reviewer.pipeline import scores
from speaking_reviewer.providers import get_provider
from speaking_reviewer.providers.audio import AudioError, decode_header, prepare_audio
from speaking_reviewer.providers.base import ProviderError

# Where else a key may belong. Asking is free: Microsoft only says whether it knows the key there.
REGIONS = (
    "southafricanorth", "uaenorth", "westeurope", "northeurope", "francecentral", "germanywestcentral", "swedencentral",
    "switzerlandnorth", "uksouth", "italynorth", "qatarcentral", "eastus", "eastus2", "centralus", "westus", "westus2",
)  # fmt: skip
SLOW_SECONDS = {"azure": 15, "claude": 6}


class Failed(Exception):
    """One step did not work: what happened, and what to do."""


class Recorder(httpx.BaseTransport):
    """Passes Azure's calls through and keeps the last answer."""

    def __init__(self, inner: httpx.BaseTransport | None = None) -> None:
        self.given = inner
        self.inner = inner or httpx.HTTPTransport()
        self.last: httpx.Response | None = None

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.last = None
        response = self.inner.handle_request(request)
        response.read()
        self.last = response
        return response


def check_settings(s: Settings) -> str:
    free, paid = s.azure_speech_tier != "S0", s.azure_speech_tier != "F0"
    needed = [
        ("AISR_AZURE_SPEECH_REGION", s.azure_speech_region, True),
        ("AISR_AZURE_SPEECH_KEY_FREE", s.azure_speech_key_free, free),
        ("AISR_AZURE_SPEECH_KEY", s.azure_speech_key, paid),
        ("AISR_ANTHROPIC_API_KEY", s.anthropic_api_key, True),
    ]
    if missing := [name for name, value, wanted in needed if wanted and not value]:
        raise Failed(f"empty in deploy/.env: {', '.join(missing)}. Type them in, then `aic up -d`.")
    for name, value, _ in needed:
        if value != value.strip() or " " in value or value.startswith(('"', "'")):
            raise Failed(f"{name} has a space or a quotation mark in it. Type it again without, then `aic up -d`.")
    return f"tier {s.azure_speech_tier}, region {s.azure_speech_region}, model {s.anthropic_model}"


def check_recording(wav: bytes) -> str:
    try:
        info = decode_header(wav)
        _, ms = prepare_audio(wav)
    except AudioError as exc:
        raise Failed(f"{exc}. Make it again with the `say` or `ffmpeg` line of the guide.") from None
    return f"{info.sample_rate} Hz, {info.channels} channel, {ms / 1000:.1f} s of speech"


def _knows_key(http: httpx.Client, region: str, key: str) -> bool | None:
    """Does Azure know this key in this region? None: no such address, or no answer."""
    try:
        url = f"https://{region}.api.cognitive.microsoft.com/sts/v1.0/issueToken"
        status = http.post(url, headers={"Ocp-Apim-Subscription-Key": key, "Content-Length": "0"}).status_code
    except httpx.HTTPError:
        return None
    return status == 200 if status in (200, 401, 403) else None


def check_azure_key(s: Settings, transport: httpx.BaseTransport | None) -> str:
    keys = [("AISR_AZURE_SPEECH_KEY_FREE", s.azure_speech_key_free)] if s.azure_speech_tier != "S0" else []
    keys += [("AISR_AZURE_SPEECH_KEY", s.azure_speech_key)] if s.azure_speech_tier != "F0" else []
    with httpx.Client(timeout=10, transport=transport) as http:
        for name, key in keys:
            known = _knows_key(http, s.azure_speech_region, key)
            if known:
                continue
            if elsewhere := next((r for r in REGIONS if r != s.azure_speech_region and _knows_key(http, r, key)), None):
                raise Failed(
                    f"{name} is a good key, but of region {elsewhere}. Set AISR_AZURE_SPEECH_REGION={elsewhere} in "
                    "deploy/.env, then `aic up -d`. (With tier auto both keys must be of one region.)"
                )
            if known is None:
                raise Failed(
                    f"no answer from Azure in region {s.azure_speech_region!r}. Is the name right (southafricanorth)? "
                    "If it is, the server cannot reach Azure: `curl -sI https://portal.azure.com` must answer."
                )
            raise Failed(
                f"Azure does not know {name}. Copy KEY 1 again from the Speech resource, 'Keys and Endpoint', into "
                "deploy/.env, then `aic up -d`. A new resource can need a few minutes."
            )
    return "Azure knows the key in this region"


def _azure_problem(s: Settings, wav: bytes, text: str, exc: ProviderError, seen: Recorder) -> str:
    status = seen.last.status_code if seen.last is not None else None
    if status is None:
        if "used up" in str(exc):
            return "the free minutes of this month are used up. Use the S0 key: part 9 of the guide."
        if "busy" in str(exc):
            return "another free call is running. Wait a minute and run this again."
        return (
            f"no answer: {exc}. Run it again. If it stays: AISR_AZURE_TIMEOUT_SECONDS or "
            "AISR_AZURE_SPEECH_ENDPOINT (part 6, 'Fixes without new code')."
        )
    if status == 429:
        return (
            "Azure takes no more calls now. Wait a minute and run this again; twice in a row: use the S0 key (part 9)."
        )
    if status in (401, 403):  # the key itself was fine a moment ago: does it work without the pronunciation scoring?
        free = s.azure_speech_tier != "S0"
        url = (
            f"https://{s.azure_speech_region}.stt.speech.microsoft.com/speech/recognition/conversation/"
            "cognitiveservices/v1?language=en-US&format=detailed"
        )
        headers = {
            "Ocp-Apim-Subscription-Key": s.azure_speech_key_free if free else s.azure_speech_key,
            "Content-Type": "audio/wav; codecs=audio/pcm; samplerate=16000",
        }
        try:
            with httpx.Client(timeout=20, transport=seen.given) as http:
                plain = http.post(url, headers=headers, content=prepare_audio(wav)[0])
        except httpx.HTTPError as problem:
            return f"HTTP {status}, and asking Azure again failed ({type(problem).__name__}). Run this again."
        if plain.status_code == 200:
            return (
                "the key works for plain speech but not for pronunciation scoring: this tier does not allow it. "
                "Use the S0 key (part 9)."
            )
        return (
            f"HTTP {status}: the key is right but may not be used now: its quota is used up, or the resource is "
            "disabled. Use the S0 key (part 9)."
        )
    if status == 400:
        return "HTTP 400: Azure does not accept our request. This needs a fix by us: send everything below."
    if status == 404:
        return "HTTP 404: wrong address. Send everything below; the fix is AISR_AZURE_SPEECH_ENDPOINT (part 6)."
    if status >= 500:
        return (
            f"HTTP {status}: trouble at Azure. Wait 5 minutes and run this again. Students' recordings would wait too."
        )
    if "could not recognize speech" in str(exc):
        return "Azure heard no speech. Play the file: is it loud enough, and is it English? Then record it again."
    return f"Azure answered, but not as we expect ({exc}). This needs a fix by us: send everything below."


def check_scoring(s: Settings, wav: bytes, text: str, seen: Recorder):
    provider = get_provider(settings=s)
    for one in (provider, getattr(provider, "free", None), getattr(provider, "paid", None)):
        if hasattr(one, "_transport"):
            one._transport = seen
    try:
        result = provider.assess(wav, "wav", text, "en-US")
    except ProviderError as exc:
        uncharged.record("azure_speech", "connection_test", exc.cost_micro_usd)
        raise Failed(_azure_problem(s, wav, text, exc, seen)) from None
    uncharged.record("azure_speech", "connection_test", result.raw_cost_micro_usd)
    return result


def _claude_problem(s: Settings, exc: FeedbackError, client) -> str:
    if exc.code in ("not_found", "rejected"):
        try:
            names = [m.id for m in client._sdk.models.list(limit=100).data if "haiku" in m.id]
        except Exception:
            names = []
        listed = f" This key may use: {', '.join(names)}." if names else ""
        return (
            f"Anthropic refuses the request ({exc}), model {s.anthropic_model}.{listed} If the model is not in that "
            "list, set AISR_ANTHROPIC_MODEL in deploy/.env, then `aic up -d`. If it is: send everything here."
        )
    return {
        "auth": "wrong Anthropic key. Copy it again from the Console into deploy/.env, then `aic up -d`.",
        "no_credit": "the Anthropic account has no credit. Top up in the Console.",
        "rate_limited": "too many calls for this account now. Wait a minute and run this again.",
        "timeout": "Claude took too long. Run it again. If it stays: AISR_FEEDBACK_TIMEOUT_SECONDS (part 6).",
        "network": "the server cannot reach api.anthropic.com. Run it again; then check the server's network.",
        "server_error": "trouble at Anthropic. Wait 5 minutes and run this again.",
        "bad_reply": "Claude answered, but the text breaks our rules. Run it again; twice in a row: send all of this.",
    }.get(exc.code, f"{exc}. Send everything here.") + " Students would get our fixed text meanwhile."


def check_feedback(s: Settings, text: str, result, client=None):
    client = client or AnthropicFeedbackClient.from_settings(s)
    given = scores(result)
    data = FeedbackInput(given["accuracy"], given["fluency"], given["completeness"], result.transcript, text)
    try:
        answer = client.generate(data)
        uncharged.record("anthropic", "connection_test", answer.cost_micro_usd)
        return in_our_voice(data, answer)
    except FeedbackError as exc:
        if exc.code != "bad_reply":
            uncharged.record("anthropic", "connection_test", exc.cost_micro_usd)
        raise Failed(_claude_problem(s, exc, client)) from None


def run(
    s: Settings, wav: bytes, text: str, transport: httpx.BaseTransport | None = None, claude=None, say=print
) -> bool:
    seen, ok, result = Recorder(transport), True, None

    def step(number: int, name: str, work, limit: float | None = None):
        nonlocal ok
        start = time.monotonic()
        try:
            out = work()
        except Failed as exc:
            ok = False
            say(f"{number}. {name}: FAILED\n   {exc}")
            return None
        took = time.monotonic() - start
        slow = f"  SLOW: {took:.0f} s, tell the AI session" if limit and took > limit else ""
        say(f"{number}. {name}: ok{f' ({out})' if isinstance(out, str) else f' ({took:.1f} s)'}{slow}")
        return out

    ready = step(1, "Settings", lambda: check_settings(s)) and step(2, "Recording", lambda: check_recording(wav))
    if ready and step(3, "Azure key and region", lambda: check_azure_key(s, transport)):
        result = step(4, "Azure scores the recording", lambda: check_scoring(s, wav, text, seen), SLOW_SECONDS["azure"])
    if result is not None:
        given = scores(result)
        say(f"   heard: {result.transcript}")
        say(f"   accuracy {given['accuracy']}, fluency {given['fluency']}, completeness {given['completeness']}")
        if given["completeness"] < 50 or given["accuracy"] < 40:
            say("   LOW: is the text exactly what was said? If it is, send everything below.")
        feedback = step(
            5, "Claude writes the feedback", lambda: check_feedback(s, text, result, claude), SLOW_SECONDS["claude"]
        )
        if feedback is not None:
            say(f"   {feedback.text}")
    say("\nALL OK" if ok else "\nNOT READY: do what the FAILED line says, then run the same command again")
    if seen.last is not None:
        body = seen.last.text
        for key in filter(None, (s.azure_speech_key, s.azure_speech_key_free, s.anthropic_api_key)):
            body = body.replace(key, "***")
        with contextlib.suppress(ValueError):
            body = json.dumps(json.loads(body), ensure_ascii=False)
        say(f"\nAzure's answer (HTTP {seen.last.status_code}), for the AI session:\n{body[:20000]}")
    return ok


def main(argv: list[str]) -> int:
    logging.disable(logging.CRITICAL)  # the steps say it in plain words
    if len(argv) != 2:
        print('usage: first_recording.py RECORDING.wav "THE TEXT THAT IS READ"', file=sys.stderr)
        return 2
    with open(argv[0], "rb") as handle:
        wav = handle.read()
    return 0 if run(get_settings(), wav, argv[1]) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
