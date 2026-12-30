"""Import resolution: simple, multiple and transitive imports, and column overrides."""

import unittest

from mvgen.core import MvgenError

from .helpers import COMMON, TempProjectCase


class SimpleImportTest(TempProjectCase):
    def test_import_measure_with_column_override(self):
        self.write({**COMMON, "er/visits.yml": """
            kind: metric_view
            source: hls.er.visits
            imports:
              - from: common/stats.yml
                measures:
                  - name: total
                    column: charge_amt
        """})
        m = self.measures(self.view("er/visits.yml"))
        self.assertEqual(m["total"]["expr"], "SUM(charge_amt)")
        self.assertEqual(m["total"]["comment"], "Sum of the column")

    def test_string_form_uses_definition_default(self):
        self.write({**COMMON, "er/visits.yml": """
            kind: metric_view
            source: hls.er.visits
            imports:
              - from: common/patients.yml
                measures: [patient_count]
        """})
        m = self.measures(self.view("er/visits.yml"))
        self.assertEqual(m["patient_count"]["expr"], "COUNT(DISTINCT patient_id)")

    def test_measure_without_placeholder_needs_no_column(self):
        self.write({**COMMON, "er/visits.yml": """
            kind: metric_view
            source: hls.er.visits
            imports:
              - {from: common/stats.yml, measures: [row_count]}
        """})
        self.assertEqual(self.measures(self.view("er/visits.yml"))["row_count"]["expr"], "COUNT(1)")

    def test_import_dimensions(self):
        self.write({**COMMON, "er/visits.yml": """
            kind: metric_view
            source: hls.er.visits
            imports:
              - from: common/time.yml
                column: arrival_ts
                dimensions: [event_date, event_month]
              - {from: common/stats.yml, measures: [row_count]}
        """})
        d = self.dimensions(self.view("er/visits.yml"))
        self.assertEqual(d["event_date"]["expr"], "DATE(arrival_ts)")
        self.assertEqual(d["event_month"]["expr"], "DATE_TRUNC('MONTH', arrival_ts)")

    def test_import_all_with_star(self):
        self.write({**COMMON, "er/visits.yml": """
            kind: metric_view
            source: t
            imports:
              - {from: common/time.yml, column: ts, dimensions: '*'}
              - {from: common/stats.yml, measures: [row_count]}
        """})
        self.assertEqual(list(self.dimensions(self.view("er/visits.yml"))), ["event_date", "event_month"])

    def test_rename_prefix_and_metadata_override(self):
        self.write({**COMMON, "er/visits.yml": """
            kind: metric_view
            source: t
            imports:
              - from: common/stats.yml
                measures:
                  - name: total
                    as: total_charges
                    column: charge_amt
                    comment: Total ED charges
                    synonyms: [charges]
                    format: {type: currency, currency_code: USD}
              - from: common/patients.yml
                prefix: ed_
                measures: [patient_count]
        """})
        m = self.measures(self.view("er/visits.yml"))
        self.assertEqual(
            m["total_charges"],
            {
                "name": "total_charges",
                "expr": "SUM(charge_amt)",
                "comment": "Total ED charges",
                "synonyms": ["charges"],
                "format": {"type": "currency", "currency_code": "USD"},
            },
        )
        self.assertIn("ed_patient_count", m)

    def test_same_definition_imported_twice_under_different_names(self):
        self.write({**COMMON, "icu/stays.yml": """
            kind: metric_view
            source: t
            imports:
              - from: common/stats.yml
                measures:
                  - {name: flag_rate, as: ventilator_rate, column: on_vent}
                  - {name: flag_rate, as: mortality_rate, column: expired}
        """})
        m = self.measures(self.view("icu/stays.yml"))
        self.assertEqual(m["ventilator_rate"]["expr"], "AVG(CASE WHEN on_vent THEN 1.0 ELSE 0.0 END)")
        self.assertEqual(m["mortality_rate"]["expr"], "AVG(CASE WHEN expired THEN 1.0 ELSE 0.0 END)")

    def test_local_items_are_kept_after_imports(self):
        self.write({**COMMON, "er/visits.yml": """
            kind: metric_view
            source: t
            imports:
              - {from: common/stats.yml, measures: [row_count]}
            dimensions:
              - {name: acuity, expr: esi_level}
            measures:
              - {name: admits, expr: "SUM(CASE WHEN admitted THEN 1 ELSE 0 END)"}
        """})
        body = self.view("er/visits.yml")
        self.assertEqual(list(self.measures(body)), ["row_count", "admits"])
        self.assertEqual(self.dimensions(body)["acuity"]["expr"], "esi_level")


