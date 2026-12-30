"""Render a metric view by editing the spec's own text instead of re-dumping data.

The output is the spec file as written (comments, blank lines, key order, quoting,
block scalars and any key this tool does not know about), with only these changes:

* the ``imports`` block (and the optional ``kind``/``name``/``output`` keys) is removed;
* imported dimensions and measures are inserted into ``dimensions``/``measures``,
  copied from the text of the file that defines them, including their comments,
  with placeholders replaced and any renames or metadata overrides applied;
* generator-only item keys (``params``, ``defaults``) are removed.

Every rendered item is re-parsed and compared with the expected data. If text
editing cannot reproduce it exactly (for example an item that uses a YAML alias),
that item is written from data instead, so the output is always correct.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Dict, List, Optional, Tuple

import yaml

from . import yamlio

if TYPE_CHECKING:  # pragma: no cover
    from .core import Item, MetricView, SourceFile

DEFAULT_INDENT = 2
_DROP_KEYS = ("kind", "name", "output")


# --------------------------------------------------------------------------- #
# Node positions
# --------------------------------------------------------------------------- #
def mapping_entry(node, key: str):
    """(key node, value node) for ``key`` in a mapping node, else (None, None)."""
    if isinstance(node, yaml.MappingNode):
        for k, v in node.value:
            if isinstance(k, yaml.ScalarNode) and k.value == key:
                return k, v
    return None, None


def content_end_line(node, lines: List[str]) -> int:
    """Last line (0-based) holding text that belongs to ``node``."""
    if isinstance(node, yaml.ScalarNode):
        if node.style in ("|", ">"):
            end = node.end_mark
            line = end.line if end.column > 0 else end.line - 1
            while line > node.start_mark.line and not lines[line].strip():
                line -= 1
            return line
        return node.end_mark.line
    if node.flow_style:
        return node.end_mark.line
    children = [v for _, v in node.value] if isinstance(node, yaml.MappingNode) else node.value
    if not children:
        return node.start_mark.line
    return content_end_line(children[-1], lines)


def _line_starts(lines: List[str]) -> List[int]:
    starts, pos = [], 0
    for line in lines:
        starts.append(pos)
        pos += len(line)
    return starts


def _value_end(node, lines: List[str], starts: List[int]) -> int:
    if isinstance(node, yaml.ScalarNode) and node.style not in ("|", ">"):
        return node.end_mark.index
    if not isinstance(node, yaml.ScalarNode) and node.flow_style:
        return node.end_mark.index
    line = content_end_line(node, lines)
    return starts[line] + len(lines[line].rstrip("\r\n"))


def _dash_index(text: str, node) -> Optional[int]:
    i = node.start_mark.index - 1
    while i >= 0 and text[i] in " \t\r\n":
        i -= 1
    return i if i >= 0 and text[i] == "-" else None


# --------------------------------------------------------------------------- #
# Small text helpers
# --------------------------------------------------------------------------- #
def _reindent(text: str, delta: int) -> str:
    if delta == 0:
        return text
    out = []
    for line in text.splitlines(keepends=True):
        if not line.strip():
            out.append(line)
        elif delta > 0:
            out.append(" " * delta + line)
        else:
            spaces = len(line) - len(line.lstrip(" "))
            out.append(line[min(spaces, -delta):])
    return "".join(out)


def _inline(value) -> str:
    """A value written on one line (flow style)."""
    if isinstance(value, str) and "\n" in value:
        return json.dumps(value)
    s = yaml.dump(
        value, Dumper=yamlio.Dumper, default_flow_style=True, width=10**9, allow_unicode=True
    ).strip()
    if s.endswith("\n..."):
        s = s[: -len("\n...")]
    elif s.endswith("..."):
        s = s[:-3].rstrip()
    return s


def _ensure_nl(text: str) -> str:
    return text if not text or text.endswith("\n") else text + "\n"


def data_item(fields: Dict[str, object], col: int) -> str:
    return _reindent(yamlio.dump([fields]), col)


# --------------------------------------------------------------------------- #
# Items
# --------------------------------------------------------------------------- #
def _expr_edit(sf: "SourceFile", node, mapping, starts) -> Optional[Tuple[int, int, str]]:
    from .core import substitute

    if not isinstance(node, yaml.ScalarNode):
        return None
    a, b = node.start_mark.index, _value_end(node, sf.lines, starts)
    raw = sf.text[a:b]
    if node.style in ("|", ">"):
        nl = raw.find("\n")
        if nl < 0:
            return None
        new = raw[:nl] + substitute(raw[nl:], mapping)
    elif node.style in ('"', "'"):
        new = raw[0] + substitute(raw[1:-1], mapping) + raw[-1]
    else:
        new = substitute(raw, mapping)
    return a, b, new


def _item_from_text(item: "Item", fields, mapping, col: int, keep_blank_lines: bool) -> Optional[str]:
    sf, node = item.src, item.node
    if sf is None or not isinstance(node, yaml.MappingNode) or node.flow_style:
        return None
    dash = _dash_index(sf.text, node)
    if dash is None:
        return None
    lines, starts = sf.lines, _line_starts(sf.lines)
    dash_line = sf.text.count("\n", 0, dash)
    dash_col = dash - starts[dash_line]
    end_line = content_end_line(node, lines)
    seg_start, seg_end = starts[dash_line], starts[end_line] + len(lines[end_line])

    keys = {k.value: (k, v) for k, v in node.value if isinstance(k, yaml.ScalarNode)}
    if len(keys) != len(node.value):
        return None
    edits: List[Tuple[int, int, str]] = []
    for name, (knode, vnode) in keys.items():
        if name not in fields:  # a generator-only key: drop its lines
            if knode.start_mark.line == dash_line:
                return None
            last = content_end_line(vnode, lines)
            edits.append((starts[knode.start_mark.line], starts[last] + len(lines[last]), ""))
        elif name == "expr":
            if mapping:
                edit = _expr_edit(sf, vnode, mapping, starts)
                if edit is None:
                    return None
                edits.append(edit)
        elif fields[name] != item.raw.get(name):  # renamed or overridden on import
            edits.append((vnode.start_mark.index, _value_end(vnode, lines, starts), _inline(fields[name])))

    chunk = sf.text[seg_start:seg_end]
    for a, b, new in sorted(edits, reverse=True):
        chunk = chunk[: a - seg_start] + new + chunk[b - seg_start:]
    chunk = _ensure_nl(chunk)
    key_col = node.start_mark.column
    for name in fields:
        if name not in keys:  # metadata added on import
            chunk += f"{' ' * key_col}{name}: {_inline(fields[name])}\n"

    leading: List[str] = []
    if item.leading_from >= 0:
        leading = lines[item.leading_from:dash_line]
        if not keep_blank_lines:  # only the comment lines directly above the item
            kept: List[str] = []
            for line in reversed(leading):
                if not line.lstrip().startswith("#"):
                    break
                kept.insert(0, line)
            leading = kept
    return _reindent("".join(leading) + chunk, col - dash_col)


def import_marker(item: "Item") -> str:
    """Comment that labels an imported item with where it is defined."""
    via = item.via[:-1]  # the last entry is the view itself
    note = f" (via {', '.join(reversed(via))})" if via else ""
    return f"# Imported from {item.defined_in}: {item.defined_name}{note}\n"


def render_item(item: "Item", fields, mapping, col: int, local: bool) -> str:
    """The item's own text with edits applied, or a data rendering if that fails.

    Imported items (``local`` false) start with an import marker comment.
    """
    marker = "" if local else _reindent(import_marker(item), col)
    return marker + _render_item_body(item, fields, mapping, col, local)


def _render_item_body(item: "Item", fields, mapping, col: int, local: bool) -> str:
    text = None
    try:
        text = _item_from_text(item, fields, mapping, col, keep_blank_lines=local)
        if text is not None and yamlio.load(text) != [fields]:
            text = None
    except yaml.YAMLError:
        text = None
    return text if text is not None else data_item(fields, col)


# --------------------------------------------------------------------------- #
# Whole metric view
# --------------------------------------------------------------------------- #
def render_view_text(view: "MetricView") -> Optional[str]:
    """The spec text with imports expanded, or None if the spec can't be edited as text."""
    sf = view.spec
    root = sf.node
    if not isinstance(root, yaml.MappingNode) or root.flow_style or not root.value:
        return None
    lines = sf.lines
    spec_keys = {k.value for k, _ in root.value if isinstance(k, yaml.ScalarNode)}

    def section(key: str, header: str, col: int) -> str:
        parts = [header]
        for item, mapping, fields in view.items[key]:
            parts.append(render_item(item, fields, mapping, col, local=item.src is sf))
        return "".join(parts)

    first = root.value[0][0].start_mark.line
    out = ["".join(lines[:first])]
    prev_end = first - 1
    for knode, vnode in root.value:
        if not isinstance(knode, yaml.ScalarNode) or knode.start_mark.column != 0:
            return None
        key, key_line = knode.value, knode.start_mark.line
        leading = "".join(lines[prev_end + 1:key_line])
        end = content_end_line(vnode, lines)
        body = _ensure_nl("".join(lines[key_line:end + 1]))
        prev_end = end

        if key == "imports":  # imported sections the spec has no key for go here
            for s in ("dimensions", "measures"):
                if s not in spec_keys and view.items[s]:
                    out.append(section(s, f"{s}:\n", DEFAULT_INDENT))
        elif key in _DROP_KEYS:
            continue
        elif key in ("dimensions", "measures") and view.items[key] and not all(
            item.src is sf and not mapping and fields == item.raw
            for item, mapping, fields in view.items[key]
        ):  # (a section with nothing imported and nothing to edit is copied as is)
            block = (
                isinstance(vnode, yaml.SequenceNode)
                and not vnode.flow_style
                and vnode.value
                and vnode.start_mark.line > key_line
            )
            if block:
                out.append(leading + section(key, _ensure_nl(lines[key_line]), vnode.start_mark.column))
            else:
                out.append(leading + section(key, f"{key}:\n", DEFAULT_INDENT))
        else:
            out.append(leading + body)
    out.append("".join(lines[prev_end + 1:]))
    return "".join(out)
