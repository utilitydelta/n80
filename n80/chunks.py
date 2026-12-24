"""Split text into overlapping chunks that know their line and heading."""

import re
from typing import NamedTuple

from n80.profile import CHUNK_CHARS, CHUNK_OVERLAP

_HEADING = re.compile(r"#{1,6}\s+(\S.*)")


class Chunk(NamedTuple):
    line: int
    heading: str
    text: str


def _headings(text: str) -> list[tuple[int, str]]:
    found, fenced = [], False
    for number, line in enumerate(text.split("\n"), 1):
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
        elif not fenced and (match := _HEADING.match(line)):
            found.append((number, match[1].rstrip().rstrip("#").rstrip()))
    return found


def _end(text: str, start: int) -> int:
    end = start + CHUNK_CHARS
    if end >= len(text):
        return len(text)
    for boundary in ("\n\n", "\n", ". ", " "):
        cut = text.rfind(boundary, start + CHUNK_CHARS // 2, end)
        if cut != -1:
            return cut + len(boundary)
    return end


def _word_start(text: str, start: int, end: int) -> int:
    if text[start - 1].isspace():
        return start
    match = re.compile(r"\s").search(text, start, end)
    return match.end() if match else start


def split(text: str) -> list[Chunk]:
    headings = _headings(text)
    chunks, start, counted, line, heading = [], 0, 0, 1, ""
    while True:
        end = _end(text, start)
        body = text[start:end]
        first = start + len(body) - len(body.lstrip())
        if body.strip():
            line += text.count("\n", counted, first)
            counted = first
            while headings and headings[0][0] <= line:
                heading = headings.pop(0)[1]
            chunks.append(Chunk(line, heading, body.strip()))
        if end == len(text):
            return chunks
        start = _word_start(text, end - CHUNK_OVERLAP, end)
