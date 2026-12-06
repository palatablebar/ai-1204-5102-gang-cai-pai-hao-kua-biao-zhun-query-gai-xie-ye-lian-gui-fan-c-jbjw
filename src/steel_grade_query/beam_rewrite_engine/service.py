"""Public service facade coordinating lexing, crosswalk, safety guard, and beam rewrite."""

from __future__ import annotations

import hashlib
from typing import Sequence

from steel_grade_query.alloy_lexer.contracts import LexerResult
from steel_grade_query.alloy_lexer.service import AlloyLexerService
from steel_grade_query.beam_rewrite_engine.beam_decoder import (
    format_rewrite_expression,
    run_beam_decode,
    stable_logsumexp,
    stable_softmax,
)
from steel_grade_query.beam_rewrite_engine.contracts import (
    BeamConfig,
    BeamHypothesis,
    RewriteResult,
    SourceRewriteResult,
)
from steel_grade_query.beam_rewrite_engine.source_planner import GradeRolePlan, plan_grade_roles
from steel_grade_query.smelt_dict_store.contracts import EditionSnapshot
from steel_grade_query.smelt_dict_store.service import SmeltDictStoreService
from steel_grade_query.standard_crosswalk.service import StandardCrosswalkService
from steel_grade_query.yield_floor_guard.contracts import DowngradeInterceptTicket
from steel_grade_query.yield_floor_guard.service import YieldFloorGuardService


