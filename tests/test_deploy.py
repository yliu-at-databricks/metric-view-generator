"""scripts/deploy_metric_views.py: planning, SQL text, and deploying via a fake client."""

import contextlib
import importlib.util
import io
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from mvgen.generate import generate

from .helpers import FIXTURES

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "deploy_metric_views.py"
_spec = importlib.util.spec_from_file_location("deploy_metric_views", _SCRIPT)
deploy_mod = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = deploy_mod  # dataclasses look the module up here
_spec.loader.exec_module(deploy_mod)

VIEW = "version: 1.1\nsource: hls.er.visits\nmeasures:\n  - name: n\n    expr: COUNT(1)\n"


def _resp(state, sid="s1", message=None):
    error = SimpleNamespace(message=message) if message else None
    return SimpleNamespace(statement_id=sid, status=SimpleNamespace(state=SimpleNamespace(value=state), error=error))


class FakeStatements:
    """Mimics WorkspaceClient().statement_execution."""

    def __init__(self, script=None):
        self.script = script or {}  # substring of SQL -> list of states returned in order
        self.executed = []
        self.cancelled = []
        self._pending = {}

    def execute_statement(self, statement, warehouse_id, wait_timeout):
        self.executed.append((warehouse_id, statement))
        states = next((list(v) for k, v in self.script.items() if k in statement), ["SUCCEEDED"])
        sid = f"s{len(self.executed)}"
        self._pending[sid] = states
        return self._next(sid)

    def get_statement(self, sid):
        return self._next(sid)

    def cancel_execution(self, sid):
        self.cancelled.append(sid)

    def _next(self, sid):
        states = self._pending[sid]
        state = states.pop(0) if len(states) > 1 else states[0]
        resp = _resp(state, sid, "boom: bad column" if state == "FAILED" else None)
        sql = self.executed[int(sid[1:]) - 1][1]
        if state == "SUCCEEDED" and sql.startswith("SELECT"):
            resp.result = SimpleNamespace(data_array=[["42", "0.5"]])
        return resp


class DeployTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mvgen-deploy-")).resolve()
        self.dir = self.tmp / "views"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, files):
        for rel, text in files.items():
            p = self.dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")

    def run_main(self, *args, client=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = deploy_mod.main(["--dir", str(self.dir), *args], client=client)
        return code, out.getvalue(), err.getvalue()

    # --- planning and SQL ---------------------------------------------------

    def test_create_sql_wraps_yaml_verbatim(self):
        self.write({"er/flow.yaml": "# keep me\n" + VIEW})
        [p] = deploy_mod.plan(self.dir, "main", "metrics")
        self.assertEqual(
            p.create_sql(),
            "CREATE OR REPLACE VIEW `main`.`metrics`.`flow`\nWITH METRICS\nLANGUAGE YAML\n"
            "AS $$\n# keep me\n" + VIEW + "$$",
        )

    def test_schema_placeholders_and_identifier_quoting(self):
        self.write({"clinical_care/emergency/ed.yaml": VIEW, "top.yaml": VIEW})
        plans = {p.name: p for p in deploy_mod.plan(self.dir, "analytics", "{domain}__{folder}")}
        self.assertEqual(plans["ed"].schema, "clinical_care__clinical_care_emergency")
        self.assertEqual(deploy_mod.quote_ident("we`ird"), "`we``ird`")
        with self.assertRaisesRegex(ValueError, "empty name"):
            deploy_mod.plan(self.dir, "analytics", "{domain}")  # top.yaml has no domain

    def test_rejects_bad_inputs_and_collisions(self):
        self.write({
            "a/dup.yaml": VIEW,
            "b/dup.yaml": VIEW,
            "lib.yaml": "measures: []\n",
            "dollar.yaml": VIEW + "comment: 'costs $$'\n",
            "broken.yaml": "source: [\n",
        })
        with self.assertRaises(ValueError) as cm:
            deploy_mod.plan(self.dir, "main", "metrics")
        msg = str(cm.exception)
        self.assertIn("view main.metrics.dup is also produced by a/dup.yaml", msg)
        self.assertIn("lib.yaml: not a metric view", msg)
        self.assertIn("dollar.yaml: contains '$$'", msg)
        self.assertIn("broken.yaml: invalid YAML", msg)
        # Per-folder schemas make the duplicate names distinct.
        self.assertEqual(len(deploy_mod.plan(self.dir, "main", "{folder}", [Path("a/dup.yaml"), Path("b/dup.yaml")])), 2)

    def test_dry_run_prints_sql_without_a_client(self):
        self.write({"er/flow.yaml": VIEW})
        code, out, _ = self.run_main("--catalog", "main", "--schema", "{domain}", "--create-schemas", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("CREATE SCHEMA IF NOT EXISTS `main`.`er`;", out)
        self.assertIn("-- er/flow.yaml\nCREATE OR REPLACE VIEW `main`.`er`.`flow`", out)

    def test_healthcare_build_plans_every_view(self):
        out = self.tmp / "build"
        result = generate(FIXTURES, out)
        self.assertFalse(result.errors)
        plans = deploy_mod.plan(out, "analytics", "{domain}")
        self.assertEqual(len(plans), len(result.written))
        self.assertIn(("cross_domain", "hospital_scorecard"), {(p.schema, p.name) for p in plans})

    # --- deploying ------------------------------------------------------------

    def test_deploys_each_view_and_creates_schemas(self):
        self.write({"er/flow.yaml": VIEW, "lab/tat.yaml": VIEW})
        fake = SimpleNamespace(statement_execution=FakeStatements({"flow": ["PENDING", "RUNNING", "SUCCEEDED"]}))
        code, out, err = self.run_main("--catalog", "main", "--schema", "{domain}", "--warehouse-id", "wh1",
                                       "--create-schemas", client=fake)
        self.assertEqual(code, 0, err)
        sqls = [s for _, s in fake.statement_execution.executed]
        self.assertEqual(sqls[:2], ["CREATE SCHEMA IF NOT EXISTS `main`.`er`", "CREATE SCHEMA IF NOT EXISTS `main`.`lab`"])
        self.assertEqual(len(sqls), 4)
        self.assertTrue(all(w == "wh1" for w, _ in fake.statement_execution.executed))
        self.assertIn("deploy: 2 metric view(s) deployed", out)

    def test_reports_failures_and_keeps_going_unless_fail_fast(self):
        self.write({"a.yaml": VIEW, "b.yaml": VIEW, "c.yaml": VIEW})
        fake = SimpleNamespace(statement_execution=FakeStatements({"`a`": ["FAILED"]}))
        code, out, err = self.run_main("--catalog", "m", "--schema", "s", "--warehouse-id", "w", client=fake)
        self.assertEqual(code, 1)
        self.assertIn("error: a.yaml -> m.s.a: FAILED: boom: bad column", err)
        self.assertEqual(len(fake.statement_execution.executed), 3)

        fake = SimpleNamespace(statement_execution=FakeStatements({"`a`": ["FAILED"]}))
        code, _, _ = self.run_main("--catalog", "m", "--schema", "s", "--warehouse-id", "w", "--fail-fast", client=fake)
        self.assertEqual(code, 1)
        self.assertEqual(len(fake.statement_execution.executed), 1)

    def test_timeout_cancels_statement(self):
        fake = SimpleNamespace(statement_execution=FakeStatements({"x": ["RUNNING"]}))
        with self.assertRaisesRegex(deploy_mod.StatementError, "timed out"):
            deploy_mod.run_sql(fake, "w", "select x", timeout=-1, sleep=lambda s: None)
        self.assertEqual(fake.statement_execution.cancelled, ["s1"])

    # --- --rename-catalog ----------------------------------------------------

    def rename(self, text, *pairs):
        return deploy_mod.rename_catalogs(text, deploy_mod.parse_renames(list(pairs)), set())

    def test_rename_rewrites_view_and_nested_join_sources_only(self):
        text = (
            "# hls.clinical is mentioned in a comment\n"
            "version: 1.1\n"
            "source: hls.clinical.admissions   # main table\n"
            "joins:\n"
            "  - name: unit\n"
            "    source: \"`HLS`.ref.nursing_units\"\n"
            "    on: source.unit_id = unit.unit_id\n"
            "    joins:\n"
            "      - name: facility\n"
            "        source: hlsx.ref.facilities\n"
            "        on: unit.facility_id = facility.facility_id\n"
            "measures:\n"
            "  - name: n\n"
            "    expr: COUNT(1)\n"
        )
        out = self.rename(text, "hls=dev_hls")
        self.assertEqual(out, text.replace("source: hls.", "source: dev_hls.")
                                  .replace('source: "`HLS`.', 'source: "`dev_hls`.'))
        self.assertIn("# hls.clinical is mentioned in a comment", out)
        self.assertIn("hlsx.ref.facilities", out)  # a different catalog that merely starts with hls

    def test_rename_handles_sql_sources_and_names_needing_backticks(self):
        text = ("version: 1.1\nsource: |\n  SELECT * FROM hls.er.visits v\n  JOIN `hls`.ref.p USING (pid)\n"
                "measures:\n  - name: n\n    expr: COUNT(1)\n")
        out = self.rename(text, "hls=dev")
        self.assertIn("FROM dev.er.visits v\n  JOIN `dev`.ref.p", out)
        out = self.rename(VIEW, "hls=qa-sandbox")
        self.assertIn('source: "`qa-sandbox`.er.visits"\n', out)
        self.assertEqual(deploy_mod.yaml.safe_load(out)["source"], "`qa-sandbox`.er.visits")

    def test_rename_refuses_what_it_cannot_rewrite_safely(self):
        flow = "version: 1.1\nsource: hls.er.v\njoins: [{name: p, source: hls.ref.p, 'on': x}]\n"
        with self.assertRaisesRegex(ValueError, "could not rename the catalog safely"):
            self.rename(flow, "hls=dev")
        for bad in ("hls", "=dev", "hls="):
            with self.assertRaisesRegex(ValueError, "OLD=NEW"):
                deploy_mod.parse_renames([bad])
        with self.assertRaisesRegex(ValueError, "given twice"):
            deploy_mod.parse_renames(["hls=a", "HLS=b"])

    def test_rename_cli_and_unused_rename_error(self):
        self.write({"er/flow.yaml": VIEW})
        code, out, err = self.run_main("--catalog", "dev", "--schema", "m", "--rename-catalog", "hls=dev_hls",
                                       "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn("source: dev_hls.er.visits", out)
        self.assertIn("CREATE OR REPLACE VIEW `dev`.`m`.`flow`", out)
        self.assertEqual((self.dir / "er/flow.yaml").read_text(), VIEW)  # file on disk untouched
        code, _, err = self.run_main("--catalog", "dev", "--schema", "m", "--rename-catalog", "hsl=dev", "--dry-run")
        self.assertEqual(code, 2)
        self.assertIn("no source uses catalog 'hsl'", err)
        code, _, err = self.run_main("--catalog", "dev", "--schema", "m", "--rename-schema", "hls.nope=a.b", "--dry-run")
        self.assertEqual(code, 2)
        self.assertIn("no source uses schema 'hls.nope'", err)

    def test_rename_schema_specific_wildcard_and_precedence(self):
        text = ("version: 1.1\nsource: hls.er.visits\njoins:\n"
                "  - name: p\n    source: \"`HLS`.`ref`.patients\"\n    on: source.pid = p.pid\n"
                "  - name: f\n    source: hls.fin.charges\n    on: source.id = f.id\n"
                "measures:\n  - name: n\n    expr: COUNT(1)\n")
        r = deploy_mod.parse_renames(["hls=other"], ["hls.*=dev.sandbox", "hls.fin=dev.finance"])
        hits = set()
        out = deploy_mod.rename_catalogs(text, r, hits)
        self.assertIn("source: dev.sandbox.visits\n", out)
        self.assertIn('source: "`dev`.`sandbox`.patients"\n', out)   # quoting kept
        self.assertIn("source: dev.finance.charges\n", out)          # specific beats wildcard
        self.assertEqual(hits, {"hls.*", "hls.fin"})                  # catalog rule never needed
        for bad in (["hls=dev"], ["hls.*=dev"], ["hls.x=dev.*"], ["a.b.c=d.e"]):
            with self.assertRaises(ValueError):
                deploy_mod.parse_renames([], bad)

    def test_two_part_names_are_not_treated_as_catalogs(self):
        text = "version: 1.1\nsource: |\n  SELECT hls.x FROM hls.er.visits hls\nmeasures: []\n"
        out = deploy_mod.rename_catalogs(text, deploy_mod.parse_renames(["hls=dev"]), set())
        self.assertIn("SELECT hls.x FROM dev.er.visits hls", out)

    def test_view_named_like_a_source_table_is_refused_and_name_template_fixes_it(self):
        self.write({"ops/work_orders.yaml": "version: 1.1\nsource: hls.ops.work_orders\nmeasures: []\n",
                    "ops/other.yaml": "version: 1.1\nsource: hls.ops.tickets\njoins:\n"
                                      "  - name: w\n    source: hls.ops.work_orders\n    on: a = b\nmeasures: []\n"})
        flat = deploy_mod.parse_renames([], ["hls.*=c.s"])
        with self.assertRaisesRegex(ValueError, r"view c\.s\.work_orders has the same name as a source table"):
            deploy_mod.plan(self.dir, "c", "s", renames=flat)
        plans = deploy_mod.plan(self.dir, "c", "s", renames=flat, name="{name}_mv")
        self.assertEqual(sorted(p.name for p in plans), ["other_mv", "work_orders_mv"])
        self.assertEqual([p.name for p in deploy_mod.plan(self.dir, "c", "{domain}", name="{domain}_{name}")][:1],
                         ["ops_other"])
        with self.assertRaisesRegex(ValueError, "unknown placeholder"):
            deploy_mod.plan(self.dir, "c", "s", name="{nme}")

    # --- --verify ----------------------------------------------------------------

    VERIFIED = ("version: 1.1\nsource: hls.er.visits\ndimensions:\n  - name: month\n    expr: DATE_TRUNC('MONTH', ts)\n"
                "  - name: site\n    expr: site\nmeasures:\n  - name: visits\n    expr: COUNT(1)\n"
                "  - name: rate\n    expr: AVG(x)\n")

    def test_verify_queries_cover_totals_and_each_dimension(self):
        self.write({"er/flow.yaml": self.VERIFIED, "er/bare.yaml": "version: 1.1\nsource: hls.er.v\n"})
        plans = {p.name: p for p in deploy_mod.plan(self.dir, "c", "s")}
        q = plans["flow"].verify_queries()
        self.assertEqual([label for label, _ in q], ["(total)", "month", "site"])
        self.assertEqual(q[0][1], "SELECT MEASURE(`visits`), MEASURE(`rate`) FROM `c`.`s`.`flow`")
        self.assertEqual(q[2][1], "SELECT `site`, MEASURE(`visits`), MEASURE(`rate`) FROM `c`.`s`.`flow` "
                                  "GROUP BY ALL ORDER BY 1 LIMIT 3")
        self.assertEqual(plans["bare"].verify_queries(), [("(rows)", "SELECT 1 FROM `c`.`s`.`bare` LIMIT 3")])

    def test_verify_after_deploy_reports_totals_and_failing_dimension(self):
        self.write({"er/flow.yaml": self.VERIFIED, "er/broken.yaml": VIEW})
        fake = SimpleNamespace(statement_execution=FakeStatements({"`site`, MEASURE": ["FAILED"]}))
        code, out, err = self.run_main("--catalog", "c", "--schema", "s", "--warehouse-id", "w", "--verify", client=fake)
        self.assertEqual(code, 1)
        self.assertIn("verified ok       c.s.broken  n=42", out)
        self.assertIn("verified FAILED 1 c.s.flow  visits=42, rate=0.5", out)
        self.assertIn("error: verify c.s.flow [site]: FAILED: boom: bad column", err)
        sqls = [x for _, x in fake.statement_execution.executed]
        self.assertEqual(sum(x.startswith("CREATE") for x in sqls), 2)
        self.assertEqual(sum(x.startswith("SELECT") for x in sqls), 1 + 3)  # broken: total only; flow: total + 2 dims

    def test_verify_skips_views_that_failed_to_deploy(self):
        self.write({"a.yaml": VIEW, "b.yaml": VIEW})
        fake = SimpleNamespace(statement_execution=FakeStatements({"VIEW `m`.`s`.`a`": ["FAILED"]}))
        code, out, err = self.run_main("--catalog", "m", "--schema", "s", "--warehouse-id", "w", "--verify", client=fake)
        self.assertEqual(code, 1)
        selects = [x for _, x in fake.statement_execution.executed if x.startswith("SELECT")]
        self.assertEqual(selects, ["SELECT MEASURE(`n`) FROM `m`.`s`.`b`"])

    def test_verify_only_deploys_nothing_and_dry_run_prints_queries(self):
        self.write({"er/flow.yaml": self.VERIFIED})
        fake = SimpleNamespace(statement_execution=FakeStatements())
        code, out, _ = self.run_main("--catalog", "c", "--schema", "s", "--warehouse-id", "w", "--verify-only",
                                     "--create-schemas", client=fake)
        self.assertEqual(code, 0)
        self.assertTrue(all(x.startswith("SELECT") for _, x in fake.statement_execution.executed))
        self.assertIn("deploy: 3 verification queries passed on 1 view(s)", out)
        self.assertNotIn("deployed", out)
        code, out, _ = self.run_main("--catalog", "c", "--schema", "s", "--verify-only", "--dry-run")
        self.assertEqual(code, 0)
        self.assertNotIn("CREATE", out)
        self.assertIn("-- verify flow [month]\nSELECT `month`, MEASURE(`visits`)", out)

    def test_argument_errors(self):
        self.write({"a.yaml": VIEW})
        code, _, err = self.run_main("--catalog", "m", "--schema", "s", client=object())
        self.assertEqual(code, 2)
        self.assertIn("--warehouse-id", err)
        code, _, err = self.run_main("--catalog", "m", "--schema", "{nope}", "--dry-run")
        self.assertEqual(code, 2)
        self.assertIn("unknown placeholder", err)


if __name__ == "__main__":
    unittest.main()
