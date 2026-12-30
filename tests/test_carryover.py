"""Everything valid in a metric view carries over; only `imports` is expanded."""

import textwrap
import unittest

from mvgen.generate import generate, header

from .helpers import TempProjectCase


def dedent(text: str) -> str:
    return textwrap.dedent(text).lstrip()


class CarryOverTest(TempProjectCase):
    def generated(self, rel_spec: str) -> str:
        result = generate(self.root, self.out)
        self.assertEqual(result.errors, [])
        self.assertEqual(result.warnings, [])
        text = (self.out / rel_spec).with_suffix(".yaml").read_text()
        head = header(rel_spec)
        self.assertTrue(text.startswith(head))
        return text[len(head):]

    def test_spec_without_imports_is_copied_byte_for_byte(self):
        spec = dedent("""
            # Inpatient census
            version: 1.1   # metric view language version

            comment: 'Census'
            source: hls.clinical.admissions
            filter: status <> 'VOID'
            joins:
              - name: unit
                source: hls.ref.units
                on: source.unit_id = unit.unit_id
                joins:
                  - name: facility
                    source: hls.ref.facilities
                    on: unit.facility_id = facility.id
            dimensions:
              # unit level
              - name: unit_name
                display_name: Unit
                expr: unit.unit_name
                synonyms:
                  - ward
                  - floor

              - name: facility
                expr: "unit.facility.name"
            measures:
              - name: discharges
                expr: COUNT(DISTINCT admission_id)
                format: {type: number}
              - name: trailing_7d
                expr: COUNT(DISTINCT admission_id)
                window:
                  - order: unit_name
                    range: trailing 7 day
                    semiadditive: last
              - name: los
                expr: >
                  AVG(DATEDIFF(discharge_ts,
                  admit_ts))
            materialization:
              schedule: every 6 hours
              mode: relaxed
            some_future_key:
              anything: [1, 2]
            # end of file
        """)
        self.write({"ip/census.yml": spec})
        self.assertEqual(self.generated("ip/census.yml"), spec)

    def test_only_imports_and_tool_keys_are_removed(self):
        self.write({
            "lib/stats.yml": dedent("""
                measures:
                  - name: total
                    expr: SUM(VAR)
            """),
            "v.yml": dedent("""
                # header comment
                version: 1.1
                kind: metric_view
                name: v
                source: t   # the fact table
                # import block comment
                imports:
                  - from: lib/stats.yml   # stats
                    measures: [{name: total, column: amt}]
                comment: after imports
            """),
        })
        self.assertEqual(
            self.generated("v.yml"),
            dedent("""
                # header comment
                version: 1.1
                source: t   # the fact table
                measures:
                  # Imported from lib/stats.yml: total
                  - name: total
                    expr: SUM(amt)
                comment: after imports
            """),
        )

    def test_imported_items_keep_their_text_comments_and_metadata(self):
        self.write({
            "lib/time.yml": dedent("""
                # library header (not copied)
                dimensions:

                  # Month of the event.
                  # Uses DATE_TRUNC.
                  - name: event_month
                    expr: DATE_TRUNC('MONTH', VAR)   # VAR = event timestamp
                    display_name: Month
                    synonyms: [period, month]
                    format: {type: date, date_format: year_month_day}
                    some_future_item_key: kept
                  - name: shift
                    expr: |
                      CASE WHEN HOUR(VAR) BETWEEN 7 AND 18
                        THEN 'Day' ELSE 'Night' END
            """),
            "v.yml": dedent("""
                version: 1.1
                source: t
                imports:
                  - {from: lib/time.yml, column: arrival_ts, dimensions: '*'}
                measures:
                  - name: c
                    expr: COUNT(1)
            """),
        })
        self.assertEqual(
            self.generated("v.yml"),
            dedent("""
                version: 1.1
                source: t
                dimensions:
                  # Imported from lib/time.yml: event_month
                  # Month of the event.
                  # Uses DATE_TRUNC.
                  - name: event_month
                    expr: DATE_TRUNC('MONTH', arrival_ts)   # VAR = event timestamp
                    display_name: Month
                    synonyms: [period, month]
                    format: {type: date, date_format: year_month_day}
                    some_future_item_key: kept
                  # Imported from lib/time.yml: shift
                  - name: shift
                    expr: |
                      CASE WHEN HOUR(arrival_ts) BETWEEN 7 AND 18
                        THEN 'Day' ELSE 'Night' END
                measures:
                  - name: c
                    expr: COUNT(1)
            """),
        )

    def test_rename_override_and_added_metadata_edit_the_text(self):
        self.write({
            "lib/stats.yml": dedent("""
                measures:
                  # generic sum
                  - name: total
                    expr: "SUM(VAR)"
                    comment: Sum of the column
                    defaults:
                      VAR: amount
            """),
            "v.yml": dedent("""
                version: 1.1
                source: t
                imports:
                  - from: lib/stats.yml
                    measures:
                      - name: total
                        as: total_charges
                        column: charge_amt
                        comment: Total charges
                        synonyms: [charges, billed]
            """),
        })
        self.assertEqual(
            self.generated("v.yml"),
            dedent("""
                version: 1.1
                source: t
                measures:
                  # Imported from lib/stats.yml: total
                  # generic sum
                  - name: total_charges
                    expr: "SUM(charge_amt)"
                    comment: Total charges
                    synonyms: [charges, billed]
            """),
        )

    def test_imported_items_are_reindented_to_the_target_list(self):
        self.write({
            "lib/stats.yml": dedent("""
                measures:
                      - name: total
                        expr: SUM(VAR)
            """),
            "v.yml": dedent("""
                version: 1.1
                source: t
                imports: [{from: lib/stats.yml, measures: [{name: total, column: x}]}]
                measures:
                - name: local
                  expr: COUNT(1)
            """),
        })
        self.assertEqual(
            self.generated("v.yml"),
            dedent("""
                version: 1.1
                source: t
                measures:
                # Imported from lib/stats.yml: total
                - name: total
                  expr: SUM(x)
                - name: local
                  expr: COUNT(1)
            """),
        )

    def test_local_items_with_placeholders_and_defaults(self):
        self.write({"v.yml": dedent("""
            version: 1.1
            source: t
            measures:
              - name: revenue
                expr: SUM(VAR)  # net of refunds
                defaults: {VAR: net_amt}
        """)})
        self.assertEqual(
            self.generated("v.yml"),
            dedent("""
                version: 1.1
                source: t
                measures:
                  - name: revenue
                    expr: SUM(net_amt)  # net of refunds
            """),
        )

    def test_version_is_never_injected(self):
        self.write({"v.yml": "source: t\nmeasures: [{name: c, expr: COUNT(1)}]\n"})
        self.assertEqual(self.generated("v.yml"), "source: t\nmeasures: [{name: c, expr: COUNT(1)}]\n")

    def test_named_placeholders_are_found_without_declaring_params(self):
        self.write({
            "lib/d.yml": dedent("""
                measures:
                  - name: wait
                    expr: AVG(TIMESTAMPDIFF(MINUTE, VAR_START, VAR_END)) + VAR_POP(x) * 0
            """),
            "v.yml": dedent("""
                source: t
                imports:
                  - from: lib/d.yml
                    measures: [{name: wait, columns: {VAR_START: a, VAR_END: b}}]
            """),
        })
        self.assertIn(
            "expr: AVG(TIMESTAMPDIFF(MINUTE, a, b)) + VAR_POP(x) * 0", self.generated("v.yml")
        )

    def test_item_using_yaml_alias_falls_back_to_data_rendering(self):
        self.write({
            "lib/d.yml": dedent("""
                shared_format: &money {type: currency, currency_code: USD}
                measures:
                  - name: total
                    expr: SUM(VAR)
                    format: *money
            """),
            "v.yml": dedent("""
                source: t
                imports: [{from: lib/d.yml, measures: [{name: total, column: amt}]}]
            """),
        })
        out = self.generated("v.yml")
        self.assertNotIn("*money", out)
        self.assertEqual(
            self.load_generated(self.out / "v.yaml")["measures"],
            [{"name": "total", "expr": "SUM(amt)", "format": {"type": "currency", "currency_code": "USD"}}],
        )

    def test_flow_style_spec_falls_back_with_a_warning(self):
        self.write({
            "lib/d.yml": "measures: [{name: total, expr: SUM(VAR)}]\n",
            "v.yml": "{source: t, imports: [{from: lib/d.yml, measures: [{name: total, column: a}]}]}\n",
        })
        result = generate(self.root, self.out)
        self.assertEqual(len(result.warnings), 1)
        self.assertEqual(
            self.load_generated(self.out / "v.yaml"),
            {"source": "t", "measures": [{"name": "total", "expr": "SUM(a)"}]},
        )



