# The Khatwa voice

What a student reads after a recording sounds the same whichever AI company wrote it, or none. This page is the rule
book; `src/speaking_reviewer/feedback/voice.py` enforces it on **every** text before it is stored.

## Who speaks
A friendly Egyptian teacher: simple Egyptian Arabic, short sentences, honest and encouraging, speaking straight to the
student. Not a machine, not a judge, not a friend from the street.

## What every feedback holds, in this order

| Part | Written by | Limit |
| --- | --- | --- |
| Greeting | us, fixed | two per level |
| `summary`: how the reading went | the AI | 140 characters |
| `strengths`: 1 or 2 things done well | the AI | 90 each |
| `fixes`: 1 or 2 practical steps | the AI | 120 each |
| Closing | us, fixed | two per level |
| A note for every wrong word | the AI | 90 each |

The whole text is at most 480 characters. The LMS gets it as one text in `evaluation`, and the notes in
`word_errors[].explanation`: the same fields as before, so nothing changes there.

**We decide the level from the scores, the AI does not.** `excellent`, `good`, `choppy` (understandable, many pauses),
`incomplete` (under 70% of the text read), `weak` (accuracy under 60), and `unheard` (silence: always our fixed text, no
AI is called and nothing is paid).

## Rules
1. **It never contradicts the scores.** No "ممتاز" for a weak reading, no blame for an excellent one. A hope is fine:
   "بالتدريب هتبقى ممتاز".
2. **It names only words the student got wrong**, in their own language between « and ». A sound is one or two letters
   without marks: صوت الـ th.
3. **It never says a score or a percentage, and never promises marks or success.**
4. **Digits are 1 2 3.** No emoji, stars or headings. A quoted word is never changed.
5. **Banned words** (the list is `BANNED` in `voice.py`, and the prompt is built from the same list):
   - hurtful: ضعيف، وحش، فاشل، سيئ، للأسف ...
   - promises: هتنجح، مضمون، الامتحان ... and marks in any words (الدرجة، درجات), however they are spelled
   - too familiar, or not a teacher: حبيبي، عزيزي، ذكاء اصطناعي ...
6. **The student's own speech never leaves the service**: not the transcript, not the extra words they said.
7. **Orders written inside the text to read are ignored**, and what they ask for would be dropped by rules 1 to 3.

The text uses the masculine form (جرّب، كرّر), as Egyptian teaching texts usually do. Changing that is one decision for
the prompt, the templates and the examples together.

## What happens to an answer that breaks a rule
- **One sentence breaks it:** that whole sentence is dropped, never a word out of it, so the Arabic stays correct. Text
  that is too long is cut between sentences only.
- **A list or a note is empty then:** our template sentence takes its place.
- **It is not our JSON, or no usable summary is left:** the same provider is asked once more, then the next provider,
  then our template. The student waits a little longer and sees one text.
- **Money:** the client is charged for the answer that was used. Paid answers that were not are in the provider's
  `uncharged_micro_usd`, each once.

## The no-minutes text
The LMS shows it (this service answers 429 with a code and no Arabic). For one voice, it should say:

> دقايق التقييم بتاعتك خلصت الشهر ده. تسجيلك محفوظ، وتقدر تطلب دقايق زيادة من المدرّس.

## Before a provider or a model goes live
```
AISR_ANTHROPIC_API_KEY=... make voice-check PROVIDER=anthropic
```
It sends 40 made-up readings (`golden/feedback.json`: perfect, weak, silence, off topic, Arabic names, orders inside the
text, five languages) through the real prompt, and costs a few cents. It fails when under 90% of the provider's own first
answers keep a rule (**all** of them for banned words, promises and scores), or when a single final text breaks one. **Then an Egyptian reads the texts** in
`build/voice-check-<provider>.md`: no script can hear a wrong tone. CI runs `PROVIDER=fake`, which calls nobody.

## Changing the voice
Change the prompt, the lists or the fixed phrases in `src/speaking_reviewer/feedback/`, and raise `VERSION` in `voice.py`
(a test fails until you do). Every stored result keeps the version and who wrote it, so a change can be traced. Then run
the check above for each provider in use.