class BeamRewriteEngineService:
    """End-to-end steel grade cross-standard query rewrite engine.

    Queries containing a parallel enumeration of grades (e.g.
    ``Q355B、Q345B 各100吨``) are decomposed into one independent rewrite per
    source grade. Each source gets its own crosswalk expansion, guard
    adjudication (thickness derating / impact / chemistry), beam expression
    and intercept list; the top-level :class:`RewriteResult` mirrors the
    primary source for backward compatibility while ``source_results``
    carries the full 分源 outcome.
    """

    def __init__(
        self,
        lexer_service: AlloyLexerService,
        dict_service: SmeltDictStoreService,
        crosswalk_service: StandardCrosswalkService,
        guard_service: YieldFloorGuardService,
        default_config: BeamConfig | None = None,
    ) -> None:
        self._lexer = lexer_service
        self._dict_service = dict_service
        self._crosswalk = crosswalk_service
        self._guard = guard_service
        self._default_config = default_config or BeamConfig()

    def rewrite_query(
        self,
        raw_query: str,
        query_id: str | None = None,
        edition_id: str | None = None,
        config: BeamConfig | None = None,
    ) -> RewriteResult:
        """Lex, expand, safety-filter, and beam-decode a raw steel procurement query."""
        beam_cfg = config or self._default_config
        beam_cfg.validate()
        qid = query_id or _auto_query_id(raw_query)

        snapshot = (
            self._dict_service.get_edition_snapshot(edition_id)
            if edition_id is not None
            else self._dict_service.get_active_snapshot()
        )
        lexer_result = self._lexer.analyze(raw_query)
        lexer_warnings = list(lexer_result.warnings)

        if not lexer_result.grade_mentions:
            warnings = list(lexer_warnings)
            warnings.append("no_known_steel_grade_found")
            return RewriteResult(
                query_id=qid,
                raw_query=raw_query,
                edition_id=snapshot.edition_id,
                edition_hash=snapshot.edition_hash,
                lock_version=snapshot.lock_version,
                source_grades=(),
                canonical_grade=None,
                best_expression="",
                accepted_grades=(),
                best_score=0.0,
                beam_candidates=(),
                intercepted_tickets=(),
                warnings=tuple(warnings),
                cycles_prevented=0,
                source_results=(),
            )

        plan = plan_grade_roles(raw_query, lexer_result)
        source_codes = plan.source_grades or (lexer_result.grade_mentions[0],)

        source_results: list[SourceRewriteResult] = []
        for index, source_code in enumerate(source_codes):
            source_results.append(
                self._rewrite_one_source(
                    raw_query=raw_query,
                    qid=qid,
                    snapshot=snapshot,
                    lexer_result=lexer_result,
                    beam_cfg=beam_cfg,
                    source_code=source_code,
                    plan=plan,
                    is_primary=index == 0,
                    lexer_warnings=lexer_warnings,
                )
            )

        primary = source_results[0]
        warnings = list(primary.warnings)
        if plan.parallel:
            # Auditable marker that every enumerated grade was retained as a
            # source instead of being collapsed into the primary's candidates.
            warnings.append(
                "parallel_source_grades_retained:" + ",".join(plan.source_grades)
            )

        return RewriteResult(
            query_id=qid,
            raw_query=raw_query,
            edition_id=snapshot.edition_id,
            edition_hash=snapshot.edition_hash,
            lock_version=snapshot.lock_version,
            source_grades=lexer_result.grade_mentions,
            canonical_grade=primary.canonical_grade,
            best_expression=primary.best_expression,
            accepted_grades=primary.accepted_grades,
            best_score=primary.best_score,
            beam_candidates=primary.beam_candidates,
            intercepted_tickets=primary.intercepted_tickets,
            warnings=tuple(warnings),
            cycles_prevented=primary.cycles_prevented,
            source_results=tuple(source_results),
        )

    def rewrite_source_results(
        self,
        raw_query: str,
        query_id: str | None = None,
        edition_id: str | None = None,
        config: BeamConfig | None = None,
    ) -> tuple[SourceRewriteResult, ...]:
        """Return the ordered per-source rewrite outcomes (分源结果与拦截单)."""
        return self.rewrite_query(
            raw_query=raw_query,
            query_id=query_id,
            edition_id=edition_id,
            config=config,
        ).source_results

    def _rewrite_one_source(
        self,
        *,
        raw_query: str,
        qid: str,
        snapshot: EditionSnapshot,
        lexer_result: LexerResult,
        beam_cfg: BeamConfig,
        source_code: str,
        plan: GradeRolePlan,
        is_primary: bool,
        lexer_warnings: list[str],
    ) -> SourceRewriteResult:
        """Run the full lex-scope -> crosswalk -> guard -> beam pipeline for one source grade."""
        warnings = list(lexer_warnings)
        constraint_thickness = lexer_result.governing_thickness_mm()
        constraint_temp = lexer_result.governing_impact_temp_c()
        constraint_joules = lexer_result.governing_impact_joules()
        chemistry_limits = tuple(
            chem.to_dict() for chem in lexer_result.chemistry_limits if chem.is_valid
        )

        def _empty_result(
            *,
            canonical_grade: str | None,
            tickets: tuple[DowngradeInterceptTicket, ...] = (),
            candidate_grades: tuple[str, ...] = (),
            cycles_prevented: int = 0,
        ) -> SourceRewriteResult:
            return SourceRewriteResult(
                source_grade=source_code,
                query_id=qid,
                raw_query=raw_query,
                edition_id=snapshot.edition_id,
                edition_hash=snapshot.edition_hash,
                lock_version=snapshot.lock_version,
                canonical_grade=canonical_grade,
                best_expression="",
                accepted_grades=(),
                best_score=0.0,
                beam_candidates=(),
                intercepted_tickets=tuple(tickets),
                warnings=tuple(warnings),
                cycles_prevented=cycles_prevented,
                thickness_mm=constraint_thickness,
                impact_temp_c=constraint_temp,
                impact_joules=constraint_joules,
                chemistry_limits=chemistry_limits,
                candidate_grades=candidate_grades,
            )

        if snapshot.get_grade(source_code) is None:
            warnings.append(
                f"grade_absent_in_edition:{source_code}:{snapshot.edition_id}"
            )
            return _empty_result(canonical_grade=None)

        _, cw_index, raw_candidates = self._crosswalk.expand_equivalents(
            grade_code=source_code,
            edition_id=snapshot.edition_id,
        )
        canonical_grade = cw_index.canonical_of(source_code)

        candidate_pairs: dict[str, float] = {
            cand.code: cand.path_confidence for cand in raw_candidates
        }
        pmi_by_code: dict[str, float] = {
            cand.code: cand.edge_pmi for cand in raw_candidates
        }

        # Parallel co-sources are independent procurement line items, never
        # substitution candidates of this source: otherwise Q345B would be
        # issued a downgrade ticket under Q355B and lose its own source result.
        for co_source in plan.source_grades:
            if co_source != source_code:
                candidate_pairs.pop(co_source, None)
                pmi_by_code.pop(co_source, None)

        # Explicit replacement / cross-family mixing mentions (e.g.
        # "Q355B 替换 Q235B" or "SUS304 混配 Q355B") are inspected by the
        # safety guard under the primary source, preserving the legacy path.
        if is_primary:
            for extra_grade in plan.candidate_mentions:
                if extra_grade not in candidate_pairs:
                    candidate_pairs[extra_grade] = 0.85
                    pmi_by_code[extra_grade] = 1.8

        accepted_decisions, tickets = self._guard.filter_candidates(
            source_grade=source_code,
            candidate_pairs=list(candidate_pairs.items()),
            lexer_result=lexer_result,
            snapshot=snapshot,
        )

        candidate_grades = tuple(sorted(candidate_pairs))
        if not accepted_decisions:
            warnings.append("all_candidates_intercepted_by_safety_guard")
            return _empty_result(
                canonical_grade=canonical_grade,
                tickets=tickets,
                candidate_grades=candidate_grades,
            )

        candidate_logits: dict[str, float] = {}
        standard_by_grade: dict[str, str] = {}
        for dec in accepted_decisions:
            spec = snapshot.get_grade(dec.candidate_grade)
            standard_by_grade[dec.candidate_grade] = spec.standard if spec else "STD"
            pmi_val = pmi_by_code.get(dec.candidate_grade, 1.5)
            candidate_logits[dec.candidate_grade] = (
                1.6 * dec.soft_preference_score + 0.45 * pmi_val
            )

        # Constraint clauses are rebuilt per source so the thickness yield
        # floor uses THIS source's derating curve, not the primary source's.
        constraint_clauses = _build_constraint_clauses(
            lexer_result, snapshot, source_code
        )
        # Ensure source_code itself passed safety gates before seeding beam from it.
        seed_grade = (
            source_code
            if source_code in candidate_logits
            else accepted_decisions[0].candidate_grade
        )
        beam_hyps, cycles_prevented = run_beam_decode(
            seed_grade=seed_grade,
            candidate_logits=candidate_logits,
            standard_by_grade=standard_by_grade,
            constraint_clauses=constraint_clauses,
            config=beam_cfg,
        )

        best_hyp: BeamHypothesis = beam_hyps[0]
        return SourceRewriteResult(
            source_grade=source_code,
            query_id=qid,
            raw_query=raw_query,
            edition_id=snapshot.edition_id,
            edition_hash=snapshot.edition_hash,
            lock_version=snapshot.lock_version,
            canonical_grade=canonical_grade,
            best_expression=best_hyp.expression,
            accepted_grades=best_hyp.grades,
            best_score=best_hyp.normalized_score,
            beam_candidates=beam_hyps,
            intercepted_tickets=tuple(tickets),
            warnings=tuple(warnings),
            cycles_prevented=cycles_prevented,
            thickness_mm=constraint_thickness,
            impact_temp_c=constraint_temp,
            impact_joules=constraint_joules,
            chemistry_limits=chemistry_limits,
            candidate_grades=candidate_grades,
        )

    @staticmethod
    def score_logits(logits: Sequence[float], temperature: float = 1.0) -> tuple[float, tuple[float, ...]]:
        """Expose numerically stable logsumexp and softmax for verification and callers."""
        return stable_logsumexp(logits), stable_softmax(logits, temperature=temperature)

    @staticmethod
    def decode_custom_candidates(
        seed_grade: str,
        candidate_logits: dict[str, float],
        standard_by_grade: dict[str, str],
        constraint_clauses: Sequence[str] = (),
        config: BeamConfig | None = None,
    ) -> tuple[tuple[BeamHypothesis, ...], int]:
        """Run deterministic length-normalized beam search directly on candidate logits."""
        return run_beam_decode(
            seed_grade=seed_grade,
            candidate_logits=candidate_logits,
            standard_by_grade=standard_by_grade,
            constraint_clauses=constraint_clauses,
            config=config or BeamConfig(),
        )


