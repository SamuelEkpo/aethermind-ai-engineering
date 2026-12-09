"""Architecture Intelligence T1 — Tree-sitter parsing & symbols.

Fixtures are small, hand-checked sources: symbol names, kinds,
qualified names, line spans and import facts are asserted exactly,
for Python and for JS/TS. The fail-soft contract is asserted too:
broken files degrade, unsupported languages return None, and a
grammar failure never raises.
"""

from __future__ import annotations

from packages.code_intelligence import parsers
from packages.code_intelligence.parsers import parse_source

PY_SOURCE = '''\
import os
import pkg.sub as ps
from pkg import helper
from .sibling import thing
from ..other import x

def top(a, b):
    def inner():
        pass
    return inner

class Service:
    def run(self, job):
        return job

    @property
    def name(self):
        return "s"

if __name__ == "__main__":
    top(1, 2)
'''

TS_SOURCE = '''\
import React from "react";
import { helper, other as o } from "./util";
import * as ns from "../lib";

export interface Shape { area(): number }

export class Circle implements Shape {
  area() { return 3; }
  render = () => { return null; };
}

export function makeCircle(r: number): Circle { return new Circle(); }
const helperFn = (x: number) => x * 2;
type Alias = string | number;
'''


def test_python_symbols_exact() -> None:
    facts = parse_source("pkg/mod.py", PY_SOURCE)
    assert facts is not None
    assert facts.parse_status == "ok"
    assert facts.has_main_guard is True
    by_qualified = {s.qualified_name: s for s in facts.symbols}
    assert set(by_qualified) == {"top", "top.inner", "Service", "Service.run", "Service.name"}
    assert by_qualified["top"].kind == "function"
    assert by_qualified["top"].signature == "def top(a, b)"
    assert by_qualified["top"].start_line == 7
    assert by_qualified["Service"].kind == "class"
    assert by_qualified["Service.run"].kind == "method"
    assert by_qualified["Service.run"].parent_name == "Service"
    assert by_qualified["Service.name"].kind == "method"
    assert by_qualified["Service.name"].signature == "def name(self)"


def test_python_imports_exact() -> None:
    facts = parse_source("pkg/mod.py", PY_SOURCE)
    assert facts is not None
    got = {(i.module, i.names, i.level) for i in facts.imports}
    assert ("os", (), 0) in got
    assert ("pkg.sub", (), 0) in got
    assert ("pkg", ("helper",), 0) in got
    assert ("sibling", ("thing",), 1) in got
    assert ("other", ("x",), 2) in got


def test_typescript_symbols_and_imports() -> None:
    facts = parse_source("src/circle.ts", TS_SOURCE)
    assert facts is not None
    assert facts.parse_status == "ok"
    by_qualified = {s.qualified_name: s for s in facts.symbols}
    assert by_qualified["Shape"].kind == "interface"
    assert by_qualified["Circle"].kind == "class"
    assert by_qualified["Circle.area"].kind == "method"
    assert by_qualified["Circle.render"].kind == "method"
    assert by_qualified["makeCircle"].kind == "function"
    assert by_qualified["helperFn"].kind == "function"
    assert by_qualified["Alias"].kind == "type"
    imports = {i.module: i.names for i in facts.imports}
    assert imports["react"] == ("React",)
    assert imports["./util"] == ("helper", "other")
    assert imports["../lib"] == ("ns",)


def test_tsx_and_jsx_parse() -> None:
    facts = parse_source(
        "src/C.tsx",
        'import React from "react";\nexport const C = () => <div>hi</div>;\n',
    )
    assert facts is not None and facts.parse_status == "ok"
    assert [(s.kind, s.name) for s in facts.symbols] == [("function", "C")]
    js = parse_source(
        "src/a.jsx",
        "import x from './x';\nexport function go() { return x; }\n",
    )
    assert js is not None and js.parse_status == "ok"
    assert [s.name for s in js.symbols] == ["go"]


def test_broken_file_degrades_not_raises() -> None:
    facts = parse_source("x.py", "def broken(:\n  $$$ \x00\x01 garbage")
    assert facts is not None
    assert facts.parse_status == "failed"
    assert facts.symbols == ()


def test_unsupported_language_returns_none() -> None:
    assert parse_source("main.go", "package main") is None
    assert parse_source("README.md", "# hi") is None
    assert parsers.language_for_path("a/b.py") == "python"
    assert parsers.language_for_path("a/b.tsx") == "tsx"


def test_missing_grammar_degrades(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setitem(parsers._PARSERS, "python", None)
    facts = parse_source("a.py", "def f():\n    pass\n")
    assert facts is not None
    assert facts.parse_status == "failed"
    assert facts.error == "grammar unavailable"
