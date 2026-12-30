# Correct pronunciation and rhythm: the contract

**Section 1 (the teacher's recording) is built**; sections 2 and 3 are a proposal, not built yet (owner's request,
27 Dec; screens 66 to 69). A teacher may add three things to a Speaking
question: a recording of the sentence read well, marks for pauses and links, and notes on how a word is said. All are
optional and off by default: a question without them works exactly as today, and costs the same.

The JSON shapes are in [pronunciation.schema.json](pronunciation.schema.json). A ready-made AI voice is not part of this.

## Who does what

| | The LMS | This service |
| --- | --- | --- |
| The teacher's recording | keeps it with the question and plays it, whole or one word | finds when each word starts and ends |
| Marks and word notes | keeps them with the question, draws them | compares the student's pauses with the marks; gives the notes back with the wrong words |
| When a student sees them (screen 66, part 3) | decides | does not know |
| Sentences like "You paused correctly after *like*" | writes them from `rhythm[]`, in the student's language | sends only the facts |

## Numbering the words
Both sides count the same way: split `reference_text` at white space; a piece without a letter or a digit is not a word
and gets no number. The first word is 0. Punctuation stays on its word.

`I would like to book a table for two, please.` has **10** words: `I` 0, `like` 2, `table` 6, `for` 7, `two,` 8, `please.` 9.

Today `word_errors[].index` counts the words as Azure returns them. For almost every text that is the same number; for a
word that Azure splits (`well-known`) it is not. The build changes it to this rule for every new result.

## 1. The teacher's recording: `POST /v1/references` (multipart) -> 202
**Built.** [API.md](API.md) says how it behaves in detail.

Fields: `audio` (the same rules as a student's recording: WAV PCM16, 16 kHz, mono, at most 2 MiB and 30 s of speech),
`reference_id` (your idempotency key, 1 to 128 characters: a new recording or a changed text needs a new one),
`reference_text`, `locale`. The LMS converts an uploaded MP3 or M4A in the browser, as it does for students.

`GET /v1/references/{id}` answers with the same object:
```json
{
  "id": "5d3c1c0e-6a53-4a55-9a0e-0d6f0a1f2b33",
  "reference_id": "q-812-v3",
  "status": "done",
  "locale": "en-US",
  "duration_ms": 4000,
  "words": [
    {"index": 0, "word": "I", "start_ms": 240, "end_ms": 380},
    {"index": 1, "word": "would", "start_ms": 390, "end_ms": 610},
    {"index": 2, "word": "like", "start_ms": 620, "end_ms": 900}
  ],
  "error": ""
}
```
(`words` is shortened here; there is always one entry per word of the text.)

- `status`: `queued`, `done` or `failed`, as for assessments. Usually a few seconds; the teacher can save the question meanwhile.
- Times are in **the file that was sent**, silence at the start included, so the LMS can play a word from its own copy.
- A word that was not found has `start_ms` and `end_ms` `null`: hide its play button and tell the teacher.
- `failed` codes: `no_speech`; `does_not_match` (fewer than half of the words were found: probably another sentence);
  `not_available` (given up after several tries: send it again with a new `reference_id`).
  The question still works, with marks and notes only.
- **429** `tenant_quota_exceeded`: as for a student's recording.

**How the times are found:** the same Azure call that scores students, with the text given. It returns every word with its
start and length, already matched to the text, for all 33 locales. Plain speech recognition would cost the same and
could hear other words than the text.

## 2. The marks and notes: a new field on `POST /v1/assessments`
`rhythm` (optional): a JSON object as a string, at most 32 KiB.
```json
{
  "marks": [
    {"after": 2, "mark": "short_pause"},
    {"after": 6, "mark": "link"},
    {"after": 8, "mark": "long_pause"},
    {"after": 9, "mark": "end"}
  ],
  "notes": [
    {"index": 6, "hint": "TAY-bul", "ipa": "ˈteɪ.bəl", "syllables": ["ta", "ble"], "stress": 0}
  ],
  "count_in_fluency": false
}
```

| Field | Rule |
| --- | --- |
| `marks[].after` | the number of the word before the mark; one mark per place |
| `marks[].mark` | `short_pause` \|, `long_pause` ‖, `link` ‿, `end` •. After the last word only `end` |
| `notes[].index` | the word; one note per word, and at least one of the fields below |
| `hint`, `ipa` | at most 40 and 60 characters; `ipa` without the slashes |
| `syllables`, `stress` | the word cut into parts, and the number of the stressed part. Together they spell the word without its punctuation |
| `count_in_fluency` | "Count pauses as part of fluency". Default `false` |

**A student's recording is never refused because of `rhythm`.** If it is not valid, the recording is marked as if it were
not there and the result says why in `rhythm_error`. (The LMS gives a recording up on any 422, so a teacher's typing
error must not become one.) The first request for an `attempt_id` counts; sending it again with other marks changes nothing.

### Checking before the teacher saves: `POST /v1/rhythm/check` -> 200
Body `{reference_text, rhythm}`. Free, calls nobody, saves nothing. Answers with the numbered words and every problem:
```json
{
  "words": ["I", "would", "like", "to", "book", "a", "table", "for", "two,", "please."],
  "errors": [{"path": "marks[0].after", "code": "no_such_word"}]
}
```
Codes: `no_such_word`, `repeated`, `unknown_mark`, `only_end_here`, `empty_note`, `too_long`, `syllables_do_not_match`,
`no_such_syllable`, `wrong_type`, `too_big`. An empty list means the marks can be saved.

## 3. The result: new fields in `GET /v1/assessments/{id}`
They stand at the top level, beside `scores`. For the student of screen 68:
```json
{
  "rhythm": [
    {"index": 2, "mark": "short_pause", "status": "matched", "pause_ms": 310},
    {"index": 6, "mark": "link", "status": "unexpected", "pause_ms": 420},
    {"index": 8, "mark": "long_pause", "status": "missed", "pause_ms": 60},
    {"index": 9, "mark": "end", "status": "matched", "pause_ms": null}
  ],
  "rhythm_score": 33,
  "rhythm_error": "",
  "fluency_without_rhythm": null,
  "word_errors": [
    {
      "word": "table", "type": "mispronunciation", "index": 6, "explanation": "...",
      "note": {"index": 6, "hint": "TAY-bul", "ipa": "ˈteɪ.bəl", "syllables": ["ta", "ble"], "stress": 0}
    }
  ]
}
```
**As built** (30 Dec), after the owner's wish for pauses without marks too: `rhythm` always has one item per word, also with
`azure_break`, and `rhythm_version` stands beside it ([API.md](API.md)). A place without a mark has `mark: null`; with the
teacher's marks it has `status: null` and is not counted. Without marks, or when they are not valid, the punctuation of the
text is used instead. `rhythm` is `null` only when the words could not be matched to the text.

### How a mark is judged
We measure the silence between the end of one word and the start of the next, from the word times that Azure already
sends with every score.

| Mark | `matched` | otherwise |
| --- | --- | --- |
| `short_pause`, and `end` inside the text | 200 ms or more | `missed` |
| `long_pause` | 400 ms or more | `missed`; `pause_ms` shows that a shorter pause was made |
| `link` | under 200 ms | `unexpected` |
| `end` after the last word | the last word was read | `missed` |

- **`status: null` means "cannot say"**: a word beside the mark was not read, or something was said in between. Never shown as a mistake.
- `rhythm_score` = matched out of the marks that were judged, 0 to 100. **The `end` after the last word is not
  counted**: that is why screen 68 says "1 of 3" with four marks. `null` when nothing could be judged.
- 200 and 400 ms are settings and a first guess. They need about 20 real recordings and a teacher's ear before a mark depends on them.
- A pause in a place without a mark is not reported; Azure's fluency already sees it.

### Counting it in fluency
Only with `count_in_fluency: true`: `scores.fluency` becomes half Azure's fluency and half `rhythm_score` (the share is a
setting), and `fluency_without_rhythm` keeps Azure's own number, so the change can always be seen and undone. With
nothing judged, fluency stays as Azure gave it. `scores.overall` is never changed; the LMS does not use it for marks.