class MultipleImportTest(TempProjectCase):
    def test_imports_from_several_definition_files(self):
        self.write({**COMMON, "er/visits.yml": """
            kind: metric_view
            source: hls.er.visits
            imports:
              - from: common/time.yml
                column: arrival_ts
                dimensions: [event_month]
              - from: common/stats.yml
                measures:
                  - {name: average, as: avg_wait, column: wait_minutes}
              - from: common/patients.yml
                measures: [patient_count]
        """})
        body = self.view("er/visits.yml")
        self.assertEqual(self.dimensions(body)["event_month"]["expr"], "DATE_TRUNC('MONTH', arrival_ts)")
        self.assertEqual(
            {k: v["expr"] for k, v in self.measures(body).items()},
            {"avg_wait": "AVG(wait_minutes)", "patient_count": "COUNT(DISTINCT patient_id)"},
        )

    def test_import_from_another_department(self):
        self.write({**COMMON,
            "clinical/lab/definitions.yml": """
                kind: definitions
                measures:
                  - name: turnaround_minutes
                    params: [VAR_START, VAR_END]
                    expr: AVG(TIMESTAMPDIFF(MINUTE, VAR_START, VAR_END))
            """,
            "clinical/cardiology/chest_pain.yml": """
                kind: metric_view
                source: t
                imports:
                  - from: clinical/lab/definitions.yml
                    measures:
                      - name: turnaround_minutes
                        as: troponin_tat
                        columns: {VAR_START: trop_order_ts, VAR_END: trop_result_ts}
            """,
        })
        m = self.measures(self.view("clinical/cardiology/chest_pain.yml"))
        self.assertEqual(
            m["troponin_tat"]["expr"], "AVG(TIMESTAMPDIFF(MINUTE, trop_order_ts, trop_result_ts))"
        )

    def test_relative_import_path(self):
        self.write({**COMMON,
            "er/definitions.yml": """
                kind: definitions
                measures: [{name: lwbs_rate, expr: "AVG(CASE WHEN VAR THEN 1.0 ELSE 0.0 END)"}]
            """,
            "er/views/flow.yml": """
                kind: metric_view
                source: t
                imports:
                  - {from: ../definitions.yml, measures: [{name: lwbs_rate, column: lwbs}]}
            """,
        })
        self.assertIn("lwbs", self.measures(self.view("er/views/flow.yml"))["lwbs_rate"]["expr"])

    def test_extension_is_optional_in_from(self):
        self.write({**COMMON, "v.yml": """
            kind: metric_view
            source: t
            imports: [{from: common/stats, measures: [row_count]}]
        """})
        self.assertIn("row_count", self.measures(self.view("v.yml")))

    def test_transitive_reexport_from_department_definitions(self):
        self.write({**COMMON,
            "finance/definitions.yml": """
                kind: definitions
                imports:
                  - from: common/stats.yml
                    measures:
                      - {name: total, as: gross_charges, column: gross_amt}
                measures:
                  - name: margin
                    expr: (MEASURE(gross_charges) - SUM(cost_amt)) / NULLIF(MEASURE(gross_charges), 0)
            """,
            "cross/scorecard.yml": """
                kind: metric_view
                source: t
                imports:
                  - {from: finance/definitions.yml, measures: [gross_charges, margin]}
            """,
        })
        m = self.measures(self.view("cross/scorecard.yml"))
        self.assertEqual(m["gross_charges"]["expr"], "SUM(gross_amt)")
        self.assertIn("MEASURE(gross_charges)", m["margin"]["expr"])

    def test_cross_domain_view_imports_from_multiple_domains(self):
        self.write({**COMMON,
            "clinical/er/definitions.yml": """
                kind: definitions
                measures: [{name: ed_visits, expr: COUNT(DISTINCT VAR), defaults: {VAR: visit_id}}]
            """,
            "ops/finance/definitions.yml": """
                kind: definitions
                imports:
                  - {from: common/stats.yml, measures: [{name: total, as: revenue, column: net_amt}]}
            """,
            "support/nursing/definitions.yml": """
                kind: definitions
                imports:
                  - {from: common/stats.yml, measures: [{name: flag_rate, as: fall_rate}]}
            """,
            "cross_domain/exec.yml": """
                kind: metric_view
                source: hls.enterprise.facts
                imports:
                  - {from: clinical/er/definitions.yml, measures: [ed_visits]}
                  - {from: ops/finance/definitions.yml, measures: [revenue]}
                  - {from: support/nursing/definitions.yml, measures: [{name: fall_rate, column: had_fall}]}
            """,
        })
        m = {k: v["expr"] for k, v in self.measures(self.view("cross_domain/exec.yml")).items()}
        self.assertEqual(
            m,
            {
                "ed_visits": "COUNT(DISTINCT visit_id)",
                "revenue": "SUM(net_amt)",
                "fall_rate": "AVG(CASE WHEN had_fall THEN 1.0 ELSE 0.0 END)",
            },
        )