class ImportMarkerTest(TempProjectCase):
    def build(self) -> str:
        result = generate(self.root, self.out)
        self.assertEqual(result.errors, [])
        return (self.out / "v.yaml").read_text()

    def test_imported_items_are_marked_and_native_items_are_not(self):
        self.write({
            "lib/time.yml": "dimensions:\n  - name: event_month\n    expr: DATE_TRUNC('MONTH', VAR)\n",
            "lib/stats.yml": "measures:\n  - name: total\n    expr: SUM(VAR)\n",
            "v.yml": dedent("""
                source: t
                imports:
                  - {from: lib/time.yml, column: ts, dimensions: [event_month]}
                  - {from: lib/stats.yml, measures: [{name: total, as: charges, column: amt}]}
                dimensions:
                  - name: unit
                    expr: unit_name
                measures:
                  - name: visits
                    expr: COUNT(1)
            """),
        })
        self.assertEqual(
            self.build().split("\n", 6)[-1],
            dedent("""
                source: t
                dimensions:
                  # Imported from lib/time.yml: event_month
                  - name: event_month
                    expr: DATE_TRUNC('MONTH', ts)
                  - name: unit
                    expr: unit_name
                measures:
                  # Imported from lib/stats.yml: total
                  - name: charges
                    expr: SUM(amt)
                  - name: visits
                    expr: COUNT(1)
            """),
        )

    def test_marker_names_the_defining_file_and_the_chain(self):
        self.write({
            "common/d.yml": "measures:\n  - name: median_minutes\n    expr: PERCENTILE_APPROX(VAR, 0.5)\n",
            "lab/defs.yml": dedent("""
                imports:
                  - {from: common/d.yml, measures: [{name: median_minutes, as: turnaround}]}
            """),
            "radiology/defs.yml": dedent("""
                imports:
                  - {from: lab/defs.yml, measures: [{name: turnaround, as: report_tat}]}
            """),
            "v.yml": dedent("""
                source: t
                imports:
                  - {from: radiology/defs.yml, measures: [{name: report_tat, column: mins}]}
            """),
        })
        self.assertIn(
            "  # Imported from common/d.yml: median_minutes (via radiology/defs.yml, lab/defs.yml)\n"
            "  - name: report_tat\n",
            self.build(),
        )

    def test_marker_is_kept_when_an_item_falls_back_to_data_rendering(self):
        self.write({
            "lib/d.yml": dedent("""
                money: &money {type: currency}
                measures:
                  - name: total
                    expr: SUM(VAR)
                    format: *money
            """),
            "v.yml": "source: t\nimports: [{from: lib/d.yml, measures: [{name: total, column: a}]}]\n",
        })
        self.assertIn("  # Imported from lib/d.yml: total\n  - name: total\n", self.build())


if __name__ == "__main__":
    unittest.main()
