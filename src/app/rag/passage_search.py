"""Keyword search over the text of one contract.

The contract is cut into passages (a numbered clause, or a paragraph) and the
passages are ranked against the query with BM25. There is no model and no
database: the same contract text the brief is built from is searched, so the
passages a caller gets back are passages the brief can cite.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass

_TOKEN = re.compile(r"[a-z0-9]+")
_CLAUSE_HEADING = re.compile(r"^\d+(?:\.\d+)*\.?\s+\S")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_MAX_PASSAGE_CHARS = 600
_K1 = 1.5
_B = 0.75

_STOPWORDS = frozenset(
    "a an and are as at be by for from has have in is it of on or that the this to under was were what when which who will with".split()
)


@dataclass(frozen=True)
class Passage:
    index: int
    heading: str | None
    text: str


@dataclass(frozen=True)
class ScoredPassage:
    passage: Passage
    score: float


def split_passages(text: str) -> list[Passage]:
    """Cut contract text into passages. Wrapped lines are joined with a space."""
    blocks: list[tuple[str | None, list[str]]] = []
    heading: str | None = None
    lines: list[str] = []

    def flush() -> None:
        if lines:
            blocks.append((heading, list(lines)))
            lines.clear()

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            flush()
            continue
        if _CLAUSE_HEADING.match(line) and line.upper() == line:
            flush()
            heading = line
            continue
        lines.append(line)
    flush()

    passages: list[Passage] = []
    for block_heading, block_lines in blocks:
        for chunk in _pack(" ".join(block_lines)):
            passages.append(Passage(index=len(passages), heading=block_heading, text=chunk))
    return passages


def _pack(paragraph: str) -> list[str]:
    if len(paragraph) <= _MAX_PASSAGE_CHARS:
        return [paragraph]
    chunks: list[str] = []
    current = ""
    for sentence in _SENTENCE_END.split(paragraph):
        if current and len(current) + 1 + len(sentence) > _MAX_PASSAGE_CHARS:
            chunks.append(current)
            current = sentence
        else:
            current = f"{current} {sentence}".strip()
    if current:
        chunks.append(current)
    return chunks


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall(text.lower())


def search_passages(text: str, query: str, top_k: int = 5) -> list[ScoredPassage]:
    """Return the `top_k` passages that match `query`, best first. A passage with no matching term is left out."""
    passages = split_passages(text)
    if not passages:
        return []

    query_terms = [t for t in _tokens(query) if t not in _STOPWORDS] or _tokens(query)
    if not query_terms:
        return []

    # A passage is searched together with its heading, so "liability" finds clause 4.
    documents = [_tokens(f"{p.heading or ''} {p.text}") for p in passages]
    counts = [Counter(doc) for doc in documents]
    average_length = sum(len(doc) for doc in documents) / len(documents)
    total = len(documents)

    scored: list[ScoredPassage] = []
    for passage, doc, term_counts in zip(passages, documents, counts, strict=True):
        score = 0.0
        for term in set(query_terms):
            frequency = term_counts.get(term, 0)
            if not frequency:
                continue
            containing = sum(1 for c in counts if term in c)
            idf = math.log(1 + (total - containing + 0.5) / (containing + 0.5))
            norm = frequency + _K1 * (1 - _B + _B * len(doc) / average_length)
            score += idf * frequency * (_K1 + 1) / norm
        if score > 0:
            scored.append(ScoredPassage(passage=passage, score=round(score, 4)))

    scored.sort(key=lambda item: (-item.score, item.passage.index))
    return scored[:top_k]