class ColumnOverrideTest(TempProjectCase):
    def test_columns_mapping_binds_named_placeholders(self):
        self.write({**COMMON, "billing/rc.yml": """
            kind: metric_view
            source: t
            imports:
              - from: common/stats.yml
                measures:
                  - name: ratio
                    as: collection_rate
                    columns: {VAR_NUM: paid_amt, VAR_DEN: billed_amt}
        """})
        m = self.measures(self.view("billing/rc.yml"))
        self.assertEqual(m["collection_rate"]["expr"], "SUM(paid_amt) / NULLIF(SUM(billed_amt), 0)")

    def test_override_replaces_definition_default(self):
        self.write({**COMMON, "v.yml": """
            kind: metric_view
            source: t
            imports:
              - {from: common/patients.yml, measures: [{name: patient_count, column: mrn}]}
        """})
        self.assertEqual(self.measures(self.view("v.yml"))["patient_count"]["expr"], "COUNT(DISTINCT mrn)")

    def test_column_can_be_qualified_or_an_expression(self):
        self.write({**COMMON, "v.yml": """
            kind: metric_view
            source: t
            imports:
              - from: common/stats.yml
                measures:
                  - {name: total, as: a, column: fin.gross_amt}
                  - {name: total, as: b, column: labor_cost + parts_cost}
        """})
        m = self.measures(self.view("v.yml"))
        self.assertEqual(m["a"]["expr"], "SUM(fin.gross_amt)")
        self.assertEqual(m["b"]["expr"], "SUM(labor_cost + parts_cost)")

    def test_import_level_column_applies_to_every_item(self):
        self.write({**COMMON, "v.yml": """
            kind: metric_view
            source: t
            imports:
              - from: common/stats.yml
                column: amount
                measures: [total, average, row_count]
        """})
        m = self.measures(self.view("v.yml"))
        self.assertEqual(m["total"]["expr"], "SUM(amount)")
        self.assertEqual(m["average"]["expr"], "AVG(amount)")
        self.assertEqual(m["row_count"]["expr"], "COUNT(1)")

    def test_item_column_beats_import_level_column(self):
        self.write({**COMMON, "v.yml": """
            kind: metric_view
            source: t
            imports:
              - from: common/stats.yml
                column: amount
                measures: [total, {name: average, column: other}]
        """})
        m = self.measures(self.view("v.yml"))
        self.assertEqual(m["total"]["expr"], "SUM(amount)")
        self.assertEqual(m["average"]["expr"], "AVG(other)")

    def test_definitions_file_binding_is_a_default_that_views_can_override(self):
        self.write({**COMMON,
            "finance/definitions.yml": """
                kind: definitions
                imports:
                  - {from: common/stats.yml, measures: [{name: total, as: gross_charges, column: gross_amt}]}
            """,
            "finance/pnl.yml": """
                kind: metric_view
                source: t
                imports: [{from: finance/definitions.yml, measures: [gross_charges]}]
            """,
            "cross/scorecard.yml": """
                kind: metric_view
                source: t
                joins: [{name: fin, source: f, "on": source.id = fin.id}]
                imports:
                  - {from: finance/definitions.yml, measures: [{name: gross_charges, column: fin.gross_amt}]}
            """,
        })
        self.assertEqual(self.measures(self.view("finance/pnl.yml"))["gross_charges"]["expr"], "SUM(gross_amt)")
        self.assertEqual(
            self.measures(self.view("cross/scorecard.yml"))["gross_charges"]["expr"], "SUM(fin.gross_amt)"
        )

    def test_metric_view_binding_is_final(self):
        self.write({**COMMON,
            "a.yml": """
                kind: metric_view
                source: t
                imports: [{from: common/stats.yml, measures: [{name: total, column: x}]}]
            """,
            "b.yml": """
                kind: metric_view
                source: t
                imports: [{from: a.yml, measures: [{name: total, column: y}]}]
            """,
        })
        with self.assertRaisesRegex(MvgenError, "no such placeholder VAR"):
            self.view("b.yml")

    def test_missing_column_is_an_error(self):
        self.write({**COMMON, "v.yml": """
            kind: metric_view
            source: t
            imports: [{from: common/stats.yml, measures: [total]}]
        """})
        with self.assertRaisesRegex(MvgenError, r"measures.total: placeholder\(s\) VAR not bound"):
            self.view("v.yml")

    def test_partially_bound_multi_param_is_an_error(self):
        self.write({**COMMON, "v.yml": """
            kind: metric_view
            source: t
            imports: [{from: common/stats.yml, measures: [{name: ratio, columns: {VAR_NUM: a}}]}]
        """})
        with self.assertRaisesRegex(MvgenError, "VAR_DEN not bound"):
            self.view("v.yml")

    def test_unknown_placeholder_is_an_error(self):
        self.write({**COMMON, "v.yml": """
            kind: metric_view
            source: t
            imports: [{from: common/stats.yml, measures: [{name: ratio, columns: {VAR_NUMERATOR: a}}]}]
        """})
        with self.assertRaisesRegex(MvgenError, "no such placeholder VAR_NUMERATOR"):
            self.view("v.yml")

    def test_unused_import_level_column_is_an_error(self):
        self.write({**COMMON, "v.yml": """
            kind: metric_view
            source: t
            imports: [{from: common/stats.yml, column: amt, measures: [row_count]}]
        """})
        with self.assertRaisesRegex(MvgenError, "match no imported item"):
            self.view("v.yml")