def _auto_query_id(raw_query: str) -> str:
    digest = hashlib.sha256(raw_query.encode("utf-8")).hexdigest()[:10].upper()
    return f"Q-{digest}"


def _build_constraint_clauses(
    lexer_result: LexerResult,
    snapshot: EditionSnapshot,
    primary_grade: str,
) -> list[str]:
    clauses: list[str] = []
    thickness = lexer_result.governing_thickness_mm()
    spec = snapshot.get_grade(primary_grade)
    if thickness is not None:
        clauses.append(f"(t<={thickness:g}mm)")
        if spec is not None:
            floor_mpa = spec.yield_at_thickness(thickness)
            clauses.append(f"(ReH>={floor_mpa:g}MPa)")
    elif spec is not None:
        clauses.append(f"(ReH>={spec.yield_mpa:g}MPa)")

    req_temp = lexer_result.governing_impact_temp_c()
    req_j = lexer_result.governing_impact_joules()
    if req_temp is not None and req_j is not None:
        clauses.append(f"(KV2@{req_temp:g}C>={req_j:g}J)")
    elif req_temp is not None:
        clauses.append(f"(KV2@{req_temp:g}C)")
    elif req_j is not None:
        clauses.append(f"(KV2>={req_j:g}J)")

    for chem in lexer_result.chemistry_limits:
        if chem.is_valid:
            clauses.append(f"({chem.element}{chem.operator}{chem.limit_pct:g}%)")
    return clauses
