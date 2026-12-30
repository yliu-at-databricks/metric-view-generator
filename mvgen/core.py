"""Resolve metric view specs and their imports into concrete metric view definitions.

A spec is an ordinary Databricks metric view YAML file plus one extra key,
``imports``. Everything else in the spec (comments, synonyms, display names,
formats, joins, windows, materialization, and keys this tool has never heard of)
is carried into the output unchanged.

* A file with a ``source`` is a **metric view**. It is rendered to an output file.
* A file without a ``source`` is a **definitions library**: reusable dimensions
  and measures whose expressions use placeholders (``VAR``, ``VAR_START``, ...)
  instead of real column names. It produces no output.

Any file can import from any other, so a department library can re-export common
definitions, and a cross-domain view can import from several departments.

A ``column``/``columns`` binding written in a definitions library is only a default:
views that import it may point the item at other columns. A binding written in a
metric view is final. Unbound placeholders fall back to their defaults when the
view is built; any still unbound are an error.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

import yaml

from . import yamlio, yamltext

DEFAULT_PARAM = "VAR"
KIND_DEFINITIONS = "definitions"
KIND_METRIC_VIEW = "metric_view"
KINDS = (KIND_DEFINITIONS, KIND_METRIC_VIEW)
SECTIONS = ("dimensions", "measures")
SPEC_SUFFIXES = (".yml", ".yaml")

# Optional generator-only top-level keys. They are never written to the output.
# `imports` is the only one a spec needs; `kind` overrides the source-based
# inference, `name`/`output` choose the output file.
TOOL_KEYS = ("imports", "kind", "name", "output")
# Optional generator-only keys on a dimension or measure, never written to the output.
ITEM_TOOL_KEYS = ("params", "defaults")
IMPORT_KEYS = {"from", "dimensions", "measures", "column", "columns", "prefix"}
IMPORT_ITEM_RESERVED = {"name", "as", "column", "columns"}
IMPORT_ITEM_FORBIDDEN = {"expr", "params", "defaults"}

_IDENT = r"(?:`[^`]+`|[A-Za-z_][A-Za-z0-9_]*)"
_SIMPLE_REF = re.compile(rf"^{_IDENT}(?:\.{_IDENT})*$")
_PARAM_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# Placeholders found automatically: VAR, or VAR_ followed by a name (VAR_START, ...).
_AUTO_PARAM = re.compile(r"^VAR(?:_[A-Za-z0-9]+)*$")
# String literals and backtick identifiers are matched first so that placeholders
# inside them are never substituted.
_TOKEN = re.compile(
    r"'(?:[^'\\]|\\.)*'"
    r'|"(?:[^"\\]|\\.)*"'
    r"|`(?:[^`]|``)*`"
    r"|[A-Za-z_][A-Za-z0-9_]*"
)
_MEASURE_REF = re.compile(r"\bMEASURE\s*\(\s*`?([A-Za-z_][A-Za-z0-9_]*)`?\s*\)", re.IGNORECASE)


class MvgenError(Exception):
    """A user-facing error in a spec file."""


@dataclass
class SourceFile:
    """A loaded spec: its text, parsed data, and YAML node tree (for positions)."""

    path: Path
    text: str
    data: dict
    node: Optional[yaml.Node]

    def __post_init__(self):
        self.lines = self.text.splitlines(keepends=True)


@dataclass
class Item:
    """A dimension or measure, with any placeholders not yet bound to a column."""

    section: str
    fields: Dict[str, object]  # what will be rendered (tool keys removed)
    params: Tuple[str, ...] = ()  # unbound placeholders
    defaults: Dict[str, str] = field(default_factory=dict)
    bound: Dict[str, str] = field(default_factory=dict)  # placeholders bound so far
    origin: str = ""
    defined_in: str = ""  # file that defines the item (relative to the root)
    defined_name: str = ""  # its name there
    via: Tuple[str, ...] = ()  # files it was imported through, outermost last
    # Where the item was written, so its original text and comments can be reused.
    src: Optional[SourceFile] = None
    node: Optional[yaml.Node] = None
    raw: Dict[str, object] = field(default_factory=dict)  # entry as written
    leading_from: int = -1  # first line of the comments/blank lines above the item

    @property
    def name(self) -> str:
        return str(self.fields["name"])


@dataclass
class MetricView:
    spec: SourceFile
    output: Path  # relative to the output directory
    body: Dict[str, object]  # the generated metric view, as data
    items: Dict[str, List[Tuple[Item, Dict[str, str], dict]]]  # section -> (item, bindings, fields)

    @property
    def spec_path(self) -> Path:
        return self.spec.path


# --------------------------------------------------------------------------- #
# Placeholder substitution
# --------------------------------------------------------------------------- #
def _placeholder_tokens(expr: str) -> Iterable[re.Match]:
    """Yield identifier matches that can be placeholders (not quoted, not a function call)."""
    for m in _TOKEN.finditer(expr):
        tok = m.group(0)
        if tok[0] in "'\"`":
            continue
        if expr[m.end():].lstrip().startswith("("):
            continue
        yield m


def params_in(expr: str, candidates: Optional[Iterable[str]] = None) -> List[str]:
    """Placeholders used in ``expr``: the given candidates, or any VAR / VAR_<NAME>."""
    wanted = set(candidates) if candidates is not None else None
    found: List[str] = []
    for m in _placeholder_tokens(expr):
        tok = m.group(0)
        ok = tok in wanted if wanted is not None else bool(_AUTO_PARAM.match(tok))
        if ok and tok not in found:
            found.append(tok)
    return found


def format_column(value: str) -> str:
    """Return a column reference as is. Wrap any other SQL expression in parentheses."""
    value = value.strip()
    if _SIMPLE_REF.match(value) or (value.startswith("(") and value.endswith(")")):
        return value
    return f"({value})"


def substitute(expr: str, mapping: Dict[str, str]) -> str:
    """Replace whole-word placeholders in ``expr`` with column references from ``mapping``.

    Placeholders inside string literals, inside backtick identifiers, and used as
    function names (``VAR(``) are left untouched. Matching is case-sensitive.
    """
    if not mapping:
        return expr
    out: List[str] = []
    last = 0
    for m in _placeholder_tokens(expr):
        tok = m.group(0)
        if tok in mapping:
            before = expr[:m.start()].rstrip()[-1:]
            after = expr[m.end():].lstrip()[:1]
            # A whole function argument such as SUM(VAR) or f(a, VAR) needs no parentheses.
            whole_arg = before in ("(", ",") and after in (")", ",")
            value = mapping[tok].strip() if whole_arg else format_column(mapping[tok])
            out.append(expr[last:m.start()])
            out.append(value)
            last = m.end()
    out.append(expr[last:])
    return "".join(out)


# --------------------------------------------------------------------------- #
# Project: loading and resolution
# --------------------------------------------------------------------------- #
class Project:
    """All spec files under ``root``. Import paths are resolved relative to it."""

    def __init__(self, root: Path, exclude: Iterable[Path] = ()):
        self.root = Path(root).resolve()
        self.exclude = [Path(p).resolve() for p in exclude]
        self._files: Dict[Path, SourceFile] = {}
        self._exports: Dict[Path, Dict[Tuple[str, str], Item]] = {}
        self._stack: List[Path] = []

    # -- discovery --------------------------------------------------------- #
    def spec_files(self) -> List[Path]:
        files = []
        for p in sorted(self.root.rglob("*")):
            if p.suffix not in SPEC_SUFFIXES or not p.is_file():
                continue
            rp = p.resolve()
            if any(rp == ex or ex in rp.parents for ex in self.exclude):
                continue
            if any(part.startswith(".") for part in rp.relative_to(self.root).parts):
                continue
            files.append(rp)
        return files

    def rel(self, path: Path) -> str:
        try:
            return Path(path).resolve().relative_to(self.root).as_posix()
        except ValueError:
            return str(path)

    # -- loading ----------------------------------------------------------- #
    def source(self, path: Path) -> SourceFile:
        path = Path(path).resolve()
        if path in self._files:
            return self._files[path]
        if not path.is_file():
            raise MvgenError(f"file not found: {self.rel(path)}")
        text = path.read_text()
        loader = yamlio.Loader(text)
        try:
            node = loader.get_single_node()
            data = loader.construct_document(node) if node is not None else {}
        except yaml.YAMLError as e:
            raise MvgenError(f"{self.rel(path)}: invalid YAML: {e}") from None
        finally:
            loader.dispose()
        data = data or {}
        if not isinstance(data, dict):
            raise MvgenError(f"{self.rel(path)}: top level must be a mapping")
        kind = data.get("kind")
        if kind is not None and kind not in KINDS:
            raise MvgenError(
                f"{self.rel(path)}: 'kind' must be one of {', '.join(KINDS)} (got {kind!r})"
            )
        sf = SourceFile(path=path, text=text, data=data, node=node)
        self._files[path] = sf
        return sf

    def load(self, path: Path) -> dict:
        return self.source(path).data

    def kind(self, path: Path) -> str:
        data = self.load(path)
        if data.get("kind"):
            return data["kind"]
        return KIND_METRIC_VIEW if "source" in data else KIND_DEFINITIONS

    def resolve_from(self, ref: str, importer: Path) -> Path:
        if not isinstance(ref, str) or not ref.strip():
            raise MvgenError(f"{self.rel(importer)}: import 'from' must be a non-empty path")
        base = importer.parent if ref.startswith(("./", "../")) else self.root
        target = (base / ref).resolve()
        if target.suffix not in SPEC_SUFFIXES:
            for suffix in SPEC_SUFFIXES:
                if target.with_name(target.name + suffix).is_file():
                    target = target.with_name(target.name + suffix)
                    break
        if not target.is_file():
            raise MvgenError(f"{self.rel(importer)}: imported file not found: {ref}")
        return target

    # -- definition items -------------------------------------------------- #
    def _local_items(self, sf: SourceFile) -> List[Item]:
        items: List[Item] = []
        where = self.rel(sf.path)
        raw = sf.data
        for section in SECTIONS:
            entries = raw.get(section) or []
            if not isinstance(entries, list):
                raise MvgenError(f"{where}: '{section}' must be a list")
            key_node, seq_node = yamltext.mapping_entry(sf.node, section)
            nodes: List[Optional[yaml.Node]] = [None] * len(entries)
            if isinstance(seq_node, yaml.SequenceNode) and len(seq_node.value) == len(entries):
                nodes = list(seq_node.value)
            for i, entry in enumerate(entries):
                ctx = f"{where}: {section}[{i}]"
                if not isinstance(entry, dict):
                    raise MvgenError(f"{ctx}: each entry must be a mapping")
                name, expr = entry.get("name"), entry.get("expr")
                if not isinstance(name, str) or not name:
                    raise MvgenError(f"{ctx}: 'name' is required")
                if not isinstance(expr, str) or not expr.strip():
                    raise MvgenError(f"{ctx} ({name}): 'expr' is required")
                ctx = f"{where}: {section}.{name}"

                declared = entry.get("params")
                if declared is None:
                    params = params_in(expr)
                else:
                    if isinstance(declared, str):
                        declared = [declared]
                    if not isinstance(declared, list) or not all(
                        isinstance(p, str) and _PARAM_NAME.match(p) for p in declared
                    ):
                        raise MvgenError(f"{ctx}: 'params' must be a list of identifiers")
                    present = params_in(expr, declared)
                    unused = [p for p in declared if p not in present]
                    if unused:
                        raise MvgenError(
                            f"{ctx}: params declared but not used in expr: {', '.join(unused)}"
                        )
                    params = list(declared)

                defaults = entry.get("defaults") or {}
                if not isinstance(defaults, dict):
                    raise MvgenError(f"{ctx}: 'defaults' must be a mapping")
                bad = [k for k in defaults if k not in params]
                if bad:
                    raise MvgenError(f"{ctx}: defaults for unknown params: {', '.join(map(str, bad))}")

                if i == 0:
                    leading_from = key_node.start_mark.line + 1 if key_node is not None else -1
                elif nodes[i - 1] is not None:
                    leading_from = yamltext.content_end_line(nodes[i - 1], sf.lines) + 1
                else:
                    leading_from = -1
                items.append(
                    Item(
                        section=section,
                        fields={k: v for k, v in entry.items() if k not in ITEM_TOOL_KEYS},
                        params=tuple(params),
                        defaults={k: str(v) for k, v in defaults.items()},
                        origin=f"{where}#{section}.{name}",
                        defined_in=where,
                        defined_name=name,
                        src=sf,
                        node=nodes[i],
                        raw=dict(entry),
                        leading_from=leading_from,
                    )
                )
        return items

    # -- imports ----------------------------------------------------------- #
    @staticmethod
    def _mapping(ctx: str, column, columns) -> Dict[str, str]:
        mapping: Dict[str, str] = {}
        if columns is not None:
            if not isinstance(columns, dict):
                raise MvgenError(f"{ctx}: 'columns' must be a mapping of PARAM: column")
            for k, v in columns.items():
                if not isinstance(v, (str, int)) or str(v).strip() == "":
                    raise MvgenError(f"{ctx}: column for {k} must be a non-empty string")
                mapping[str(k)] = str(v)
        if column is not None:
            if not isinstance(column, str) or not column.strip():
                raise MvgenError(f"{ctx}: 'column' must be a non-empty string")
            mapping[DEFAULT_PARAM] = column
        return mapping

    def _apply_import(self, imp, importer: Path) -> List[Item]:
        where = self.rel(importer)
        if not isinstance(imp, dict) or "from" not in imp:
            raise MvgenError(f"{where}: each import needs a 'from' path")
        unknown = set(imp) - IMPORT_KEYS
        if unknown:
            raise MvgenError(f"{where}: unknown import keys: {', '.join(sorted(unknown))}")
        target = self.resolve_from(imp["from"], importer)
        ctx = f"{where}: import from {imp['from']}"
        exported = self.exports(target)
        binds = self.kind(importer) == KIND_METRIC_VIEW
        import_map = self._mapping(ctx, imp.get("column"), imp.get("columns"))
        prefix = imp.get("prefix") or ""
        if not any(imp.get(s) is not None for s in SECTIONS):
            raise MvgenError(f"{ctx}: list the 'dimensions' and/or 'measures' to import")

        result: List[Item] = []
        used_import_keys: set = set()
        for section in SECTIONS:
            spec = imp.get(section)
            if spec is None:
                continue
            available = [it for (sec, _), it in exported.items() if sec == section]
            if spec == "*":
                entries = [it.name for it in available]
            elif isinstance(spec, list):
                entries = spec
            else:
                raise MvgenError(f"{ctx}: '{section}' must be a list or '*'")
            by_name = {it.name: it for it in available}
            for entry in entries:
                if isinstance(entry, str):
                    entry = {"name": entry}
                if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
                    raise MvgenError(f"{ctx}: each {section} entry needs a 'name'")
                name = entry["name"]
                if name not in by_name:
                    choices = ", ".join(sorted(by_name)) or "(none)"
                    raise MvgenError(
                        f"{ctx}: {section[:-1]} '{name}' not found in "
                        f"{self.rel(target)}. Available: {choices}"
                    )
                forbidden = IMPORT_ITEM_FORBIDDEN & set(entry)
                if forbidden:
                    raise MvgenError(
                        f"{ctx}: {name}: cannot override {', '.join(sorted(forbidden))} on import"
                    )
                item = by_name[name]
                item_ctx = f"{ctx}: {section}.{name}"
                item_map = self._mapping(item_ctx, entry.get("column"), entry.get("columns"))
                bad = [k for k in item_map if k not in item.params]
                if bad:
                    raise MvgenError(
                        f"{item_ctx}: no such placeholder {', '.join(bad)}; "
                        f"unbound placeholders are: {', '.join(item.params) or '(none)'} "
                        "(placeholders bound by an imported metric view cannot be rebound)"
                    )
                mapping = {k: v for k, v in import_map.items() if k in item.params}
                used_import_keys.update(mapping)
                mapping.update(item_map)

                overrides = {k: v for k, v in entry.items() if k not in IMPORT_ITEM_RESERVED}
                new_name = entry.get("as") or f"{prefix}{name}"
                fields = {k: v for k, v in item.fields.items() if k != "name"}
                fields.update(overrides)
                if binds:
                    # A metric view binds placeholders to its own columns for good.
                    fields["expr"] = substitute(str(item.fields["expr"]), mapping)
                    params = tuple(p for p in item.params if p not in mapping)
                    defaults = {k: v for k, v in item.defaults.items() if k not in mapping}
                    bound = {**item.bound, **mapping}
                else:
                    # A definitions library only sets defaults, so any view importing
                    # it can still point the item at different columns.
                    params, defaults, bound = item.params, {**item.defaults, **mapping}, item.bound
                result.append(
                    replace(
                        item,
                        fields={"name": new_name, **fields},
                        params=params,
                        defaults=defaults,
                        bound=bound,
                        origin=f"{item.origin} <- {where}",
                        via=item.via + (where,),
                    )
                )
        unused = set(import_map) - used_import_keys
        if unused:
            raise MvgenError(
                f"{ctx}: import-level placeholder(s) {', '.join(sorted(unused))} "
                "match no imported item"
            )
        return result

    def exports(self, path: Path) -> Dict[Tuple[str, str], Item]:
        """All dimensions and measures a file provides (its imports plus its own)."""
        path = Path(path).resolve()
        if path in self._exports:
            return self._exports[path]
        if path in self._stack:
            chain = " -> ".join(self.rel(p) for p in self._stack[self._stack.index(path):] + [path])
            raise MvgenError(f"import cycle: {chain}")
        self._stack.append(path)
        try:
            sf = self.source(path)
            imports = sf.data.get("imports") or []
            if not isinstance(imports, list):
                raise MvgenError(f"{self.rel(path)}: 'imports' must be a list")
            all_items: List[Item] = []
            for imp in imports:
                all_items.extend(self._apply_import(imp, path))
            all_items.extend(self._local_items(sf))
            items: Dict[Tuple[str, str], Item] = {}
            names: Dict[str, Item] = {}
            for it in all_items:
                if it.name in names:
                    raise MvgenError(
                        f"{self.rel(path)}: duplicate name '{it.name}' "
                        f"(from {names[it.name].origin} and {it.origin})"
                    )
                names[it.name] = it
                items[(it.section, it.name)] = it
            self._exports[path] = items
            return items
        finally:
            self._stack.pop()

    # -- metric views ------------------------------------------------------ #
    def build_view(self, path: Path) -> MetricView:
        path = Path(path).resolve()
        sf = self.source(path)
        raw = sf.data
        where = self.rel(path)
        if self.kind(path) != KIND_METRIC_VIEW:
            raise MvgenError(f"{where}: not a metric view (it has no 'source')")
        if not raw.get("source"):
            raise MvgenError(f"{where}: 'source' is required")

        sections: Dict[str, List[dict]] = {s: [] for s in SECTIONS}
        resolved: Dict[str, List[Tuple[Item, Dict[str, str], dict]]] = {s: [] for s in SECTIONS}
        for item in self.exports(path).values():
            applied = {p: item.defaults[p] for p in item.params if p in item.defaults}
            unbound = [p for p in item.params if p not in applied]
            if unbound:
                raise MvgenError(
                    f"{where}: {item.section}.{item.name}: placeholder(s) "
                    f"{', '.join(unbound)} not bound to a column. Add 'column:' or "
                    f"'columns:' to the import (defined at {item.origin.split(' <- ')[0]})"
                )
            fields = dict(item.fields)
            fields["expr"] = substitute(str(fields["expr"]), applied)
            sections[item.section].append(fields)
            resolved[item.section].append((item, {**item.bound, **applied}, fields))

        measure_names = {m["name"] for m in sections["measures"]}
        for m in sections["measures"]:
            for ref in _MEASURE_REF.findall(str(m["expr"])):
                if ref not in measure_names:
                    raise MvgenError(
                        f"{where}: measures.{m['name']} references MEASURE({ref}), "
                        "which is not in this metric view. Import it too."
                    )

        # Same keys, same order as the spec. The imported sections take the place of
        # `imports` when the spec has no dimensions/measures key of its own.
        body: Dict[str, object] = {}
        for key, value in raw.items():
            if key == "imports":
                for s in SECTIONS:
                    if s not in raw and sections[s]:
                        body[s] = sections[s]
            elif key in SECTIONS:
                body[key] = sections[key] if sections[key] else value
            elif key not in TOOL_KEYS:
                body[key] = value
        for s in SECTIONS:
            if s not in body and sections[s]:
                body[s] = sections[s]

        name = raw.get("name") or path.stem
        output = raw.get("output")
        if output:
            out = Path(output)
            if out.is_absolute() or ".." in out.parts:
                raise MvgenError(f"{where}: 'output' must be a relative path inside the output dir")
        else:
            out = Path(where).parent / f"{name}.yaml"
        return MetricView(spec=sf, output=out, body=body, items=resolved)
