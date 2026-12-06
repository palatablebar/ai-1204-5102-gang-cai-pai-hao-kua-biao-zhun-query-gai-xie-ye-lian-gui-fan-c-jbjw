"""Discourse role planning for procurement queries mentioning several steel grades.

A single procurement utterance can mention multiple grade codes with very
different discourse roles. Treating every mention after the first as a
substitution candidate turns parallel buying ("Q355B、Q345B 各100吨" =
"Q355B and Q345B, 100 t each") into a fake downgrade attempt and loses the
second source grade entirely.

This planner classifies grade mentions into:

* ``source_grades`` -- independent parallel procurement source grades. A run
  of grade tokens joined only by enumeration glue (``、``/``，``/``,``/``/``
  /``；``/conjunctions such as ``和``/``与``/``及``) forms one parallel
  source group; the distributive quantifier ``各`` ("each") is recorded as a
  supporting signal. Every source grade later receives its own rewrite
  result and its own intercept list.
* ``candidate_mentions`` -- explicit substitution / cross-family mixing
  targets introduced by markers such as ``替换``/``替代``/``混配``. These
  keep the historical behaviour of being gated as candidates under the
  primary source grade.
* Mentions separated from the first grade by specs or other prose (e.g.
  ``SUS304 3.0×1500mm 06Cr19Ni10``) also stay on the legacy candidate path.

The planner is pure and deterministic and only consumes M1 ``LexerResult``
tokens together with exact raw-query offsets, so it respects the character
offset invariants established by the lexer.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import Any

from steel_grade_query.alloy_lexer.contracts import LexerResult, TokenKind

# Longest markers first so a gap like "替换为" reports the full phrase.
REPLACEMENT_MARKERS: tuple[str, ...] = (
    "替换为",
    "替换成",
    "替换掉",
    "替换",
    "替代",
    "代替",
    "代用",
    "取代",
    "换成",
    "换为",
    "更换为",
    "更换",
    "改用",
)

MIXING_MARKERS: tuple[str, ...] = (
    "混配",
    "混用",
    "混合",
    "搭配",
    "配用",
    "兼容",
)

# Distributive quantifier: "Q355B、Q345B 各100吨" -> one line item per grade.
DISTRIBUTIVE_MARKERS: tuple[str, ...] = ("各",)

ENUM_PUNCTUATION: frozenset[str] = frozenset(
    "、，,；;／/|·・\\"
)

# Conjunctions that may sit inside an enumeration gap ("Q355B 和 Q345B").
ENUM_CONJUNCTIONS: tuple[str, ...] = ("以及", "并且", "和", "与", "及", "跟")

ENUM_GLUE_SIGNAL = "enumeration_glue"
ROLE_MARKER_SIGNAL = "role_marker"
DISTRIBUTIVE_SIGNAL = "distributive_each"
PARALLEL_SOURCE_SIGNAL = "parallel_source_group"


@dataclass(frozen=True)
class GradeRolePlan:
    """Classification of every grade mention in one procurement query."""

    source_grades: tuple[str, ...]
    primary_grade: str | None
    candidate_mentions: tuple[str, ...]
    parallel_groups: tuple[tuple[str, ...], ...]
    parallel: bool
    signals: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_grades": list(self.source_grades),
            "primary_grade": self.primary_grade,
            "candidate_mentions": list(self.candidate_mentions),
            "parallel_groups": [list(group) for group in self.parallel_groups],
            "parallel": self.parallel,
            "signals": list(self.signals),
        }


def _classify_gap(gap: str) -> tuple[str, str | None]:
    """Classify the raw text gap between two adjacent grade tokens.

    Returns ``(edge_kind, marker)`` where edge_kind is one of
    ``"marker"`` (explicit replacement/mixing discourse), ``"enum"``
    (enumeration glue only) or ``"other"`` (specs/prose between grades).
    """
    for marker in REPLACEMENT_MARKERS + MIXING_MARKERS:
        if marker in gap:
            return "marker", marker

    remainder = gap
    for conjunction in ENUM_CONJUNCTIONS:
        remainder = remainder.replace(conjunction, "")
    remainder = "".join(
        ch
        for ch in remainder
        if not ch.isspace()
        and ch not in ENUM_PUNCTUATION
        and unicodedata.category(ch) != "Cf"  # zero-width / format chars
    )
    if remainder == "":
        return "enum", None
    return "other", None


def _add_unique(buffer: list[str], code: str) -> None:
    if code not in buffer:
        buffer.append(code)


def plan_grade_roles(raw_query: str, lexer_result: LexerResult) -> GradeRolePlan:
    """Split grade mentions into parallel source grades and substitution candidates."""
    grade_tokens = tuple(
        sorted(
            (token for token in lexer_result.tokens if token.kind is TokenKind.GRADE_CODE),
            key=lambda token: (token.start, token.end),
        )
    )
    if not grade_tokens:
        return GradeRolePlan(
            source_grades=(),
            primary_grade=None,
            candidate_mentions=(),
            parallel_groups=(),
            parallel=False,
            signals=(),
        )

    signals: list[str] = []
    if any(marker in raw_query for marker in DISTRIBUTIVE_MARKERS):
        signals.append(DISTRIBUTIVE_SIGNAL)

    source_codes: list[str] = []
    candidate_mentions: list[str] = []
    groups: list[tuple[str, ...]] = []
    current_group: list[str] = []
    candidate_zone = False

    def _close_group() -> None:
        if len(set(current_group)) >= 2:
            group_tuple = tuple(dict.fromkeys(current_group))
            groups.append(group_tuple)
            signals.append(PARALLEL_SOURCE_SIGNAL)
        current_group.clear()

    first = grade_tokens[0]
    _add_unique(source_codes, first.normalized)
    _add_unique(current_group, first.normalized)

    for index in range(1, len(grade_tokens)):
        previous = grade_tokens[index - 1]
        current = grade_tokens[index]
        gap = raw_query[previous.end : current.start]
        edge_kind, marker = _classify_gap(gap)

        if edge_kind == "marker":
            if marker is not None:
                signal = f"{ROLE_MARKER_SIGNAL}:{marker}"
                if signal not in signals:
                    signals.append(signal)
            _close_group()
            candidate_zone = True
            _add_unique(candidate_mentions, current.normalized)
            continue

        if edge_kind == "enum":
            if ENUM_GLUE_SIGNAL not in signals:
                signals.append(ENUM_GLUE_SIGNAL)
            if candidate_zone:
                # An enumeration on the candidate side of a replacement
                # marker ("Q355B 替换 Q235B、Q345B") lists candidate options.
                _add_unique(candidate_mentions, current.normalized)
            else:
                _add_unique(current_group, current.normalized)
                _add_unique(source_codes, current.normalized)
            continue

        # Edge kind "other": thickness/dimension specs or unrelated prose sit
        # between the grades. Preserve the legacy first-source/extra-candidate
        # routing instead of promoting the mention to a co-source.
        _close_group()
        candidate_zone = True
        _add_unique(candidate_mentions, current.normalized)

    _close_group()

    source_grades = tuple(source_codes)
    parallel_groups = tuple(groups)
    return GradeRolePlan(
        source_grades=source_grades,
        primary_grade=source_grades[0] if source_grades else None,
        candidate_mentions=tuple(candidate_mentions),
        parallel_groups=parallel_groups,
        parallel=bool(parallel_groups),
        signals=tuple(signals),
    )
