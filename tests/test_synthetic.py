"""scripts/synthetic_data.py checked against the healthcare metric views.

Builds the healthcare views with mvgen, then checks, without a workspace, that
the synthetic tables can back them: every referenced table and column exists
with a compatible type, every duration the views compute is non-negative, and
every literal the views compare against occurs in the data.
"""

import collections
import importlib.util
import re
import shutil
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

from mvgen import yamlio
from mvgen.generate import generate

from .helpers import FIXTURES

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "synthetic_data.py"
_spec = importlib.util.spec_from_file_location("synthetic_data", _SCRIPT)
syn = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = syn
_spec.loader.exec_module(syn)

# Identifiers in expressions that are SQL, not columns.
SQL_WORDS = set("""
select case when then else end and or not null is in between like as distinct true false
interval current_date current_timestamp minute hour day month year week quarter second
""".split())
NUMERIC = ("INT", "DECIMAL")


def _table(name):
    """'cat.schema.table' -> 'schema.table': the checks don't depend on the catalog."""
    return ".".join(name.replace("`", "").split(".")[-2:])


def _views(out):
    """(path, {alias: schema.table}, item names, [(context, expr)]) for each generated view."""
    for f in sorted(out.rglob("*.yaml")):
        view = yamlio.load(f.read_text(encoding="utf-8"))
        aliases = {"source": _table(view["source"])}
        exprs = [("filter", view["filter"])] if view.get("filter") else []

        def walk(joins, parent):
            for j in joins or []:
                aliases[j["name"]] = _table(j["source"])
                exprs.append(("join", str(j["on"])))
                walk(j.get("joins"), j["name"])

        walk(view.get("joins"), "source")
        names = {x["name"] for k in ("dimensions", "measures") for x in view.get(k) or []}
        for k in ("dimensions", "measures"):
            exprs += [(x["name"], str(x["expr"])) for x in view.get(k) or []]
        yield f.relative_to(out), aliases, names, exprs


def _strip_strings(expr):
    return re.sub(r"'[^']*'", "''", expr)


def _column_refs(expr, aliases, names, self_name=None):
    """Yield (table, column) for each column reference in expr."""
    for m in re.finditer(r"\b((?:[A-Za-z_]\w*\.)*)([A-Za-z_]\w*)\b(\s*\()?", _strip_strings(expr)):
        prefix, col, call = m.groups()
        if call or col.lower() in SQL_WORDS:
            continue
        alias = prefix.rstrip(".").split(".")[-1] if prefix else "source"
        if not prefix and col in names and col != self_name:
            continue  # reference to another dimension/measure of the view
        if alias in aliases:
            yield aliases[alias], col


class SyntheticDataTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="mvgen-syn-")).resolve()
        result = generate(FIXTURES, cls.tmp)
        assert not result.errors, result.errors
        cls.views = list(_views(cls.tmp))
        cls.tables = {t.name: t for t in syn.build(seed=7, scale=0.3)}
        cls.types = {name: dict(t.columns) for name, t in cls.tables.items()}

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_every_table_and_column_the_views_use_exists(self):
        used = collections.defaultdict(set)
        missing = []
        for path, aliases, names, exprs in self.views:
            for table in aliases.values():
                if table not in self.types:
                    missing.append(f"{path}: table {table}")
            for ctx, expr in exprs:
                for table, col in _column_refs(expr, aliases, names, ctx):
                    used[table].add(col)
                    if table in self.types and col not in self.types[table]:
                        missing.append(f"{path} {ctx}: {table}.{col}")
        self.assertEqual(missing, [])
        self.assertEqual(set(used) | {"ref.facilities"}, set(self.types))

    def test_column_types_fit_how_views_use_them(self):
        problems = []
        for path, aliases, names, exprs in self.views:
            for ctx, expr in exprs:
                e = _strip_strings(expr)

                def typ(ref):
                    *pre, col = ref.split(".")
                    return self.types.get(aliases.get(pre[-1] if pre else "source"), {}).get(col)

                for ref in re.findall(r"\bWHEN\s+([\w.]+)\s+THEN", e, re.I):
                    if typ(ref) not in ("BOOLEAN", None) and ref not in names:
                        problems.append(f"{path} {ctx}: {ref} used as boolean, is {typ(ref)}")
                for args in re.findall(r"TIMESTAMPDIFF\(\s*\w+\s*,([^()]*)\)|DATEDIFF\(([^()]*)\)", e, re.I):
                    for ref in ",".join(args).split(","):
                        ref = ref.strip()
                        if ref and typ(ref) not in ("TIMESTAMP", "DATE"):
                            problems.append(f"{path} {ctx}: {ref} in a date diff, is {typ(ref)}")
                for ref in re.findall(r"\b(?:SUM|AVG)\(\s*([\w.]+)\s*\)", e, re.I):
                    t = typ(ref)
                    if t is not None and not t.startswith(NUMERIC):
                        problems.append(f"{path} {ctx}: {ref} summed/averaged, is {t}")
        self.assertEqual(problems, [])

    def test_durations_the_views_compute_are_never_negative(self):
        checked, problems = 0, []
        for path, aliases, names, exprs in self.views:
            rows = self.tables[aliases["source"]].rows
            for ctx, expr in exprs:
                pairs = re.findall(r"TIMESTAMPDIFF\(\s*\w+\s*,\s*(\w+)\s*,\s*(\w+)\s*\)", expr, re.I)
                pairs += [(b, a) for a, b in re.findall(r"DATEDIFF\(\s*(\w+)\s*,\s*(\w+)\s*\)", expr, re.I)]
                for start, end in pairs:
                    if start not in rows[0] or end not in rows[0]:
                        continue  # e.g. COALESCE(...) arguments; covered by the type test
                    bad = [r for r in rows if r[start] is not None and r[end] is not None and r[end] < r[start]]
                    checked += 1
                    if bad:
                        problems.append(f"{path} {ctx}: {end} < {start} in {len(bad)} rows")
        self.assertGreater(checked, 30)
        self.assertEqual(problems, [])

    def test_literals_the_views_compare_against_occur_in_the_data(self):
        checked, problems = 0, []
        for path, aliases, names, exprs in self.views:
            for ctx, expr in exprs:
                for ref, lit in re.findall(r"([\w.]+)\s*(?:=|<>|!=)\s*'([^']*)'", expr):
                    *pre, col = ref.split(".")
                    rows = self.tables[aliases.get(pre[-1] if pre else "source")].rows
                    checked += 1
                    if not any(r[col] == lit for r in rows):
                        problems.append(f"{path} {ctx}: no row has {col} = '{lit}'")
        self.assertGreaterEqual(checked, 5)
        self.assertEqual(problems, [])

    def test_join_keys_match(self):
        t = self.tables
        units = {r["unit_id"] for r in t["ref.nursing_units"].rows}
        facilities = {r["facility_id"] for r in t["ref.facilities"].rows}
        self.assertTrue({r["unit_id"] for r in t["clinical.admissions"].rows} <= units)
        self.assertTrue({r["facility_id"] for r in t["ref.nursing_units"].rows} <= facilities)
        fin = [r["encounter_id"] for r in t["finance.encounter_financials"].rows]
        self.assertEqual(len(fin), len(set(fin)), "join target must be unique per encounter")
        self.assertEqual(set(fin), {r["encounter_id"] for r in t["enterprise.encounter_facts"].rows})

    def test_deterministic_and_scalable(self):
        a = [len(x.rows) for x in syn.build(seed=1, scale=0.1)]
        first = syn.TABLES[2].rows[:3]
        b = [len(x.rows) for x in syn.build(seed=1, scale=0.1)]
        self.assertEqual(a, b)
        self.assertEqual(first, syn.TABLES[2].rows[:3])
        self.assertLess(sum(a), sum(len(x.rows) for x in syn.build(seed=1, scale=0.3)))

    def test_sql_rendering(self):
        self.assertEqual(syn.literal("St. Brigid's \\", "STRING"), "'St. Brigid\\'s \\\\'")
        self.assertEqual(syn.literal(None, "INT"), "NULL")
        self.assertEqual(syn.literal(True, "BOOLEAN"), "true")
        self.assertEqual(syn.literal(3.5, "DECIMAL(12,2)"), "3.50")
        self.assertEqual(syn.literal(datetime(2026, 5, 1, 7, 3, 9), "TIMESTAMP"), "TIMESTAMP'2026-05-01 07:03:09'")
        self.assertEqual(syn.literal(date(2026, 5, 1), "DATE"), "DATE'2026-05-01'")
        tables = syn.build(seed=1, scale=0.05)
        ddl = syn.ddl_statements(tables, "cat")
        self.assertIn("CREATE SCHEMA IF NOT EXISTS `cat`.`clinical`", ddl)
        self.assertTrue(any(s.startswith("CREATE OR REPLACE TABLE `cat`.`clinical`.`ed_visits` (") for s in ddl))
        inserts = syn.insert_statements(tables, "cat", batch=50)
        total = sum(s.count("\n  (") for s in inserts)
        self.assertEqual(total, sum(len(x.rows) for x in tables))


