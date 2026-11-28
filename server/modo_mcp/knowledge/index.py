"""Searchable knowledge base of Modo code examples and verified API facts.

This is the project's answer to the core asymmetry with BlenderMCP: LLMs know
bpy well because the web is full of it, while Modo's API is thinly represented
in training data. Runtime command introspection covers "does this command
exist and what are its arguments"; this index covers "how is this actually
done in practice".

Four categories:
    script  fire-and-forget idioms (lx.eval chaining, layerservice queries)
    plugin  lxserv patterns (BasicCommand, listeners, treeviews, exporters)
    sdk     functions/classes from the bundled modo/ and lxu/ packages
    facts   curated, verified API notes (seeded from project CLAUDE.md files)

Pure stdlib BM25 -- no embedding model, no service dependency, and fast enough
that the whole corpus is searched per call. Embeddings can come later if
keyword recall proves insufficient.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Iterable

CATEGORIES = ("script", "plugin", "sdk", "facts")

_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]+")

# Modo identifiers are camelCase and dotted (poly.bevel, sITYPE_IMAGEMAP,
# childAtIndex). Splitting those into their parts is what makes a plain-English
# query like "find children of an item" reach childAtIndex at all.
_CAMEL_RE = re.compile(r"[A-Z]?[a-z]+|[A-Z]{2,}(?![a-z])|\d+")

_STOPWORDS = {
    "the", "a", "an", "and", "or", "of", "to", "in", "is", "it", "for", "on",
    "with", "as", "by", "this", "that", "from", "at", "be", "are", "was",
    "how", "do", "i", "you", "we", "can", "if", "not", "self", "def", "class",
    "import", "return", "none", "true", "false", "python",
}


def tokenize(text: str) -> list[str]:
    tokens: list[str] = []
    for match in _TOKEN_RE.findall(text):
        lowered = match.lower()
        if lowered not in _STOPWORDS and len(lowered) > 1:
            tokens.append(lowered)
        for part in _CAMEL_RE.findall(match):
            part = part.lower()
            if part != lowered and part not in _STOPWORDS and len(part) > 2:
                tokens.append(part)
    return tokens


@dataclass
class Document:
    doc_id: str
    category: str
    title: str
    source: str
    text: str
    qualified_name: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


class KnowledgeIndex:
    """BM25 over the corpus, with an exact-identifier fast path."""

    K1 = 1.4
    B = 0.72

    def __init__(self, documents: Iterable[Document] | None = None):
        self.documents: list[Document] = list(documents or [])
        self._postings: dict[str, dict[int, int]] = {}
        self._lengths: list[int] = []
        self._avg_length = 0.0
        if self.documents:
            self._build()

    def _build(self) -> None:
        self._postings.clear()
        self._lengths = []
        for position, doc in enumerate(self.documents):
            tokens = tokenize(f"{doc.title} {doc.qualified_name} {doc.text}")
            self._lengths.append(len(tokens) or 1)
            for token, count in Counter(tokens).items():
                self._postings.setdefault(token, {})[position] = count
        self._avg_length = (sum(self._lengths) / len(self._lengths)
                            if self._lengths else 1.0)

    def search(self, query: str, category: str | None = None,
               limit: int = 5) -> list[tuple[Document, float]]:
        if not self.documents:
            return []
        tokens = tokenize(query)
        if not tokens:
            return []

        total = len(self.documents)
        scores: dict[int, float] = {}
        for token in tokens:
            postings = self._postings.get(token)
            if not postings:
                continue
            idf = math.log(1 + (total - len(postings) + 0.5) / (len(postings) + 0.5))
            for position, freq in postings.items():
                length_norm = (1 - self.B
                               + self.B * self._lengths[position] / self._avg_length)
                scores[position] = scores.get(position, 0.0) + idf * (
                    freq * (self.K1 + 1) / (freq + self.K1 * length_norm))

        # Exact identifier match is a much stronger signal than term overlap:
        # asking for "childAtIndex" should not be outranked by prose that
        # merely mentions children a lot.
        #
        # Matching is done on dotted segments rather than as a substring,
        # because the natural way to name a method ("modo.Scene.items") omits
        # the module segment of its true qualified name
        # ("modo.scene.Scene.items") and so never matches as a substring.
        lowered = query.lower().strip()
        query_parts = [part for part in lowered.split(".") if part]
        for position, doc in enumerate(self.documents):
            if not lowered:
                break
            qualified = doc.qualified_name.lower()
            if lowered in (qualified, doc.title.lower()):
                scores[position] = scores.get(position, 0.0) + 25.0
            elif len(query_parts) > 1:
                doc_parts = qualified.split(".")
                if (doc_parts and query_parts[-1] == doc_parts[-1]
                        and _is_subsequence(query_parts, doc_parts)):
                    scores[position] = scores.get(position, 0.0) + 15.0
            elif query_parts and query_parts[0] == qualified.split(".")[-1]:
                scores[position] = scores.get(position, 0.0) + 12.0

        ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        results: list[tuple[Document, float]] = []
        for position, score in ranked:
            doc = self.documents[position]
            if category and doc.category != category:
                continue
            results.append((doc, score))
            if len(results) >= limit:
                break
        return results

    def get(self, qualified_name: str) -> Document | None:
        """Resolve a dotted name, tolerating omitted module segments."""
        target = qualified_name.strip().lower()
        for doc in self.documents:
            if doc.qualified_name.lower() == target:
                return doc
        for doc in self.documents:
            if doc.qualified_name.lower().endswith("." + target):
                return doc
        # "modo.Scene.items" for "modo.scene.Scene.items": the module segment
        # is routinely left out when naming a method, so match on segments.
        target_parts = [part for part in target.split(".") if part]
        if len(target_parts) > 1:
            for doc in self.documents:
                doc_parts = doc.qualified_name.lower().split(".")
                if (doc_parts and target_parts[-1] == doc_parts[-1]
                        and _is_subsequence(target_parts, doc_parts)):
                    return doc
        return None

    # -- persistence -------------------------------------------------------

    def save(self, path: Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "documents": [asdict(d) for d in self.documents]}
        path.write_text(json.dumps(payload), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "KnowledgeIndex":
        path = Path(path)
        if not path.is_file():
            return cls([])
        payload = json.loads(path.read_text(encoding="utf-8"))
        return cls(Document(**entry) for entry in payload.get("documents", []))

    def stats(self) -> dict[str, Any]:
        by_category = Counter(doc.category for doc in self.documents)
        return {"documents": len(self.documents),
                "by_category": dict(by_category),
                "unique_terms": len(self._postings)}


def snippet(doc: Document, max_lines: int = 120) -> str:
    lines = doc.text.splitlines()
    if len(lines) <= max_lines:
        return doc.text
    kept = "\n".join(lines[:max_lines])
    return f"{kept}\n... [{len(lines) - max_lines} more lines in {doc.source}]"


def _is_subsequence(needle: list[str], haystack: list[str]) -> bool:
    """True if every element of needle appears in haystack, in order."""
    iterator = iter(haystack)
    return all(part in iterator for part in needle)
