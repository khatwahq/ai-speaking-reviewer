"""The provider's words laid over ours: a time never lands on the wrong word."""

import pytest

from speaking_reviewer.providers import WordResult
from speaking_reviewer.word_times import number, place, same_text, split


def heard(words):
    """`-word`: left out. `+word`: said, not in the text. The n-th entry starts at n * 100 and takes 50."""
    kinds = {"-": "Omission", "+": "Insertion"}
    return [
        WordResult(w.lstrip("-+"), 90, kinds.get(w[0], "None"), start_ms=n * 100, duration_ms=50)
        for n, w in enumerate(words.split())
    ]


def starts(text, words):
    return [w["start_ms"] for w in place(text, heard(words), 0, 100_000)]


def test_the_numbering():
    text = "I would like to book a table for two, please."
    assert len(split(text)) == 10 and split(text)[8] == "two,"
    assert split(" Well-known  - it's\n5 ... ! ") == ["Well-known", "it's", "5"]


@pytest.mark.parametrize(
    ("text", "words", "expected"),
    [
        ("The red fox.", "the red fox", [0, 100, 200]),
        ("The red fox.", "the +um -red fox", [0, None, 300]),
        ("A well-known man", "a well known man", [0, 100, 300]),
        ("A well-known man", "a well -known man", [0, None, 300]),  # half a word is not the word
        ("A - big - dog", "a big dog", [0, 100, 200]),
        ("I can not go", "i cannot go", [0, None, None, 200]),  # two of ours in one
        ("I have 5 books", "i have five books", [0, 100, 200, 300]),
        ("I have 21 books", "i have twenty one books", [0, 100, 200, 400]),
        ("5 cats and 6 dogs", "five cats and six dogs", [0, 100, 200, 300, 400]),
        ("See 5 6 cats", "see fifty six cats", [0, None, None, 300]),
        ("no no no stop", "no no stop", [None, None, None, 200]),  # which one is missing?
        ("the 5 the 6 the", "the five the six the", [0, 100, 200, 300, 400]),
        ("5 cats 6 cats run", "five cats run", [None, None, None, None, 200]),  # which cats?
        ("a b", "x y z", [None, None]),
        ("a b", "", [None, None]),
        ("It\u2019s caf\u00e9", "it's cafe\u0301", [0, 100]),
        ("\u4f60\u597d \u4e16\u754c\u3002", "\u4f60 \u597d \u4e16\u754c", [0, 200]),  # one entry per character
    ],
)
def test_where_each_word_starts(text, words, expected):
    assert starts(text, words) == expected


def test_a_word_of_several_ends_with_its_last_part():
    (word,) = place("well-known", heard("well known"), 1000, 1140)
    assert word == {"index": 0, "word": "well-known", "start_ms": 1000, "end_ms": 1140}  # never after the file's end


@pytest.mark.parametrize("missing", [{"start_ms": None}, {"duration_ms": None}, {"duration_ms": 0}])
def test_a_word_without_a_time_has_none(missing):
    times = {"start_ms": 0, "duration_ms": 50} | missing
    assert place("a", [WordResult("a", 90, "None", **times)], 0, 1000)[0]["start_ms"] is None


def test_a_long_text_of_numbers_is_placed_quickly():
    n = 400
    text = " ".join(f"{k} w{k}" for k in range(n))
    words = " ".join(f"number w{k}" for k in range(n))
    assert starts(text, words) == [100 * k for k in range(2 * n)]


@pytest.mark.parametrize(("words", "same"), [("a -b", True), ("a -b -c", False), ("+x +y", False), ("", False)])
def test_half_of_the_text(words, same):
    assert same_text(heard(words)) is same


@pytest.mark.parametrize(
    ("text", "heard", "numbers"),
    [
        ("the red fox", "the red fox", [0, 1, 2]),
        ("a well-known fact", "a well known fact", [0, 1, 1, 2]),  # one of ours, two of theirs
        ("I have 5 cats", "i have five cats", [0, 1, 2, 3]),
        ("yes - no", "yes no", [0, 1]),  # a dash is no word
        ("a b c", "a +um b c", [0, 1, 1, 2]),  # something said in between points at the next word
        ("a b", "a b +um", [0, 1, 2]),
        ("a well-known fact", "a +um well known +um fact", [0, 1, 1, 1, 2, 2]),
        ("can not go", "cannot go", [0, 2]),  # two of ours, one of theirs
    ],
)
def test_each_word_heard_gets_our_number(text, heard, numbers):
    words = [WordResult(w.lstrip("+"), 90, "Insertion" if w[0] == "+" else "None") for w in heard.split()]
    assert [index for index, _ in number(text, words)] == numbers


def test_a_number_that_is_a_guess_says_so():
    heard = [WordResult(w, 90, "None") for w in ("cannot", "go")]
    assert number("can not go", heard) == [(0, False), (2, True)]
    assert number("a", [WordResult(w, 90, "None") for w in ("x", "y", "z")])[-1][0] == 0  # never outside the text
