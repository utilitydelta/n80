import time

import random

import pytest

from n80 import profile
from n80.chunks import split


def words(rng, chars):
    out = []
    while sum(map(len, out)) < chars:
        out.append(rng.choice(["seal ", "batch\n", "quorum. ", "\n\n", "# Heading\n", "x" * 90 + " ", "é"]))
    return "".join(out)


@pytest.mark.parametrize("seed", range(40))
def test_every_character_is_in_a_chunk_that_knows_its_line(seed):
    rng = random.Random(seed)
    text = words(rng, rng.choice([1, 1499, 1501, 9000]))
    covered = set()
    for chunk in split(text):
        at = sum(len(line) for line in text.splitlines(keepends=True)[:chunk.line - 1])
        at = text.index(chunk.text, at)
        assert text.count("\n", 0, at) + 1 == chunk.line
        assert 0 < len(chunk.text) <= profile.CHUNK_CHARS
        covered.update(range(at, at + len(chunk.text)))
    assert all(text[i].isspace() for i in set(range(len(text))) - covered)


@pytest.mark.parametrize("name, text, expected", [
    ("blank file", " \n\n", []),
    ("leading blank lines do not shift the line", "\n\nhello", [(3, "")]),
    ("a chunk that opens on a heading is under it", "# One\nbody", [(1, "One")]),
    ("a comment in a code fence is not a heading", "# Real\n```\n# not me\n```\n" + "a " * 900, [(1, "Real"), (5, "Real")]),
    ("no break point at all", "x" * 2000, [(1, ""), (1, "")]),
])
def test_line_and_heading(name, text, expected):
    assert [(c.line, c.heading) for c in split(text)] == expected, name


def test_a_chunk_never_opens_in_the_middle_of_a_word():
    text = " ".join(f"word{i}" for i in range(2000))
    assert all(c.text.startswith("word") for c in split(text))


def test_a_heading_full_of_spaces_does_not_hang_the_only_worker():
    began = time.monotonic()
    split("# a" + " " * 20_000 + "b\n")
    assert time.monotonic() - began < 1


@pytest.mark.parametrize("line, title", [("## Plain", "Plain"), ("# Closed ##  ", "Closed"), ("#   Wide   gap ", "Wide   gap")])
def test_heading_text(line, title):
    assert split(f"{line}\n\nbody\n")[-1].heading == title
