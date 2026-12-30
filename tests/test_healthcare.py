"""End-to-end build of the healthcare fixture tree (tests/fixtures/healthcare)."""

import re
import shutil
import tempfile
import unittest
from pathlib import Path

from mvgen import yamlio
from mvgen.core import Project
from mvgen.generate import GENERATED_MARKER, generate

from .helpers import FIXTURES

DEPARTMENTS = {
    "clinical_care": [
        "emergency", "primary_care", "outpatient", "inpatient", "intensive_care", "surgery",
        "obgyn", "pediatrics", "cardiology", "oncology", "orthopedics", "neurology",
    ],
    "diagnostics_treatment": [
        "laboratory", "radiology", "pharmacy", "blood_bank", "anesthesia", "rehabilitation",
    ],
    "operations_admin": ["finance", "billing", "it", "facilities"],
    "patient_support": ["nursing", "case_management"],
}
PLACEHOLDER = re.compile(r"\bVAR(?:_[A-Z]+)*\b(?!\s*\()")


class HealthcareTreeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="mvgen-hc-"))
        cls.out = cls.tmp / "metric_views"
        cls.result = generate(FIXTURES, cls.out)
        cls.files = {p.relative_to(cls.out).as_posix(): p for p in cls.out.rglob("*.yaml")}

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def body(self, rel):
        return yamlio.load(self.files[rel].read_text())

    def measures(self, rel):
        return {m["name"]: m["expr"] for m in self.body(rel)["measures"]}

    def dimensions(self, rel):
        return {d["name"]: d["expr"] for d in self.body(rel).get("dimensions", [])}

    def test_build_succeeds(self):
        self.assertEqual(self.result.errors, [])
        self.assertEqual(self.result.warnings, [], "every view should keep its spec text")
        self.assertEqual(len(self.result.written), 26)

    def test_specs_are_plain_metric_views_plus_imports(self):
        for path in FIXTURES.rglob("*.yml"):
            text = path.read_text()
            self.assertNotRegex(text, r"(?m)^kind:", path)
            self.assertNotIn("params:", text, path)

    def test_spec_constructs_and_comments_carry_over(self):
        text = self.files["clinical_care/emergency/ed_throughput.yaml"].read_text()
        for expected in [
            "# Owner: ED operations analytics.\nversion: 1.1\n",
            "filter: visit_status <> 'VOID'   # exclude voided registrations\n",
            '    display_name: ED Visits\n    synonyms: [visits, arrivals, ED volume]\n',
            "  # ESI is assigned at triage\n  - name: acuity_level\n",
            "    window:\n      - order: event_date\n        range: trailing 7 day\n",
            "    expr: >\n      SUM(TIMESTAMPDIFF(MINUTE, admit_decision_ts, departure_ts)) / 60.0\n",
            # comment written above the item in common/duration_measures.yml
            "  # Median is robust to the long tail typical of wait times\n  - name: door_to_provider_minutes\n",
        ]:
            self.assertIn(expected, text)
        self.assertNotIn("imports", text)
        self.assertNotIn("defaults", text)
        census = self.body("clinical_care/inpatient/census.yaml")
        self.assertEqual(census["joins"][0]["joins"][0]["name"], "facility")
        self.assertEqual(census["materialization"]["materialized_views"][0]["name"], "monthly_by_unit")

    def test_fixture_layout_has_common_domains_and_departments(self):
        self.assertTrue((FIXTURES / "common").is_dir())
        self.assertTrue((FIXTURES / "cross_domain").is_dir())
        for domain, depts in DEPARTMENTS.items():
            for dept in depts:
                self.assertTrue((FIXTURES / domain / dept).is_dir(), f"{domain}/{dept}")

    def test_every_department_gets_a_metric_view(self):
        produced = {str(Path(rel).parent) for rel in self.files}
        for domain, depts in DEPARTMENTS.items():
            for dept in depts:
                self.assertIn(f"{domain}/{dept}", produced)
        self.assertIn("cross_domain", produced)
        self.assertFalse(any(rel.startswith("common/") for rel in self.files))

    def test_every_output_has_header_and_no_unbound_placeholders(self):
        for rel, path in self.files.items():
            text = path.read_text()
            self.assertIn(f"# {GENERATED_MARKER}", text.splitlines()[1], rel)
            body = yamlio.load(text)
            self.assertIn("source", body, rel)
            self.assertTrue(body["measures"], rel)
            for item in body["measures"] + body.get("dimensions", []):
                self.assertIsNone(PLACEHOLDER.search(item["expr"]), f"{rel}: {item}")

    def test_every_imported_item_is_marked_and_native_items_are_not(self):
        text = self.files["clinical_care/cardiology/chest_pain.yaml"].read_text()
        self.assertIn(
            "  # Imported from common/duration_measures.yml: median_duration_minutes "
            "(via clinical_care/emergency/definitions.yml)\n",
            text,
        )
        native = text.index("  - name: final_diagnosis")
        self.assertNotIn("# Imported", text[text.rindex("\n", 0, native - 1):native])
        for rel, path in self.files.items():
            # every fixture view imports something, and each import is marked
            markers = sum(l.lstrip().startswith("# Imported from ") for l in path.read_text().splitlines())
            self.assertGreater(markers, 0, rel)

    def test_check_is_clean_right_after_generate(self):
        self.assertTrue(generate(FIXTURES, self.out, check=True).ok)

    def test_emergency_simple_and_local_imports(self):
        m = self.measures("clinical_care/emergency/ed_throughput.yaml")
        self.assertEqual(m["ed_visits"], "COUNT(DISTINCT visit_id)")
        self.assertEqual(m["patient_count"], "COUNT(DISTINCT patient_id)")  # default column
        self.assertEqual(
            m["door_to_provider_minutes"],
            "PERCENTILE_APPROX(TIMESTAMPDIFF(MINUTE, arrival_ts, provider_seen_ts), 0.5)",
        )
        self.assertEqual(
            self.dimensions("clinical_care/emergency/ed_throughput.yaml")["hour_of_day"],
            "HOUR(arrival_ts)",
        )

    def test_department_imports_from_other_departments(self):
        m = self.measures("clinical_care/cardiology/chest_pain.yaml")
        self.assertIn("arrival_ts, provider_seen_ts", m["door_to_provider_minutes"])  # emergency
        self.assertIn("troponin_order_ts, troponin_result_ts", m["troponin_turnaround_minutes"])  # lab
        anesthesia = self.measures("diagnostics_treatment/anesthesia/anesthesia_cases.yaml")
        self.assertEqual(anesthesia["case_count"], "COUNT(DISTINCT anesthesia_case_id)")  # surgery
        self.assertIn("started_on_time", anesthesia["on_time_start_rate"])

    def test_department_default_overridden_by_importing_view(self):
        icu = self.measures("clinical_care/intensive_care/icu_utilization.yaml")
        self.assertEqual(icu["avg_icu_days"], "AVG(DATEDIFF(icu_out_ts, icu_in_ts))")
        inpatient = self.measures("clinical_care/inpatient/census.yaml")
        self.assertEqual(inpatient["avg_length_of_stay_days"], "AVG(DATEDIFF(discharge_ts, admit_ts))")

    def test_prefix_import(self):
        m = self.measures("clinical_care/pediatrics/peds_ed.yaml")
        self.assertEqual(
            sorted(m),
            ["peds_door_to_provider_minutes", "peds_ed_admission_rate", "peds_ed_visits",
             "peds_left_without_being_seen_rate"],
        )

    def test_expression_column_override(self):
        m = self.measures("operations_admin/facilities/work_orders.yaml")
        self.assertEqual(m["maintenance_cost"], "SUM(labor_cost + parts_cost)")

    def test_cross_domain_scorecard(self):
        rel = "cross_domain/hospital_scorecard.yaml"
        m = self.measures(rel)
        self.assertEqual(m["readmission_rate_30d"], "MEASURE(readmissions_30d) / NULLIF(MEASURE(discharges), 0)")
        self.assertEqual(m["left_without_being_seen_rate"], "AVG(CASE WHEN left_without_being_seen THEN 1.0 ELSE 0.0 END)")
        self.assertEqual(m["gross_charges"], "SUM(fin.gross_charge_amt)")  # finance default overridden
        self.assertEqual(m["net_revenue"], "SUM(fin.gross_charge_amt) - SUM(fin.contractual_adj_amt)")
        self.assertEqual(m["fall_rate"], "AVG(CASE WHEN inpatient_fall THEN 1.0 ELSE 0.0 END)")
        self.assertEqual(self.dimensions(rel)["event_month"], "DATE_TRUNC('MONTH', source.discharge_ts)")
        self.assertEqual(self.body(rel)["joins"][0]["on"], "source.encounter_id = fin.encounter_id")

    def test_every_definitions_file_resolves(self):
        project = Project(FIXTURES)
        defs = [p for p in project.spec_files() if project.kind(p) == "definitions"]
        self.assertGreaterEqual(len(defs), 15)
        for p in defs:
            project.exports(p)


if __name__ == "__main__":
    unittest.main()