if __name__ == "__main__":
    unittest.main()


class CatalogRenameEndToEndTest(unittest.TestCase):
    """Data loaded into any catalog + deploy --rename-catalog = views that find their tables."""

    def test_renamed_sources_match_the_synthetic_ddl(self):
        spec = importlib.util.spec_from_file_location(
            "deploy_metric_views", _SCRIPT.parent / "deploy_metric_views.py")
        deploy = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = deploy
        spec.loader.exec_module(deploy)

        tmp = Path(tempfile.mkdtemp(prefix="mvgen-e2e-")).resolve()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.assertFalse(generate(FIXTURES, tmp).errors)
        ddl = "\n".join(syn.ddl_statements(syn.build(seed=1, scale=0.05), "qa-sandbox"))
        created = set(re.findall(r"CREATE OR REPLACE TABLE (\S+) \(", ddl))

        plans = deploy.plan(tmp, "qa-sandbox", "{domain}", renames=deploy.parse_renames(["HLS=qa-sandbox"]))
        sources = set()

        def collect(node):
            sources.add(node["source"])
            for j in node.get("joins") or []:
                collect(j)

        for p in plans:
            collect(yamlio.load(p.yaml_text))
        self.assertEqual(len(sources), 26)
        quoted = {".".join(x if x.startswith("`") else deploy.quote_ident(x) for x in s.split("."))
                  for s in sources}
        self.assertEqual(quoted, created)

    def test_single_schema_layout_matches_rename_schema(self):
        spec = importlib.util.spec_from_file_location(
            "deploy_metric_views", _SCRIPT.parent / "deploy_metric_views.py")
        deploy = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = deploy
        spec.loader.exec_module(deploy)
        tmp = Path(tempfile.mkdtemp(prefix="mvgen-e2e-")).resolve()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.assertFalse(generate(FIXTURES, tmp).errors)

        tables = syn.build(seed=1, scale=0.05)
        ddl = syn.ddl_statements(tables, "cat", "one")
        self.assertFalse(any(s.startswith("CREATE SCHEMA") for s in ddl))
        created = set(re.findall(r"CREATE OR REPLACE TABLE (\S+) \(", "\n".join(ddl)))
        self.assertEqual(len(created), 26)
        self.assertTrue(all(syn.insert_statements(tables, "cat", single_schema="one")[0]
                            .startswith("INSERT INTO `cat`.`one`.") for _ in [0]))

        plans = deploy.plan(tmp, "cat", "one", renames=deploy.parse_renames([], ["hls.*=cat.one"]), name="{name}_mv")
        sources = set()

        def collect(node):
            sources.add(node["source"])
            for j in node.get("joins") or []:
                collect(j)

        for p in plans:
            collect(yamlio.load(p.yaml_text))
        self.assertEqual({".".join(deploy.quote_ident(x) for x in s.split(".")) for s in sources}, created)
