"""Lightweight local TF-IDF + tag retriever over the use-case catalog (zero heavy ML deps).

The proposal agent uses the top matches as grounding when it devises use cases.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.schemas import ClientType, UseCaseRecord

KB_DIR = Path(__file__).resolve().parent.parent / "knowledge_base"
USE_CASES_PATH = KB_DIR / "use_cases.json"

_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9+-]*")
_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "into", "our", "your",
        "are", "was", "have", "has", "need", "want", "using", "use", "across", "about",
        "more", "than", "over", "per", "month", "monthly", "team", "users", "days",
    }
)


def _tokenize(text: str) -> list[str]:
    return [t for t in _TOKEN_RE.findall((text or "").lower()) if len(t) >= 2 and t not in _STOPWORDS]


@lru_cache(maxsize=1)
def get_use_case_catalog() -> tuple[UseCaseRecord, ...]:
    raw = json.loads(USE_CASES_PATH.read_text(encoding="utf-8"))
    return tuple(UseCaseRecord.model_validate(item) for item in raw)


def get_use_case_map() -> dict[str, UseCaseRecord]:
    return {uc.id: uc for uc in get_use_case_catalog()}


def _build_query_text(submission: dict[str, Any]) -> str:
    parts: list[str] = []
    for key, val in submission.items():
        if val is None:
            continue
        if isinstance(val, list):
            parts.extend(str(v) for v in val)
        else:
            parts.append(str(val))
    return " ".join(parts)


def retrieve_use_cases(
    query_text: str,
    client_type: ClientType,
    top_k: int = 6,
) -> list[tuple[UseCaseRecord, float]]:
    """Rank use cases from knowledge_base/use_cases.json via pure-Python TF-IDF + tag overlap."""
    catalog = list(get_use_case_catalog())
    docs_tokens: list[list[str]] = []
    for uc in catalog:
        doc_str = f"{uc.name} {uc.summary} {' '.join(uc.tags)} {' '.join(uc.components)}"
        docs_tokens.append(_tokenize(doc_str))

    num_docs = len(docs_tokens)
    df: Counter[str] = Counter()
    for toks in docs_tokens:
        for term in set(toks):
            df[term] += 1

    query_tokens = _tokenize(query_text)
    query_counts = Counter(query_tokens)
    query_lower = (query_text or "").lower()

    scored: list[tuple[UseCaseRecord, float]] = []
    for idx, uc in enumerate(catalog):
        doc_counts = Counter(docs_tokens[idx])
        doc_len = max(1, len(docs_tokens[idx]))
        score = 0.0

        # TF-IDF term score
        for term, q_tf in query_counts.items():
            if term in doc_counts:
                idf = math.log((num_docs + 1) / (df[term] + 1)) + 1.0
                score += (doc_counts[term] / doc_len) * idf * (1.0 + 0.25 * min(q_tf, 3))

        # Exact multi-word or single-word tag boost
        for tag in uc.tags:
            if tag.lower() in query_lower:
                score += 0.65

        # Audience alignment boost
        if client_type in uc.audience:
            score += 0.35
        else:
            score *= 0.6

        scored.append((uc, round(score, 4)))

    scored.sort(key=lambda pair: (-pair[1], pair[0].id))
    return scored[:top_k]

