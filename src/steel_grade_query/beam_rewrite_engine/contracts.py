"""Public data contracts for beam search steel-grade query rewriting."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from steel_grade_query.yield_floor_guard.contracts import DowngradeInterceptTicket


@dataclass(frozen=True)
class BeamConfig:
    """Hyperparameters governing length-normalized beam search decoding."""

    beam_width: int = 5
    max_steps: int = 4
    length_alpha: float = 0.65
    temperature: float = 1.0
    max_equivalents: int = 4

    def validate(self) -> None:
        if self.beam_width < 1:
            raise ValueError(f"beam_width must be >= 1, got {self.beam_width}")
        if self.max_steps < 1:
            raise ValueError(f"max_steps must be >= 1, got {self.max_steps}")
        if self.length_alpha < 0.0:
            raise ValueError(f"length_alpha must be >= 0.0, got {self.length_alpha}")
        if self.temperature <= 0.0:
            raise ValueError(f"temperature must be > 0.0, got {self.temperature}")


@dataclass(frozen=True)
class BeamHypothesis:
    """Single beam search state representing an expanded set of equivalent grades."""

    grades: tuple[str, ...]
    expression: str
    raw_log_score: float
    normalized_score: float
    step_count: int
    cycle_pruned_count: int = 0

    def canonical_state_key(self) -> tuple[str, ...]:
        return tuple(sorted(set(self.grades)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "grades": list(self.grades),
            "expression": self.expression,
            "raw_log_score": round(self.raw_log_score, 6),
            "normalized_score": round(self.normalized_score, 6),
            "step_count": self.step_count,
            "cycle_pruned_count": self.cycle_pruned_count,
        }


@dataclass(frozen=True)
class SourceRewriteResult:
    """Independent rewrite outcome for one source grade in a (possibly parallel) query.

    Parallel procurement queries such as ``Q355B、Q345B 各100吨`` produce one
    ``SourceRewriteResult`` per enumerated source grade. Thickness derating,
    Charpy impact requirements and chemistry ceilings are applied against this
    source grade's own smelting specification; ``intercepted_tickets`` is the
    per-source intercept list (a candidate that passes under one source but
    fails under another keeps its ticket on the failing source).
    """

    source_grade: str
    query_id: str
    raw_query: str
    edition_id: str
    edition_hash: str
    lock_version: int
    canonical_grade: str | None
    best_expression: str
    accepted_grades: tuple[str, ...]
    best_score: float
    beam_candidates: tuple[BeamHypothesis, ...]
    intercepted_tickets: tuple[DowngradeInterceptTicket, ...]
    warnings: tuple[str, ...] = field(default_factory=tuple)
    cycles_prevented: int = 0
    thickness_mm: float | None = None
    impact_temp_c: float | None = None
    impact_joules: float | None = None
    chemistry_limits: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    candidate_grades: tuple[str, ...] = field(default_factory=tuple)

    @property
    def accepted_count(self) -> int:
        return len(self.accepted_grades)

    @property
    def intercepted_count(self) -> int:
        return len(self.intercepted_tickets)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_grade": self.source_grade,
            "query_id": self.query_id,
            "raw_query": self.raw_query,
            "edition_id": self.edition_id,
            "edition_hash": self.edition_hash,
            "lock_version": self.lock_version,
            "canonical_grade": self.canonical_grade,
            "best_expression": self.best_expression,
            "accepted_grades": list(self.accepted_grades),
            "accepted_count": self.accepted_count,
            "best_score": round(self.best_score, 6),
            "beam_candidates": [hyp.to_dict() for hyp in self.beam_candidates],
            "intercepted_tickets": [ticket.to_dict() for ticket in self.intercepted_tickets],
            "intercepted_count": self.intercepted_count,
            "warnings": list(self.warnings),
            "cycles_prevented": self.cycles_prevented,
            "thickness_mm": self.thickness_mm,
            "impact_temp_c": self.impact_temp_c,
            "impact_joules": self.impact_joules,
            "chemistry_limits": [dict(item) for item in self.chemistry_limits],
            "candidate_grades": list(self.candidate_grades),
        }


@dataclass(frozen=True)
class RewriteResult:
    """End-to-end query rewrite output combining expanded expression and intercept tickets.

    The top-level fields always describe the primary (first) source grade,
    preserving the historical single-source contract. For parallel
    procurement enumerations every enumerated source is additionally retained
    as an independent entry in ``source_results`` with its own expression and
    intercept list.
    """

    query_id: str
    raw_query: str
    edition_id: str
    edition_hash: str
    lock_version: int
    source_grades: tuple[str, ...]
    canonical_grade: str | None
    best_expression: str
    accepted_grades: tuple[str, ...]
    best_score: float
    beam_candidates: tuple[BeamHypothesis, ...]
    intercepted_tickets: tuple[DowngradeInterceptTicket, ...]
    warnings: tuple[str, ...] = field(default_factory=tuple)
    cycles_prevented: int = 0
    source_results: tuple[SourceRewriteResult, ...] = field(default_factory=tuple)

    @property
    def per_source_results(self) -> tuple[SourceRewriteResult, ...]:
        """Alias for :attr:`source_results` (分源结果)."""
        return self.source_results

    @property
    def all_intercepted_tickets(self) -> tuple[DowngradeInterceptTicket, ...]:
        """Flattened per-source intercept tickets in source order."""
        tickets: list[DowngradeInterceptTicket] = []
        for source_result in self.source_results:
            tickets.extend(source_result.intercepted_tickets)
        return tuple(tickets)

    def to_dict(self) -> dict[str, Any]:
        source_results = [item.to_dict() for item in self.source_results]
        return {
            "query_id": self.query_id,
            "raw_query": self.raw_query,
            "edition_id": self.edition_id,
            "edition_hash": self.edition_hash,
            "lock_version": self.lock_version,
            "source_grades": list(self.source_grades),
            "canonical_grade": self.canonical_grade,
            "best_expression": self.best_expression,
            "accepted_grades": list(self.accepted_grades),
            "best_score": round(self.best_score, 6),
            "beam_candidates": [hyp.to_dict() for hyp in self.beam_candidates],
            "intercepted_tickets": [t.to_dict() for t in self.intercepted_tickets],
            "warnings": list(self.warnings),
            "cycles_prevented": self.cycles_prevented,
            "source_count": len(self.source_results),
            "source_results": source_results,
            # Explicit alias for callers that prefer the "per_source" naming.
            "per_source_results": source_results,
            "all_intercepted_tickets": [t.to_dict() for t in self.all_intercepted_tickets],
        }