class ValidationTest(TempProjectCase):
    def check_error(self, files, pattern, view="v.yml"):
        self.write({**COMMON, **files})
        with self.assertRaisesRegex(MvgenError, pattern):
            self.view(view)

    def test_missing_import_file(self):
        self.check_error(
            {"v.yml": "kind: metric_view\nsource: t\nimports: [{from: nope.yml, measures: [x]}]\n"},
            "imported file not found: nope.yml",
        )

    def test_missing_item_lists_available_names(self):
        self.check_error(
            {"v.yml": "kind: metric_view\nsource: t\nimports: [{from: common/stats.yml, measures: [sum]}]\n"},
            "measure 'sum' not found .*Available: average, flag_rate, ratio, row_count, total",
        )

    def test_duplicate_name(self):
        self.check_error(
            {"v.yml": """
                kind: metric_view
                source: t
                imports: [{from: common/stats.yml, measures: [row_count]}]
                measures: [{name: row_count, expr: COUNT(*)}]
            """},
            "duplicate name 'row_count'",
        )

    def test_import_cycle(self):
        self.check_error(
            {
                "a.yml": "kind: definitions\nimports: [{from: b.yml, measures: '*'}]\n",
                "b.yml": "kind: definitions\nimports: [{from: a.yml, measures: '*'}]\n",
                "v.yml": "kind: metric_view\nsource: t\nimports: [{from: a.yml, measures: '*'}]\n",
            },
            "import cycle: a.yml -> b.yml -> a.yml",
        )

    def test_measure_reference_must_be_imported(self):
        self.check_error(
            {
                "fin.yml": """
                    kind: definitions
                    measures:
                      - {name: revenue, expr: SUM(amt)}
                      - {name: margin, expr: MEASURE(revenue) - SUM(cost)}
                """,
                "v.yml": "kind: metric_view\nsource: t\nimports: [{from: fin.yml, measures: [margin]}]\n",
            },
            r"references MEASURE\(revenue\)",
        )

    def test_declared_param_must_be_used(self):
        self.check_error(
            {
                "d.yml": "kind: definitions\nmeasures: [{name: m, params: [VAR_A, VAR_B], expr: SUM(VAR_A)}]\n",
                "v.yml": "kind: metric_view\nsource: t\nimports: [{from: d.yml, measures: [m]}]\n",
            },
            "params declared but not used in expr: VAR_B",
        )

    def test_invalid_kind(self):
        self.check_error({"v.yml": "kind: cube\nsource: t\n"}, "'kind' must be one of")

    def test_explicit_metric_view_kind_needs_source(self):
        self.check_error({"v.yml": "kind: metric_view\nmeasures: [{name: c, expr: COUNT(1)}]\n"},
                         "'source' is required")

    def test_expr_cannot_be_overridden_on_import(self):
        self.check_error(
            {"v.yml": "kind: metric_view\nsource: t\nimports: [{from: common/stats.yml, measures: [{name: total, expr: x}]}]\n"},
            "cannot override expr",
        )

    def test_file_without_source_is_a_library_not_a_view(self):
        self.check_error({"v.yml": "measures: [{name: c, expr: COUNT(1)}]\n"}, "not a metric view")


