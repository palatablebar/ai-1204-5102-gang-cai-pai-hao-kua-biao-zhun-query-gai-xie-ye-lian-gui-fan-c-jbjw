"""Length-normalized beam search rewrite engine with cycle guard and stable scoring."""

from __future__ import annotations

from steel_grade_query.beam_rewrite_engine.contracts import (
    BeamConfig,
    BeamHypothesis,
    RewriteResult,
    SourceRewriteResult,
)
from steel_grade_query.beam_rewrite_engine.service import (
    BeamRewriteEngineService,
    stable_logsumexp,
    stable_softmax,
)
from steel_grade_query.beam_rewrite_engine.source_planner import GradeRolePlan, plan_grade_roles

__all__ = [
    "BeamConfig",
    "BeamHypothesis",
    "BeamRewriteEngineService",
    "GradeRolePlan",
    "RewriteResult",
    "SourceRewriteResult",
    "plan_grade_roles",
    "stable_logsumexp",
    "stable_softmax",
]
