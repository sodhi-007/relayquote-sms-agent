"""Lightweight local TF-IDF + tag RAG retriever & LLM requirements analyzer (zero heavy ML deps)."""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

from app.llm_client import LLMClient
from app.schemas import (
    ClarifyingPlanResult,
    ClientType,
    RequirementsAnalysisResult,
    UseCaseRecord,
)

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


def analyze_requirements_submission(
    client_type: ClientType,
    submission: dict[str, Any],
    llm_client: Optional[LLMClient] = None,
) -> tuple[list[dict[str, Any]], RequirementsAnalysisResult]:
    """Run local TF-IDF retrieval + structured LLM analysis over a submitted requirements form."""
    query_text = _build_query_text(submission)
    retrieved_pairs = retrieve_use_cases(query_text, client_type=client_type, top_k=6)
    retrieved_records = [uc for uc, _ in retrieved_pairs]
    rag_matches = [
        {"id": uc.id, "name": uc.name, "complexity": uc.complexity, "score": score}
        for uc, score in retrieved_pairs
    ]

    client = llm_client or LLMClient()
    analysis = client.analyze_requirements(
        client_type=client_type,
        submission=submission,
        retrieved_use_cases=retrieved_records,
    )

    # Deterministically validate returned IDs against the real catalog (never allow hallucinated IDs)
    catalog_map = get_use_case_map()
    valid_selected: list[str] = []
    for uc_id in analysis.selected_use_case_ids:
        if uc_id in catalog_map and uc_id not in valid_selected:
            valid_selected.append(uc_id)

    desired_primary = 2 if client_type == "individual" else 3
    if not valid_selected:
        valid_selected = [uc.id for uc in retrieved_records[:desired_primary]]

    valid_additional: list[str] = []
    for uc_id in analysis.additional_use_case_ids:
        if uc_id in catalog_map and uc_id not in valid_selected and uc_id not in valid_additional:
            valid_additional.append(uc_id)
    for uc in retrieved_records:
        if len(valid_additional) >= 2:
            break
        if uc.id not in valid_selected and uc.id not in valid_additional:
            valid_additional.append(uc.id)

    questions = [q.strip() for q in analysis.clarifying_questions if q and q.strip()][:3]
    if not questions:
        questions = [
            "Roughly how many monthly requests/messages do you expect, and which 1-2 tools must integrate first?"
        ]

    sanitized = analysis.model_copy(
        update={
            "selected_use_case_ids": valid_selected,
            "additional_use_case_ids": valid_additional,
            "clarifying_questions": questions,
        }
    )
    return rag_matches, sanitized


def generate_org_clarifications(
    submission: dict[str, Any],
    confirmed_use_case_ids: list[str],
    llm_client: Optional[LLMClient] = None,
) -> ClarifyingPlanResult:
    """Second LLM analysis pass over filled org requirements + confirmed use cases."""
    catalog_map = get_use_case_map()
    confirmed = [catalog_map[uid] for uid in confirmed_use_case_ids if uid in catalog_map]
    client = llm_client or LLMClient()
    plan = client.plan_org_clarifications(submission=submission, confirmed_use_cases=confirmed)
    questions = [q.strip() for q in plan.clarifying_questions if q and q.strip()][:3]
    if not questions:
        questions = [
            "Confirm expected monthly volume, priority integrations, and cloud vs private hosting/compliance needs."
        ]
    return plan.model_copy(update={"clarifying_questions": questions})
