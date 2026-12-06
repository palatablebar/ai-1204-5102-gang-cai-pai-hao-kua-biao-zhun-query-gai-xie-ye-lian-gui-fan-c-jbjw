"""Regression tests for parallel procurement grade enumeration (并列钢号分源改写).

The entry query ``Q355B、Q345B 各100吨`` is a parallel purchase of two source
grades, not a Q355B -> Q345B substitution. Every enumerated grade must be
retained as an independent source with its own thickness/impact/chemistry
adjudication, expression and intercept list. A candidate that passes under
only one source keeps its intercept ticket on the failing source.
"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from steel_grade_query.alloy_lexer.service import AlloyLexerService
from steel_grade_query.beam_rewrite_engine.source_planner import plan_grade_roles
from steel_grade_query.cli import build_service_bundle, main as cli_main
from steel_grade_query.server import create_http_server


TARGET_QUERY = "Q355B、Q345B 各100吨"


class TestParallelGradeRolePlanner(unittest.TestCase):
    """M5 discourse planner separates parallel sources from replacement candidates."""

    def setUp(self) -> None:
        self.lexer = AlloyLexerService()

    def _plan(self, raw_query: str):
        lex_result = self.lexer.analyze(raw_query)
        return plan_grade_roles(raw_query, lex_result)

    def test_ideographic_enumeration_with_each_quantifier_is_parallel(self) -> None:
        plan = self._plan(TARGET_QUERY)
        self.assertTrue(plan.parallel)
        self.assertEqual(plan.source_grades, ("Q355B", "Q345B"))
        self.assertEqual(plan.primary_grade, "Q355B")
        self.assertEqual(plan.candidate_mentions, ())
        self.assertEqual(plan.parallel_groups, (("Q355B", "Q345B"),))
        self.assertIn("distributive_each", plan.signals)
        self.assertIn("enumeration_glue", plan.signals)

    def test_fullwidth_enumeration_and_quantifier(self) -> None:
        plan = self._plan("Ｑ３５５Ｂ、Ｑ３４５Ｂ　各１００吨")
        self.assertEqual(plan.source_grades, ("Q355B", "Q345B"))
        self.assertTrue(plan.parallel)

    def test_alternative_enumeration_glue_punctuation_and_conjunctions(self) -> None:
        for raw_query in (
            "Q355B，Q345B 各100吨",
            "Q355B,Q345B 各100吨",
            "Q355B/Q345B 各100吨",
            "Q355B 和 Q345B 各100吨",
            "Q355B与Q345B各100吨",
        ):
            with self.subTest(raw_query=raw_query):
                plan = self._plan(raw_query)
                self.assertEqual(plan.source_grades, ("Q355B", "Q345B"), raw_query)
                self.assertTrue(plan.parallel, raw_query)
                self.assertEqual(plan.candidate_mentions, ())

    def test_zero_width_characters_inside_enumeration_still_parallel(self) -> None:
        plan = self._plan("Q355B​、‌Q345B‍ 各100吨")
        self.assertEqual(plan.source_grades, ("Q355B", "Q345B"))
        self.assertTrue(plan.parallel)

    def test_three_way_enumeration_keeps_all_sources(self) -> None:
        plan = self._plan("Q355B、Q345B、Q235B 各50吨")
        self.assertEqual(plan.source_grades, ("Q355B", "Q345B", "Q235B"))
        self.assertEqual(plan.parallel_groups, (("Q355B", "Q345B", "Q235B"),))

    def test_explicit_replacement_keeps_single_source_and_candidate(self) -> None:
        plan = self._plan("　Ｑ３５５Ｂ　替换　Ｑ２３５Ｂ　δ＝１２±０．３ｍｍ　")
        self.assertFalse(plan.parallel)
        self.assertEqual(plan.source_grades, ("Q355B",))
        self.assertEqual(plan.candidate_mentions, ("Q235B",))
        self.assertTrue(any(s.startswith("role_marker:替换") for s in plan.signals))

    def test_cross_family_mixing_remains_candidate_path(self) -> None:
        plan = self._plan("SUS304 混配 Q355B 跨合金族查询")
        self.assertFalse(plan.parallel)
        self.assertEqual(plan.source_grades, ("SUS304",))
        self.assertEqual(plan.candidate_mentions, ("Q355B",))

    def test_dimension_spec_between_grades_is_not_parallel(self) -> None:
        plan = self._plan("不锈钢卷板 SUS304 3.0×1500mm 06Cr19Ni10 食品级")
        self.assertFalse(plan.parallel)
        self.assertEqual(plan.source_grades, ("SUS304",))
        self.assertEqual(plan.candidate_mentions, ("06Cr19Ni10",))

    def test_no_grade_mentions_yields_empty_plan(self) -> None:
        plan = self._plan("未知牌号 XYZ9999K δ=999mm")
        self.assertEqual(plan.source_grades, ())
        self.assertIsNone(plan.primary_grade)
        self.assertFalse(plan.parallel)


class TestParallelSourceRewrite(unittest.TestCase):
    """End-to-end per-source rewrite and intercept delivery."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_parallel_")
        self.db_path = Path(self._tmp.name) / "parallel.db"
        self.bundle = build_service_bundle(
            db_path=self.db_path,
            initial_edition_id="GB1591-2018",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _source_map(self, result):
        return {item.source_grade: item for item in result.source_results}

    def test_target_query_retains_both_grades_as_independent_sources(self) -> None:
        result = self.bundle.rewriter.rewrite_query(TARGET_QUERY, query_id="PAR-1")

        self.assertEqual(result.source_grades, ("Q355B", "Q345B"))
        self.assertEqual(len(result.source_results), 2)
        by_source = self._source_map(result)
        self.assertEqual(tuple(by_source), ("Q355B", "Q345B"))

        q355 = by_source["Q355B"]
        q345 = by_source["Q345B"]
        # Each source keeps its own grade in its own expression/floor.
        self.assertIn("GB:Q355B", q355.best_expression)
        self.assertIn("ReH>=355MPa", q355.best_expression)
        self.assertIn("Q355B", q355.accepted_grades)
        self.assertIn("GB:Q345B", q345.best_expression)
        self.assertIn("ReH>=345MPa", q345.best_expression)
        self.assertIn("Q345B", q345.accepted_grades)

        # The co-enumerated source must NOT be reclassified as a substitution
        # candidate and therefore must not receive a downgrade ticket.
        for source_result in result.source_results:
            self.assertNotIn(
                "Q345B" if source_result.source_grade == "Q355B" else "Q355B",
                {ticket.candidate_grade for ticket in source_result.intercepted_tickets},
            )
        self.assertFalse(
            any(
                t.source_grade == "Q355B" and t.candidate_grade == "Q345B"
                for t in result.intercepted_tickets
            )
        )

        # Top-level result stays the primary-source projection for back-compat.
        self.assertEqual(result.canonical_grade, "Q355B")
        self.assertEqual(result.best_expression, q355.best_expression)
        self.assertEqual(result.accepted_grades, q355.accepted_grades)
        self.assertEqual(result.intercepted_tickets, q355.intercepted_tickets)
        self.assertTrue(
            any("parallel_source_grades_retained:Q355B,Q345B" in w for w in result.warnings)
        )

        # The serializable contract carries the full per-source delivery and is
        # strict-JSON finite (no NaN/Infinity).
        payload = result.to_dict()
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        decoded = json.loads(encoded)
        self.assertEqual(decoded["source_count"], 2)
        self.assertEqual(
            [item["source_grade"] for item in decoded["source_results"]],
            ["Q355B", "Q345B"],
        )
        self.assertEqual(
            [item["source_grade"] for item in decoded["per_source_results"]],
            ["Q355B", "Q345B"],
        )
        for item in decoded["source_results"]:
            self.assertTrue(item["best_expression"])
            self.assertIsInstance(item["intercepted_tickets"], list)

    def test_shared_thickness_derating_applied_per_source_matrix(self) -> None:
        """SM490B passes under Q345B at t=20mm but is yield-intercepted under Q355B."""
        result = self.bundle.rewriter.rewrite_query(
            "Q355B、Q345B t=20mm",
            query_id="PAR-THICK",
            edition_id="GB1591-2008",
        )
        by_source = self._source_map(result)
        q355 = by_source["Q355B"]
        q345 = by_source["Q345B"]

        # Q355B derates 355 -> 345 at 20mm; SM490B derates 345 -> 335.
        sm_tickets_355 = [
            t for t in q355.intercepted_tickets if t.candidate_grade == "SM490B"
        ]
        self.assertEqual(len(sm_tickets_355), 1)
        ticket = sm_tickets_355[0]
        self.assertEqual(ticket.rule_code, "YIELD_FLOOR_VIOLATION")
        self.assertEqual(ticket.source_grade, "Q355B")
        self.assertEqual(ticket.thickness_mm, 20.0)
        self.assertEqual(ticket.source_yield_mpa, 345.0)
        self.assertEqual(ticket.candidate_yield_mpa, 335.0)
        self.assertNotIn("SM490B", q355.accepted_grades)
        self.assertNotIn("JIS:SM490B", q355.best_expression)
        self.assertIn("(t<=20mm)", q355.best_expression)
        self.assertIn("ReH>=345MPa", q355.best_expression)

        # Under Q345B the same candidate is exactly at the derated floor and passes.
        self.assertIn("SM490B", q345.accepted_grades)
        self.assertIn("JIS:SM490B", q345.best_expression)
        self.assertIn("ReH>=335MPa", q345.best_expression)
        self.assertNotIn(
            "SM490B",
            {t.candidate_grade for t in q345.intercepted_tickets},
        )

    def test_shared_impact_requirement_applied_per_source(self) -> None:
        """A -20C requirement fails the +20C-rated Q355B source but passes Q355D."""
        result = self.bundle.rewriter.rewrite_query(
            "Q355B、Q355D -20℃冲击≥34J",
            query_id="PAR-IMPACT",
            edition_id="GB1591-2018",
        )
        by_source = self._source_map(result)
        q355b = by_source["Q355B"]
        q355d = by_source["Q355D"]

        self.assertEqual(q355b.best_expression, "")
        self.assertTrue(
            any(
                t.source_grade == "Q355B"
                and t.candidate_grade == "Q355B"
                and t.rule_code == "IMPACT_TEMP_DOWNGRADE"
                for t in q355b.intercepted_tickets
            )
        )
        self.assertEqual(q355b.impact_temp_c, -20.0)
        self.assertEqual(q355b.impact_joules, 34.0)

        self.assertIn("Q355D", q355d.accepted_grades)
        self.assertIn("GB:Q355D", q355d.best_expression)
        self.assertIn("(KV2@-20C>=34J)", q355d.best_expression)
        self.assertEqual(q355d.intercepted_tickets, ())

    def test_shared_chemistry_ceiling_applied_per_source_spec(self) -> None:
        """C<=0.16% self-ceiling trips Q355B (max C 0.24) but not Q345B (max C 0.20)."""
        result = self.bundle.rewriter.rewrite_query(
            "Q355B、Q345B C≤0.16%",
            query_id="PAR-CHEM",
            edition_id="GB1591-2018",
        )
        by_source = self._source_map(result)
        q355 = by_source["Q355B"]
        q345 = by_source["Q345B"]

        self.assertTrue(
            any(
                t.source_grade == "Q355B"
                and t.candidate_grade == "Q355B"
                and t.rule_code == "CARBON_CEILING_EXCEEDED"
                for t in q355.intercepted_tickets
            )
        )
        self.assertFalse(
            any(
                t.source_grade == "Q345B"
                and t.candidate_grade == "Q345B"
                and t.rule_code == "CARBON_CEILING_EXCEEDED"
                for t in q345.intercepted_tickets
            )
        )
        self.assertIn("Q345B", q345.accepted_grades)
        self.assertTrue(
            any(chem["element"] == "C" and chem["limit_pct"] == 0.16 for chem in q345.chemistry_limits)
        )
        self.assertIn("(C<=0.16%)", q345.best_expression)

    def test_source_absent_in_edition_is_isolated_not_fatal(self) -> None:
        """Q345B does not exist in GB1591-2024-TIGHT; Q355B still rewrites independently."""
        result = self.bundle.rewriter.rewrite_query(
            TARGET_QUERY,
            query_id="PAR-ABSENT",
            edition_id="GB1591-2024-TIGHT",
        )
        by_source = self._source_map(result)
        self.assertEqual(set(by_source), {"Q355B", "Q345B"})
        q355 = by_source["Q355B"]
        q345 = by_source["Q345B"]
        self.assertIn("Q355B", q355.accepted_grades)
        self.assertIn("GB:Q355B", q355.best_expression)
        self.assertEqual(q345.best_expression, "")
        self.assertTrue(
            any("grade_absent_in_edition:Q345B:GB1591-2024-TIGHT" in w for w in q345.warnings)
        )

    def test_single_source_query_still_emits_one_identical_source_result(self) -> None:
        result = self.bundle.rewriter.rewrite_query(
            "低合金中厚板 Q355B δ=16±0.5mm C≤0.20%",
            query_id="PAR-SINGLE",
        )
        self.assertEqual(len(result.source_results), 1)
        only = result.source_results[0]
        self.assertEqual(only.source_grade, "Q355B")
        self.assertEqual(only.best_expression, result.best_expression)
        self.assertEqual(only.accepted_grades, result.accepted_grades)
        self.assertEqual(only.intercepted_tickets, result.intercepted_tickets)
        self.assertFalse(any("parallel_source_grades_retained" in w for w in result.warnings))

    def test_replacement_query_never_creates_parallel_sources(self) -> None:
        result = self.bundle.rewriter.rewrite_query(
            "　Ｑ３５５Ｂ　替换　Ｑ２３５Ｂ　δ＝１２±０．３ｍｍ　",
            query_id="PAR-REPL",
        )
        self.assertEqual(
            [item.source_grade for item in result.source_results], ["Q355B"]
        )
        self.assertIn("Q235B", {t.candidate_grade for t in result.intercepted_tickets})
        self.assertNotIn("Q235B", result.accepted_grades)

    def test_ledger_records_per_source_results_and_round_trips(self) -> None:
        result, entry = self.bundle.ledger.rewrite_and_record(
            TARGET_QUERY,
            query_id="PAR-LEDGER",
        )
        self.assertEqual(len(entry.source_results), 2)
        self.assertEqual(
            [item["source_grade"] for item in entry.source_results],
            ["Q355B", "Q345B"],
        )
        loaded = self.bundle.ledger.list_entries()
        recorded = next(item for item in loaded if item.query_id == "PAR-LEDGER")
        self.assertEqual(len(recorded.source_results), 2)
        self.assertEqual(
            recorded.source_results[1]["source_grade"], "Q345B"
        )

        export_path = Path(self._tmp.name) / "export" / "parallel_ledger.json"
        receipt = self.bundle.ledger.export_snapshot(export_path)
        exported = json.loads(export_path.read_text(encoding="utf-8"))
        record = next(r for r in exported["records"] if r["query_id"] == "PAR-LEDGER")
        self.assertEqual(len(record["source_results"]), 2)
        self.assertEqual(receipt.record_count, len(loaded))
        self.assertEqual(len(exported["records"]), receipt.record_count)


class TestParallelSourceEntrySurfaces(unittest.TestCase):
    """CLI and HTTP entry points deliver the same per-source contract."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_parallel_entry_")
        self.db_path = Path(self._tmp.name) / "entry.db"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cli_rewrite_emits_source_results_and_audit(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(
                [
                    "--db",
                    str(self.db_path),
                    "rewrite",
                    "--query",
                    TARGET_QUERY,
                    "--query-id",
                    "PAR-CLI",
                ]
            )
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        rewrite = payload["rewrite"]
        self.assertEqual(rewrite["source_grades"], ["Q355B", "Q345B"])
        self.assertEqual(len(rewrite["source_results"]), 2)
        self.assertEqual(
            [item["source_grade"] for item in rewrite["source_results"]],
            ["Q355B", "Q345B"],
        )
        self.assertEqual(
            [item["source_grade"] for item in payload["audit_record"]["source_results"]],
            ["Q355B", "Q345B"],
        )
        q345 = rewrite["source_results"][1]
        self.assertIn("GB:Q345B", q345["best_expression"])
        self.assertTrue(any(t["candidate_grade"] == "Q235B" for t in q345["intercepted_tickets"]))

    def test_http_rewrite_endpoint_emits_source_results(self) -> None:
        server = create_http_server(
            host="127.0.0.1",
            port=0,
            db_path=self.db_path,
            initial_edition_id="GB1591-2018",
        )
        port = server.server_address[1]
        base_url = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            body = json.dumps({"query": TARGET_QUERY, "query_id": "PAR-HTTP"}).encode("utf-8")
            request = urllib.request.Request(
                f"{base_url}/api/v1/rewrite",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=5) as response:
                self.assertEqual(response.status, 200)
                payload = json.loads(response.read().decode("utf-8"))
            rewrite = payload["rewrite"]
            self.assertEqual(len(rewrite["source_results"]), 2)
            sources = {item["source_grade"]: item for item in rewrite["source_results"]}
            self.assertIn("Q355B", sources)
            self.assertIn("Q345B", sources)
            self.assertIn("SM490B", sources["Q345B"]["accepted_grades"])
            # The Q355B source keeps its own carbon-family intercept list.
            self.assertTrue(
                any(
                    t["rule_code"] == "ALLOY_FAMILY_MISMATCH"
                    for t in sources["Q355B"]["intercepted_tickets"]
                )
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
