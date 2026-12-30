"""YAML loading and dumping with YAML 1.2 booleans.

PyYAML follows YAML 1.1, where ``on``, ``off``, ``yes`` and ``no`` are booleans. A
metric view join's ``on:`` key would then load as ``True`` and be written back as
``true:``. Only ``true`` and ``false`` are treated as booleans here.
"""

from __future__ import annotations

import re

import yaml

_BOOL = re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$")
_BOOL_TAG = "tag:yaml.org,2002:bool"


def _strip_bool(cls) -> None:
    cls.yaml_implicit_resolvers = {
        ch: [(tag, rx) for tag, rx in resolvers if tag != _BOOL_TAG]
        for ch, resolvers in cls.yaml_implicit_resolvers.items()
    }
    cls.add_implicit_resolver(_BOOL_TAG, _BOOL, list("tTfF"))


class Loader(yaml.SafeLoader):
    pass


class Dumper(yaml.SafeDumper):
    pass


_strip_bool(Loader)
_strip_bool(Dumper)


def _str_repr(dumper: yaml.SafeDumper, data: str):
    if "\n" in data:
        lines = [line.rstrip() for line in data.splitlines()]
        data = "\n".join(lines) + ("\n" if data.endswith("\n") else "")
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")
    return dumper.represent_scalar("tag:yaml.org,2002:str", data)


Dumper.add_representer(str, _str_repr)


def load(text: str):
    return yaml.load(text, Loader=Loader)


def dump(data) -> str:
    return yaml.dump(data, Dumper=Dumper, sort_keys=False, allow_unicode=True, width=10_000, indent=2)