class PassthroughTest(TempProjectCase):
    def test_metric_view_keys_pass_through_in_order(self):
        self.write({**COMMON, "v.yml": """
            kind: metric_view
            version: 1.1
            source: hls.clinical.admissions
            filter: status <> 'VOID'
            comment: Inpatient
            joins:
              - name: unit
                source: hls.ref.units
                on: source.unit_id = unit.unit_id
            materialization:
              schedule: every 6 hours
              mode: relaxed
            imports: [{from: common/stats.yml, measures: [row_count]}]
        """})
        body = self.view("v.yml")
        # same order as the spec; imported measures take the place of `imports`
        self.assertEqual(
            list(body), ["version", "source", "filter", "comment", "joins", "materialization", "measures"]
        )
        # `on` must stay a string key (PyYAML would load it as True).
        self.assertEqual(body["joins"][0]["on"], "source.unit_id = unit.unit_id")
        self.assertNotIn("kind", body)
        self.assertNotIn("imports", body)

    def test_generator_only_item_keys_are_dropped(self):
        self.write({**COMMON, "v.yml": "kind: metric_view\nsource: t\nimports: [{from: common/patients.yml, measures: [patient_count]}]\n"})
        self.assertNotIn("defaults", self.measures(self.view("v.yml"))["patient_count"])


if __name__ == "__main__":
    unittest.main()