**Not built yet: the feedback text** may name a pause the student missed, as on screen 68. The AI gets the missed marks, never the
teacher's notes or recording. This raises the voice version ([KHATWA_VOICE.md](KHATWA_VOICE.md)).

## Money and limits

| | Provider cost | The client's minutes |
| --- | --- | --- |
| Marks, notes, rhythm result | nothing: no extra call | nothing |
| One teacher's recording | as one student's recording ($1 an hour: 4 s is about $0.001). No AI text | its seconds, from the client's pool and from no student |

- The teacher's recording gets its own row in the usage ledger (append-only), marked as `reference`. Reports of
  students and attempts leave it out; minutes and costs count it.
- On the free Azure tier it takes from the same 280 minutes and the same single place in the line. Students go first.
- Recordings are kept, as students' are; nothing is deleted.

## Order of release
1. This service first. An older version silently ignores `rhythm`: marks would show and never be judged.
2. Then the LMS. It knows that the service is new enough when `POST /v1/rhythm/check` does not answer 404.

## Questions for the review
1. **Pauses from word times, not from Azure's own pause detection** (the note asked for that one). Azure's works in en-US only,
   costs 30% more for each attempt, gives probabilities, and cannot know the teacher's marks. Word times cost nothing
   more and work in every language of the academy. My advice: word times.
2. **"You said *teble*" (screen 68).** Azure does not write a wrong word the way it sounded. It can give the sounds
   (`tɛbəl`), in en-US only, and I have not seen it from the interface we use. My advice: hide that line for now, and
   try it with the first real calls. Letting the AI guess would show a student something they never said.
3. **Stress is shown, not scored.** Azure gives no verdict on which syllable was stressed. The screens do not claim one.
4. **Who pays for the teacher's recording?** As written: the client's pool, a few seconds per question.
5. **Screen 66 says "9 words"** for this sentence; it has 10. The LMS should show the real count.

**Not verified:** no real call was made. That Azure's word times are exact enough to judge 200 ms must be shown with real
recordings first; until then I advise to keep "count in fluency" off for every client.
