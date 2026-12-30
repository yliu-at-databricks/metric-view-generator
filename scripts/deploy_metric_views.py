#!/usr/bin/env python3
"""Deploy generated metric view YAML files to a Databricks workspace.

Kept separate from ``mvgen``: mvgen only produces YAML, this script only ships it.
Each ``.yaml`` file under ``--dir`` becomes one statement run on a SQL warehouse:

    CREATE OR REPLACE VIEW `catalog`.`schema`.`name`
    WITH METRICS
    LANGUAGE YAML
    AS $$
    <file contents>
    $$

The view name is the file name without ``.yaml``, or ``--name`` (e.g. ``'{name}_mv'``).
A view named like one of the source tables it would read is refused up front. ``--schema`` (and ``--catalog``)
may use ``{domain}`` (first folder under --dir) and ``{folder}`` (the relative
folder with ``/`` replaced by ``_``), e.g. ``--schema '{domain}'``.

``--rename-catalog OLD=NEW`` (repeatable) points the views at a different catalog
than the one their specs name, e.g. ``--rename-catalog hls=dev_hls`` for a dev
workspace. It rewrites the catalog part of every ``source:`` (the view's and its
joins', nested or not, table names and SQL queries alike) in the YAML that is
sent; the generated files on disk are not changed. ``--rename-schema
OLD_CAT.OLD_SCHEMA=NEW_CAT.NEW_SCHEMA`` does the same for one schema, and
``OLD_CAT.*`` for every schema of a catalog, e.g. ``--rename-schema
'hls.*=dev.sandbox'`` to read all sources from a single schema. Each file is re-parsed after
the rewrite and must differ from the original only in those sources.

Authentication uses the Databricks SDK's default chain: ``DATABRICKS_HOST`` /
``DATABRICKS_TOKEN`` or other env vars, ``--profile`` from ~/.databrickscfg, or
OAuth (``databricks auth login``). ``--dry-run`` prints the SQL and needs neither
the SDK nor a workspace.

``--verify`` then queries each deployed view: every measure in total, then
grouped by each dimension in turn (one query per dimension, so a failure names
the dimension). ``--verify-only`` runs just those queries against existing views.

Exit codes: 0 all deployed (and verified), 1 any statement failed, 2 bad
arguments or input files.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import yaml

TERMINAL_STATES = {"SUCCEEDED", "FAILED", "CANCELED", "CLOSED"}


@dataclass
class ViewPlan:
    path: Path  # relative to the deploy directory
    catalog: str
    schema: str
    name: str
    yaml_text: str
    deployed: bool = False

    @property
    def full_name(self) -> str:
        return ".".join(quote_ident(p) for p in (self.catalog, self.schema, self.name))

    def create_sql(self) -> str:
        body = self.yaml_text if self.yaml_text.endswith("\n") else self.yaml_text + "\n"
        return (
            f"CREATE OR REPLACE VIEW {self.full_name}\n"
            "WITH METRICS\n"
            "LANGUAGE YAML\n"
            f"AS $$\n{body}$$"
        )

    def verify_queries(self) -> List[Tuple[str, str]]:
        """(label, SELECT) pairs that exercise the view: all measures in total, then by each dimension.

        One query per dimension, so a broken dimension or a measure that fails
        only when grouped is pinpointed. A view without measures is checked by
        selecting its dimensions.
        """
        measures, dims = self.measure_names(), self._names("dimensions")
        if not measures:
            cols = ", ".join(quote_ident(d) for d in dims) or "1"
            return [("(rows)", f"SELECT {cols} FROM {self.full_name} LIMIT 3")]
        mcols = ", ".join(f"MEASURE({quote_ident(m)})" for m in measures)
        queries = [("(total)", f"SELECT {mcols} FROM {self.full_name}")]
        queries += [(d, f"SELECT {quote_ident(d)}, {mcols} FROM {self.full_name} GROUP BY ALL ORDER BY 1 LIMIT 3")
                    for d in dims]
        return queries

    def measure_names(self) -> List[str]:
        return self._names("measures")

    def _names(self, section: str) -> List[str]:
        view = yaml.safe_load(self.yaml_text) or {}
        return [x["name"] for x in view.get(section) or [] if isinstance(x, dict) and "name" in x]

    def schema_sql(self) -> str:
        return f"CREATE SCHEMA IF NOT EXISTS {quote_ident(self.catalog)}.{quote_ident(self.schema)}"


def quote_ident(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def _split_name(name: str, flag: str, parts: int) -> List[str]:
    out = [x.strip().strip("`") for x in name.split(".")]
    if len(out) != parts or not all(out):
        want = "CATALOG" if parts == 1 else "CATALOG.SCHEMA"
        raise ValueError(f"{flag}: expected {want}, got {name!r}")
    return out


def parse_renames(catalog_pairs: List[str], schema_pairs: Optional[List[str]] = None) -> Dict[str, str]:
    """Build the rename table from --rename-catalog and --rename-schema values.

    Keys are lower-case ``catalog`` (catalog renames), ``catalog.schema`` or
    ``catalog.*`` (schema renames); values are the new ``catalog`` or
    ``catalog.schema``. Names are case-insensitive, as in Unity Catalog.
    """
    renames: Dict[str, str] = {}
    for flag, pairs, parts in (("--rename-catalog", catalog_pairs, 1), ("--rename-schema", schema_pairs or [], 2)):
        for pair in pairs:
            old, sep, new = pair.partition("=")
            if not sep or not old.strip() or not new.strip():
                raise ValueError(f"{flag} expects OLD=NEW, got {pair!r}")
            key = ".".join(_split_name(old, flag, parts)).lower()
            new_parts = _split_name(new, flag, parts)
            if parts == 2 and new_parts[1] == "*":
                raise ValueError(f"{flag}: the new name can't be a wildcard: {pair!r}")
            if key in renames:
                raise ValueError(f"{flag} given twice for {old.strip()!r}")
            renames[key] = ".".join(new_parts)
    return renames


_ID = r"(?:`(?:[^`]|``)+`|[A-Za-z_][A-Za-z0-9_]*)"
_QUALIFIER = re.compile(rf"(?<![\w.`])({_ID})(\s*\.\s*)({_ID})(?=\s*\.\s*{_ID})")


def _unquote(ident: str) -> str:
    return ident[1:-1].replace("``", "`") if ident.startswith("`") else ident


def _rename_in(value: str, renames: Dict[str, str], hits: set) -> str:
    """Rename the catalog (or catalog.schema) of three-part names in a table name or SQL text.

    A ``catalog.schema`` rule beats ``catalog.*``, which beats a plain catalog rule.
    """
    if not renames:
        return value

    def q(name: str, was_quoted: bool) -> str:
        return quote_ident(name) if was_quoted or not _IDENT.match(name) else name

    def sub(m: "re.Match[str]") -> str:
        cat, sep, sch = m.group(1), m.group(2), m.group(3)
        c, s_ = _unquote(cat).lower(), _unquote(sch).lower()
        for key in (f"{c}.{s_}", f"{c}.*"):
            if key in renames:
                hits.add(key)
                new_cat, new_sch = renames[key].split(".")
                return q(new_cat, cat.startswith("`")) + "." + q(new_sch, sch.startswith("`"))
        if c in renames:
            hits.add(c)
            return q(renames[c], cat.startswith("`")) + sep + sch
        return m.group(0)

    return _QUALIFIER.sub(sub, value)


def _rename_sources(data, renames: Dict[str, str], hits: set):
    """Return a copy of a parsed view with every source (view and joins) renamed."""
    if isinstance(data, list):
        return [_rename_sources(x, renames, hits) for x in data]
    if not isinstance(data, dict):
        return data
    out = {}
    for k, v in data.items():
        if k == "source" and isinstance(v, str):
            out[k] = _rename_in(v, renames, hits)
        elif k in ("joins",):
            out[k] = _rename_sources(v, renames, hits)
        else:
            out[k] = v
    return out


def _rename_value(rest: str, renames: Dict[str, str], hits: set) -> str:
    """Rename inside the YAML value after ``source:``, quoting it if it now needs backticks.

    A plain YAML scalar can't start with a backtick, so ``hls.a.b`` renamed to a
    catalog like ``qa-sandbox`` becomes ``"`qa-sandbox`.a.b"``.
    """
    m = re.match(r"(\s*)(.*?)(\s+#.*)?$", rest)
    lead, value, comment = m.group(1), m.group(2), m.group(3) or ""
    new = _rename_in(value, renames, hits)
    if new.startswith("`"):
        new = '"' + new.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return lead + new + comment


_SOURCE_LINE = re.compile(r"^(?P<indent>\s*)(?:-\s+)?source:(?P<rest>.*)$")


def rename_catalogs(text: str, renames: Dict[str, str], hits: set) -> str:
    """Rewrite the catalog of each ``source:`` in a metric view's YAML text.

    Edits only ``source:`` lines (and the lines of a ``source: |`` block), so
    comments and formatting elsewhere survive. Raises ValueError if the result
    is not exactly the original with renamed sources.
    """
    if not renames:
        return text
    lines = text.splitlines(keepends=True)
    out, block_indent = [], None
    for line in lines:
        if block_indent is not None:
            indent = len(line) - len(line.lstrip())
            if line.strip() and indent <= block_indent:
                block_indent = None  # block scalar ended
            else:
                out.append(_rename_in(line, renames, hits))
                continue
        m = _SOURCE_LINE.match(line)
        if m:
            rest = m.group("rest")
            if rest.strip()[:1] in ("|", ">"):
                block_indent = len(m.group("indent"))
            else:
                line = line[: m.start("rest")] + _rename_value(rest, renames, hits) + line[m.end("rest"):]
        out.append(line)
    new_text = "".join(out)

    expected = _rename_sources(yaml.safe_load(text), renames, set())
    try:
        actual = yaml.safe_load(new_text)
    except yaml.YAMLError as e:
        raise ValueError(f"renaming the catalog made the YAML invalid ({e}); quote the source value")
    if actual != expected:
        raise ValueError("could not rename the catalog safely (a source is written in a form "
                         "the rename doesn't handle, or a catalog name appears outside source:)")
    return new_text


def _fill(template: str, rel: Path, stem: Optional[str] = None) -> str:
    parts = rel.parent.parts
    fields = {"domain": parts[0] if parts else "", "folder": "_".join(parts)}
    if stem is not None:
        fields["name"] = stem
    try:
        return template.format(**fields)
    except (KeyError, IndexError) as e:
        raise ValueError(f"unknown placeholder {e} in {template!r}; use {', '.join('{%s}' % k for k in fields)}")


def _sources(node) -> List[str]:
    out = [node["source"]] if isinstance(node.get("source"), str) else []
    for j in node.get("joins") or []:
        if isinstance(j, dict):
            out += _sources(j)
    return out


def _norm(name: str) -> Optional[str]:
    """Normalized catalog.schema.table for a plain three-part name, else None (SQL query)."""
    parts = re.findall(rf"{_ID}", name.strip())
    if len(parts) == 3 and re.fullmatch(rf"\s*{_ID}\s*\.\s*{_ID}\s*\.\s*{_ID}\s*", name):
        return ".".join(_unquote(x).lower() for x in parts)
    return None


def plan(directory: Path, catalog: str, schema: str, only: Optional[List[Path]] = None,
         renames: Optional[Dict[str, str]] = None, name: str = "{name}") -> List[ViewPlan]:
    """Build one ViewPlan per YAML file. Raises ValueError listing every problem."""
    renames = renames or {}
    hits: set = set()
    sources_by_view: Dict[str, Path] = {}
    source_tables: Dict[str, Path] = {}
    directory = directory.resolve()
    if only:
        # Paths may be given relative to the current directory or to --dir.
        files = [(p if p.exists() or p.is_absolute() else directory / p).resolve() for p in only]
    else:
        files = sorted(directory.rglob("*.yaml"))

    plans: List[ViewPlan] = []
    errors: List[str] = []
    seen: Dict[str, Path] = {}
    for f in files:
        try:
            rel = f.relative_to(directory)
        except ValueError:
            errors.append(f"{f}: not under {directory}")
            continue
        if not f.is_file():
            errors.append(f"{rel}: file not found")
            continue
        text = f.read_text(encoding="utf-8")
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as e:
            errors.append(f"{rel}: invalid YAML: {e}")
            continue
        if not isinstance(data, dict) or "source" not in data:
            errors.append(f"{rel}: not a metric view (no 'source:' key)")
            continue
        if "$$" in text:
            errors.append(f"{rel}: contains '$$', which would end the SQL string early")
            continue
        try:
            text = rename_catalogs(text, renames, hits)
        except ValueError as e:
            errors.append(f"{rel}: {e}")
            continue
        try:
            p = ViewPlan(rel, _fill(catalog, rel), _fill(schema, rel), _fill(name, rel, f.stem), text)
        except ValueError as e:
            errors.append(str(e))
            continue
        if not p.catalog or not p.schema:
            errors.append(f"{rel}: catalog/schema resolves to an empty name")
            continue
        key = f"{p.catalog}.{p.schema}.{p.name}".lower()
        if key in seen:
            errors.append(f"{rel}: view {key} is also produced by {seen[key]}")
            continue
        seen[key] = rel
        plans.append(p)
        sources_by_view[key] = rel
        for src in _sources(yaml.safe_load(text)):
            if _norm(src):
                source_tables[_norm(src)] = rel

    for key, rel in sources_by_view.items():
        if key in source_tables:
            errors.append(f"{rel}: view {key} has the same name as a source table read by "
                          f"{source_tables[key]}; use --name (e.g. '{{name}}_mv') or another schema")
    unused = sorted(set(renames) - hits)
    if unused and not errors:
        errors.append("rename: no source uses " + ", ".join(
            f"{'schema' if '.' in k else 'catalog'} {k!r}" for k in unused))
    if errors:
        raise ValueError("\n".join(errors))
    if not plans:
        raise ValueError(f"no metric view .yaml files found under {directory}")
    return plans


class StatementError(RuntimeError):
    pass


def run_sql(client, warehouse_id: str, sql: str, timeout: float = 300.0,
            sleep: Callable[[float], None] = time.sleep) -> List[list]:
    """Run one statement on a SQL warehouse, wait until it finishes, return its rows (first chunk)."""
    resp = client.statement_execution.execute_statement(
        statement=sql, warehouse_id=warehouse_id, wait_timeout="30s"
    )
    deadline = time.monotonic() + timeout
    while _state(resp) not in TERMINAL_STATES:
        if time.monotonic() > deadline:
            try:
                client.statement_execution.cancel_execution(resp.statement_id)
            finally:
                raise StatementError(f"timed out after {timeout:.0f}s (statement {resp.statement_id})")
        sleep(2)
        resp = client.statement_execution.get_statement(resp.statement_id)
    state = _state(resp)
    if state != "SUCCEEDED":
        err = getattr(resp.status, "error", None)
        msg = getattr(err, "message", None) or "no error message"
        raise StatementError(f"{state}: {msg}")
    result = getattr(resp, "result", None)
    return list(getattr(result, "data_array", None) or [])


def _state(resp) -> str:
    state = resp.status.state if resp.status else None
    return getattr(state, "value", state) or "UNKNOWN"


def make_client(profile: Optional[str]):
    try:
        from databricks.sdk import WorkspaceClient
    except ImportError:
        raise SystemExit("deploy: install the Databricks SDK first: pip install databricks-sdk")
    return WorkspaceClient(profile=profile) if profile else WorkspaceClient()


def deploy(plans: List[ViewPlan], client, warehouse_id: str, create_schemas: bool = False,
           fail_fast: bool = False, timeout: float = 300.0, say=print, sleep=time.sleep) -> List[str]:
    """Deploy every plan; return a list of failure messages."""
    failures: List[str] = []
    if create_schemas:
        for catalog, schema in sorted({(p.catalog, p.schema) for p in plans}):
            sql = ViewPlan(Path(), catalog, schema, "", "").schema_sql()
            try:
                run_sql(client, warehouse_id, sql, timeout, sleep)
                say(f"schema   {catalog}.{schema}")
            except Exception as e:  # noqa: BLE001 - report and keep going
                failures.append(f"schema {catalog}.{schema}: {e}")
                if fail_fast:
                    return failures
    for p in plans:
        try:
            run_sql(client, warehouse_id, p.create_sql(), timeout, sleep)
            p.deployed = True
            say(f"deployed {p.catalog}.{p.schema}.{p.name}  ({p.path})")
        except Exception as e:  # noqa: BLE001
            failures.append(f"{p.path} -> {p.catalog}.{p.schema}.{p.name}: {e}")
            if fail_fast:
                break
    return failures


def verify(plans: List[ViewPlan], client, warehouse_id: str, fail_fast: bool = False,
           timeout: float = 300.0, say=print, sleep=time.sleep) -> Tuple[int, List[str]]:
    """Query each view (see ViewPlan.verify_queries). Return (queries run, failure messages)."""
    failures: List[str] = []
    total = 0
    for p in plans:
        view = f"{p.catalog}.{p.schema}.{p.name}"
        bad = 0
        sample = ""
        for label, sql in p.verify_queries():
            total += 1
            try:
                rows = run_sql(client, warehouse_id, sql, timeout, sleep)
                if label == "(total)" and rows:
                    sample = ", ".join(f"{m}={v}" for m, v in zip(p.measure_names(), rows[0]))
            except Exception as e:  # noqa: BLE001
                bad += 1
                failures.append(f"verify {view} [{label}]: {e}")
                if fail_fast:
                    return total, failures
        status = "ok      " if not bad else f"FAILED {bad}"
        line = f"verified {status} {view}"
        if sample:
            line += f"  {sample}"
        say(line if len(line) <= 200 else line[:197] + "...")
    return total, failures


def main(argv: Optional[List[str]] = None, client=None) -> int:
    ap = argparse.ArgumentParser(
        prog="deploy_metric_views",
        description="Create or replace Databricks metric views from mvgen output.",
    )
    ap.add_argument("--dir", type=Path, required=True, help="folder of generated .yaml files")
    ap.add_argument("files", nargs="*", type=Path, help="only deploy these files")
    ap.add_argument("--catalog", required=True, help="target catalog (may use {domain}/{folder})")
    ap.add_argument("--schema", required=True, help="target schema (may use {domain}/{folder})")
    ap.add_argument("--name", default="{name}",
                    help="view name template: {name} (file name), {domain}, {folder}; default {name}")
    ap.add_argument("--rename-catalog", action="append", default=[], metavar="OLD=NEW",
                    help="point sources in catalog OLD at catalog NEW (repeatable)")
    ap.add_argument("--rename-schema", action="append", default=[], metavar="OLD=NEW",
                    help="point sources in schema CAT.SCH (or every schema, CAT.*) at NEW_CAT.NEW_SCH (repeatable)")
    ap.add_argument("--warehouse-id", default=os.environ.get("DATABRICKS_WAREHOUSE_ID"),
                    help="SQL warehouse ID (default: $DATABRICKS_WAREHOUSE_ID)")
    ap.add_argument("--profile", help="profile in ~/.databrickscfg")
    ap.add_argument("--create-schemas", action="store_true",
                    help="run CREATE SCHEMA IF NOT EXISTS for each target schema first")
    ap.add_argument("--verify", action="store_true",
                    help="after deploying, query each view: all measures, then by each dimension")
    ap.add_argument("--verify-only", action="store_true",
                    help="only run the --verify queries against views that already exist; deploy nothing")
    ap.add_argument("--dry-run", action="store_true", help="print the SQL; connect to nothing")
    ap.add_argument("--fail-fast", action="store_true", help="stop at the first failure")
    ap.add_argument("--timeout", type=float, default=300.0, help="seconds per statement (default 300)")
    ap.add_argument("-q", "--quiet", action="store_true")
    args = ap.parse_args(argv)

    if not args.dir.is_dir():
        print(f"deploy: not a directory: {args.dir}", file=sys.stderr)
        return 2
    try:
        plans = plan(args.dir, args.catalog, args.schema, args.files or None,
                     parse_renames(args.rename_catalog, args.rename_schema), args.name)
    except ValueError as e:
        for line in str(e).splitlines():
            print(f"error: {line}", file=sys.stderr)
        print("deploy: nothing deployed", file=sys.stderr)
        return 2

    if args.dry_run:
        if args.create_schemas and not args.verify_only:
            for catalog, schema in sorted({(p.catalog, p.schema) for p in plans}):
                print(ViewPlan(Path(), catalog, schema, "", "").schema_sql() + ";\n")
        for p in plans:
            if not args.verify_only:
                print(f"-- {p.path}\n{p.create_sql()};\n")
            if args.verify or args.verify_only:
                for label, sql in p.verify_queries():
                    print(f"-- verify {p.name} [{label}]\n{sql};\n")
        return 0

    if not args.warehouse_id:
        print("deploy: --warehouse-id or $DATABRICKS_WAREHOUSE_ID is required", file=sys.stderr)
        return 2

    say = (lambda *a: None) if args.quiet else print
    client = client or make_client(args.profile)
    failures: List[str] = []
    if not args.verify_only:
        failures = deploy(plans, client, args.warehouse_id, args.create_schemas,
                          args.fail_fast, args.timeout, say)
    checked = 0
    if (args.verify or args.verify_only) and not (failures and args.fail_fast):
        targets = plans if args.verify_only else [p for p in plans if p.deployed]
        checked, verify_failures = verify(targets, client, args.warehouse_id, args.fail_fast, args.timeout, say)
        failures += verify_failures
    for f in failures:
        print(f"error: {f}", file=sys.stderr)
    if failures:
        print(f"deploy: {len(failures)} failure(s)", file=sys.stderr)
        return 1
    if not args.verify_only:
        say(f"deploy: {len(plans)} metric view(s) deployed")
    if args.verify or args.verify_only:
        say(f"deploy: {checked} verification queries passed on {len(plans)} view(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
