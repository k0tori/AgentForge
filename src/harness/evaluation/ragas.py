"""Deterministic RAGAS-style retrieval metrics (design doc section 5.6).

These are lexical approximations in the *style* of the four standard
RAGAS metrics, not the RAGAS library's LLM-judged metrics: there is no
embedding model and no judge LLM here, so the scores are reproducible,
free, and comparable across runs — but they are NOT comparable to
published RAGAS numbers, and they measure token grounding rather than
semantic entailment. The ``agent_eval_scores`` columns are named after
the standard metrics; treat values accordingly.

Definitions (content-token sets; stopwords removed, see `_content_tokens`):

- ``faithfulness``: share of the answer's content tokens that appear in
  the (union of) contexts. An empty answer is vacuously faithful (1.0);
  a non-empty answer with no contexts scores 0.0.
- ``answer_relevancy``: F1 of content-token overlap between question and
  answer (coverage of the question, penalised by off-topic answer tokens).
- ``context_precision``: mean per-context coverage of the question's
  content tokens — a smooth proxy, not RAGAS's rank-aware average
  precision over judged-relevant chunks.
- ``context_recall``: share of the answer's content tokens covered by the
  union of contexts.

Wiring: the Generator stashes retrieved contents in
``state["retrieval_contexts"]`` (harness-owned, forbidden to the
Evaluator), and the persistence side channel computes these metrics after
each evaluation and appends an ``agent_eval_scores`` row. No retrieval
contexts, no row — a missing metric stays distinguishable from a zero.
"""

from __future__ import annotations

import re

_TOKEN_RE = re.compile(r"[a-z0-9]+")

#: Small English stopword set: function words carry no grounding signal and
#: would inflate every overlap. Code identifiers survive tokenisation
#: because underscores split (`note_tag_link` -> note/tag/link).
STOPWORDS = frozenset(
    """
    a an the is are was were be been being am
    to of in on for and or but if then else when at by with as it its
    this that these those from into onto over under
    do does did will would can could should may might
    i you he she we they me him her us them my your his our their
    not no yes than so such only also just
    """.split()
)


def _content_tokens(text: str) -> set[str]:
    return {tok for tok in _TOKEN_RE.findall(text.lower()) if tok not in STOPWORDS}


def contexts_from_hits(hits: object) -> list[str]:
    """Extract context texts from retrieval hits (dicts or plain strings).

    `retrieval_search` returns dicts with a ``content`` field; anything
    else (plain strings from tests, unexpected shapes) is handled
    defensively so a malformed hit degrades to "no context" instead of
    raising into the Generator loop.
    """
    if not isinstance(hits, (list, tuple)):
        return []
    contexts: list[str] = []
    for hit in hits:
        if isinstance(hit, str):
            text = hit
        elif isinstance(hit, dict):
            text = str(hit.get("content") or "")
        else:
            continue
        if text.strip():
            contexts.append(text)
    return contexts


def _coverage(needed: set[str], available: set[str]) -> float:
    """Share of `needed` tokens present in `available` (vacuous = 1.0)."""
    if not needed:
        return 1.0
    return len(needed & available) / len(needed)


class RAGASEvaluator:
    """Deterministic RAGAS-style metrics over content-token sets."""

    def faithfulness(self, answer: str, context: str) -> float:
        """Share of the answer's content tokens grounded in `context`."""
        return _coverage(_content_tokens(answer), _content_tokens(context))

    def answer_relevancy(self, question: str, answer: str) -> float:
        """F1 of question/answer content-token overlap."""
        question_tokens = _content_tokens(question)
        if not question_tokens:
            return 1.0
        answer_tokens = _content_tokens(answer)
        if not answer_tokens:
            return 0.0
        overlap = len(question_tokens & answer_tokens)
        if overlap == 0:
            return 0.0
        precision = overlap / len(answer_tokens)
        recall = overlap / len(question_tokens)
        return 2 * precision * recall / (precision + recall)

    def context_precision(self, question: str, contexts: list[str]) -> float:
        """Mean per-context coverage of the question's content tokens."""
        if not contexts:
            return 0.0
        question_tokens = _content_tokens(question)
        if not question_tokens:
            return 1.0
        return sum(
            _coverage(question_tokens, _content_tokens(context)) for context in contexts
        ) / len(contexts)

    def context_recall(self, answer: str, contexts: list[str]) -> float:
        """Share of the answer's content tokens covered by any context."""
        available: set[str] = set()
        for context in contexts:
            available |= _content_tokens(context)
        return _coverage(_content_tokens(answer), available)

    def evaluate_all(
        self, question: str, answer: str, contexts: list[str]
    ) -> dict[str, float]:
        """All four metrics, keyed to match `agent_eval_scores` columns."""
        joined = "\n".join(contexts)
        return {
            "faithfulness": self.faithfulness(answer, joined),
            "answer_relevancy": self.answer_relevancy(question, answer),
            "context_precision": self.context_precision(question, contexts),
            "context_recall": self.context_recall(answer, contexts),
        }

    # -- async interface (kept from the original stub signatures) -----------

    async def evaluate_faithfulness(self, answer: str, context: str) -> float:
        """0.0 (ungrounded) to 1.0 (fully grounded); see module docstring."""
        return self.faithfulness(answer, context)

    async def evaluate_answer_relevancy(self, question: str, answer: str) -> float:
        """0.0 (irrelevant) to 1.0 (fully relevant); see module docstring."""
        return self.answer_relevancy(question, answer)

    async def evaluate_context_precision(self, question: str, contexts: list[str]) -> float:
        """0.0 (no precision) to 1.0 (perfect precision); see module docstring."""
        return self.context_precision(question, contexts)

    async def evaluate_context_recall(self, answer: str, contexts: list[str]) -> float:
        """0.0 (no recall) to 1.0 (full recall); see module docstring."""
        return self.context_recall(answer, contexts)

    async def evaluate_from_hits(
        self, question: str, answer: str, hits: object
    ) -> dict[str, float]:
        """`evaluate_all` over retrieval hits (dicts with `content`)."""
        return self.evaluate_all(question, answer, contexts_from_hits(hits))
