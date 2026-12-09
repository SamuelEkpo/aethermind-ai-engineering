"""Tree-sitter parsing & symbol extraction (Rev 2.0 Capability 1, T1).

Turns one source file into structured code facts — symbols
(functions, classes, methods, interfaces, type aliases) with line
spans and signatures, plus its import statements — that the
architecture graph builder (:mod:`packages.code_intelligence.architecture`)
consumes. Languages: Python, JavaScript, TypeScript/TSX (the
languages the product's planner already reasons about; grammars for
the other indexed languages are a later extension).

Discipline:

- **Fail-soft per file.** :func:`parse_source` never raises. An
  unsupported language returns ``None``; a grammar failure or a
  broken file returns facts with ``parse_status="failed"`` and no
  symbols, so the caller degrades that file to its BM25 chunks and
  ingest never breaks on one bad file.
- **Parsed content is data.** Symbols/signatures are extracted
  facts about untrusted repository content; nothing here executes,
  evaluates or follows anything in the parsed tree.
- Signatures are single-line, length-capped excerpts of the
  declaration header — evidence for humans and the planner, never
  instructions.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

_EXT_TO_LANGUAGE = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "tsx",
}

_SIGNATURE_CAP = 200


@dataclass(frozen=True)
class SymbolFact:
    name: str
    qualified_name: str
    kind: str  # function | class | method | interface | type
    signature: str | None
    start_line: int
    end_line: int
    parent_name: str | None = None


@dataclass(frozen=True)
class ImportFact:
    """One import statement, as written.

    ``module`` is the module/specifier text (``""`` for a bare
    relative ``from . import x``); ``level`` is the relative-import
    depth (0 = absolute; Python only); ``names`` are the imported
    names (empty for a plain ``import a.b``).
    """

    module: str
    names: tuple[str, ...] = ()
    level: int = 0


@dataclass(frozen=True)
class FileFacts:
    language: str
    parse_status: str  # ok | failed
    symbols: tuple[SymbolFact, ...] = ()
    imports: tuple[ImportFact, ...] = ()
    has_main_guard: bool = False
    error: str | None = field(default=None, compare=False)


def language_for_path(path: str) -> str | None:
    """The parseable language for a repo-relative path, or None."""
    if "." not in path:
        return None
    return _EXT_TO_LANGUAGE.get("." + path.rsplit(".", 1)[-1].lower())


_PARSERS: dict[str, Any] = {}


def _parser_for(language: str) -> Any | None:
    """Lazily build (and cache) the tree-sitter parser for a language.

    Returns None when the grammar package is unavailable — the caller
    treats that as a failed parse for the file, never an exception.
    """
    if language in _PARSERS:
        return _PARSERS[language]
    parser = None
    try:
        import importlib

        from tree_sitter import Language, Parser

        module_name, factory = {
            "python": ("tree_sitter_python", "language"),
            "javascript": ("tree_sitter_javascript", "language"),
            "typescript": ("tree_sitter_typescript", "language_typescript"),
            "tsx": ("tree_sitter_typescript", "language_tsx"),
        }[language]
        grammar = importlib.import_module(module_name)
        parser = Parser(Language(getattr(grammar, factory)()))
    except Exception:  # noqa: BLE001 - missing grammar must degrade, not crash
        parser = None
    _PARSERS[language] = parser
    return parser


def _text(node: Any, source: bytes) -> str:
    return source[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _signature(node: Any, source: bytes) -> str:
    """First line of a declaration, capped — a readable header."""
    text = _text(node, source)
    first = text.split("\n", 1)[0].strip()
    if first.endswith(":"):
        first = first[:-1].rstrip()
    return first[:_SIGNATURE_CAP]


def _symbol(
    node: Any,
    source: bytes,
    *,
    name: str,
    kind: str,
    scope: tuple[str, ...],
    sig_node: Any | None = None,
) -> SymbolFact:
    qualified = ".".join((*scope, name)) if scope else name
    return SymbolFact(
        name=name,
        qualified_name=qualified,
        kind=kind,
        signature=_signature(sig_node if sig_node is not None else node, source),
        start_line=node.start_point[0] + 1,
        end_line=node.end_point[0] + 1,
        parent_name=scope[-1] if scope else None,
    )


# ---------------------------------------------------------------------------
# Python
# ---------------------------------------------------------------------------


def _python_imports(node: Any, source: bytes) -> ImportFact | None:
    if node.type == "import_statement":
        modules: list[str] = []
        for child in node.children:
            if child.type == "dotted_name":
                modules.append(_text(child, source))
            elif child.type == "aliased_import":
                name_node = child.child_by_field_name("name")
                if name_node is not None:
                    modules.append(_text(name_node, source))
        # One ImportFact per imported module (``import a, b`` is two
        # dependencies); the caller gets them via _python_file's loop.
        return ImportFact(module=modules[0]) if modules else None
    if node.type == "import_from_statement":
        module_node = node.child_by_field_name("module_name")
        module = ""
        level = 0
        if module_node is not None:
            if module_node.type == "relative_import":
                text = _text(module_node, source)
                level = len(text) - len(text.lstrip("."))
                module = text[level:]
            else:
                module = _text(module_node, source)
        names: list[str] = []
        for child in node.children:
            if module_node is not None and child.id == module_node.id:
                continue
            if child.type == "dotted_name":
                names.append(_text(child, source))
            elif child.type == "aliased_import":
                name_node = child.child_by_field_name("name")
                if name_node is not None:
                    names.append(_text(name_node, source))
        return ImportFact(module=module, names=tuple(names), level=level)
    return None


def _python_multi_imports(node: Any, source: bytes) -> list[ImportFact]:
    """``import a, b.c`` yields one fact per module; from-imports one."""
    if node.type == "import_statement":
        facts: list[ImportFact] = []
        for child in node.children:
            if child.type == "dotted_name":
                facts.append(ImportFact(module=_text(child, source)))
            elif child.type == "aliased_import":
                name_node = child.child_by_field_name("name")
                if name_node is not None:
                    facts.append(ImportFact(module=_text(name_node, source)))
        return facts
    fact = _python_imports(node, source)
    return [fact] if fact is not None else []


def _python_walk(
    node: Any,
    source: bytes,
    scope: tuple[str, ...],
    symbols: list[SymbolFact],
    imports: list[ImportFact],
) -> None:
    for child in node.children:
        if child.type in ("import_statement", "import_from_statement"):
            imports.extend(_python_multi_imports(child, source))
        elif child.type == "decorated_definition":
            inner = next(
                (c for c in child.children if c.type in ("function_definition", "class_definition")),
                None,
            )
            if inner is not None:
                _python_definition(inner, child, source, scope, symbols, imports)
        elif child.type in ("function_definition", "class_definition"):
            _python_definition(child, child, source, scope, symbols, imports)


def _python_definition(
    node: Any,
    span_node: Any,
    source: bytes,
    scope: tuple[str, ...],
    symbols: list[SymbolFact],
    imports: list[ImportFact],
) -> None:
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return
    name = _text(name_node, source)
    is_class = node.type == "class_definition"
    kind = "class" if is_class else ("method" if scope and _scope_is_class(scope, symbols) else "function")
    fact = _symbol(span_node, source, name=name, kind=kind, scope=scope, sig_node=node)
    # Method-ness: a function directly inside a class body. The scope
    # alone can't tell a class scope from a function scope, so the
    # caller passes it via the body's parent type — handled by
    # _python_walk_class below; here we fix up using the parent node.
    symbols.append(fact)
    body = node.child_by_field_name("body")
    if body is not None:
        if is_class:
            _python_class_body(body, source, (*scope, name), symbols, imports)
        else:
            _python_walk(body, source, (*scope, name), symbols, imports)


def _scope_is_class(scope: tuple[str, ...], symbols: list[SymbolFact]) -> bool:
    if not scope:
        return False
    qualified = ".".join(scope)
    return any(s.qualified_name == qualified and s.kind == "class" for s in symbols)


def _python_class_body(
    body: Any,
    source: bytes,
    scope: tuple[str, ...],
    symbols: list[SymbolFact],
    imports: list[ImportFact],
) -> None:
    for child in body.children:
        target = child
        if child.type == "decorated_definition":
            target = next(
                (c for c in child.children if c.type in ("function_definition", "class_definition")),
                child,
            )
            if target is child:
                continue
            span = child
        elif child.type in ("function_definition", "class_definition"):
            span = child
        else:
            continue
        name_node = target.child_by_field_name("name")
        if name_node is None:
            continue
        name = _text(name_node, source)
        kind = "class" if target.type == "class_definition" else "method"
        symbols.append(_symbol(span, source, name=name, kind=kind, scope=scope, sig_node=target))
        inner_body = target.child_by_field_name("body")
        if inner_body is not None:
            if kind == "class":
                _python_class_body(inner_body, source, (*scope, name), symbols, imports)
            else:
                _python_walk(inner_body, source, (*scope, name), symbols, imports)


def _python_facts(root: Any, source: bytes, text: str) -> FileFacts:
    symbols: list[SymbolFact] = []
    imports: list[ImportFact] = []
    _python_walk(root, source, (), symbols, imports)
    has_main_guard = '__name__' in text and "__main__" in text
    if root.has_error and not symbols and not imports:
        # Tree-sitter is error-tolerant; a file it cannot make sense
        # of at all degrades to its BM25 chunks (the caller's path).
        return FileFacts(
            language="python", parse_status="failed", error="syntax errors", has_main_guard=has_main_guard
        )
    return FileFacts(
        language="python",
        parse_status="ok",
        symbols=tuple(symbols),
        imports=tuple(imports),
        has_main_guard=has_main_guard,
    )


# ---------------------------------------------------------------------------
# JavaScript / TypeScript
# ---------------------------------------------------------------------------


def _js_import(node: Any, source: bytes) -> ImportFact | None:
    source_node = node.child_by_field_name("source")
    if source_node is None:
        return None
    module = _text(source_node, source).strip("\"'`")
    names: list[str] = []
    for child in node.children:
        if child.type == "import_clause":
            for part in child.children:
                if part.type == "identifier":
                    names.append(_text(part, source))
                elif part.type == "named_imports":
                    for spec in part.children:
                        if spec.type == "import_specifier":
                            name_node = spec.child_by_field_name("name")
                            if name_node is not None:
                                names.append(_text(name_node, source))
                elif part.type == "namespace_import":
                    for sub in part.children:
                        if sub.type == "identifier":
                            names.append(_text(sub, source))
    return ImportFact(module=module, names=tuple(names))


def _js_walk(
    node: Any,
    source: bytes,
    scope: tuple[str, ...],
    symbols: list[SymbolFact],
    imports: list[ImportFact],
    language: str,
) -> None:
    for child in node.children:
        _js_node(child, source, scope, symbols, imports, language)


def _js_node(
    node: Any,
    source: bytes,
    scope: tuple[str, ...],
    symbols: list[SymbolFact],
    imports: list[ImportFact],
    language: str,
) -> None:
    kind_map = {
        "function_declaration": "function",
        "class_declaration": "class",
        "interface_declaration": "interface",
        "type_alias_declaration": "type",
    }
    if node.type == "import_statement":
        fact = _js_import(node, source)
        if fact is not None:
            imports.append(fact)
        return
    if node.type == "export_statement":
        decl = node.child_by_field_name("declaration")
        if decl is not None:
            _js_node(decl, source, scope, symbols, imports, language)
        return
    if node.type in kind_map:
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = _text(name_node, source)
        kind = kind_map[node.type]
        symbols.append(_symbol(node, source, name=name, kind=kind, scope=scope))
        body = node.child_by_field_name("body")
        if body is not None:
            if kind == "class":
                _js_class_body(body, source, (*scope, name), symbols, imports, language)
            else:
                _js_walk(body, source, (*scope, name), symbols, imports, language)
        return
    if node.type in ("lexical_declaration", "variable_declaration"):
        for decl in node.children:
            if decl.type != "variable_declarator":
                continue
            name_node = decl.child_by_field_name("name")
            value_node = decl.child_by_field_name("value")
            if name_node is None or value_node is None:
                continue
            if value_node.type in (
                "arrow_function",
                "function_expression",
            ) and name_node.type == "identifier":
                name = _text(name_node, source)
                symbols.append(
                    _symbol(decl, source, name=name, kind="function", scope=scope)
                )
                body = value_node.child_by_field_name("body")
                if body is not None:
                    _js_walk(body, source, (*scope, name), symbols, imports, language)
        return
    # Any other container (statement blocks at top level, etc.):
    # recurse so nested declarations are still found.
    if node.type in ("program", "statement_block"):
        _js_walk(node, source, scope, symbols, imports, language)


def _js_class_body(
    body: Any,
    source: bytes,
    scope: tuple[str, ...],
    symbols: list[SymbolFact],
    imports: list[ImportFact],
    language: str,
) -> None:
    for child in body.children:
        if child.type == "method_definition":
            name_node = child.child_by_field_name("name")
            if name_node is None:
                continue
            name = _text(name_node, source)
            symbols.append(_symbol(child, source, name=name, kind="method", scope=scope))
            inner = child.child_by_field_name("body")
            if inner is not None:
                _js_walk(inner, source, (*scope, name), symbols, imports, language)
        elif child.type in ("public_field_definition", "property_definition"):
            value_node = child.child_by_field_name("value")
            name_node = child.child_by_field_name("name")
            if (
                value_node is not None
                and name_node is not None
                and value_node.type in ("arrow_function", "function_expression")
            ):
                name = _text(name_node, source)
                symbols.append(_symbol(child, source, name=name, kind="method", scope=scope))


def _js_facts(root: Any, source: bytes, language: str) -> FileFacts:
    symbols: list[SymbolFact] = []
    imports: list[ImportFact] = []
    _js_walk(root, source, (), symbols, imports, language)
    if root.has_error and not symbols and not imports:
        return FileFacts(language=language, parse_status="failed", error="syntax errors")
    return FileFacts(
        language=language,
        parse_status="ok",
        symbols=tuple(symbols),
        imports=tuple(imports),
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def parse_source(path: str, text: str) -> FileFacts | None:
    """Parse one file's text into code facts. Never raises.

    Returns None for a language with no grammar wired in; a
    ``FileFacts`` with ``parse_status="failed"`` when parsing itself
    failed, so the caller can degrade the file to its BM25 chunks.
    """
    language = language_for_path(path)
    if language is None:
        return None
    parser = _parser_for(language)
    if parser is None:
        return FileFacts(language=language, parse_status="failed", error="grammar unavailable")
    try:
        source = text.encode("utf-8", errors="replace")
        tree = parser.parse(source)
        root = tree.root_node
        if language == "python":
            return _python_facts(root, source, text)
        return _js_facts(root, source, language)
    except Exception as exc:  # noqa: BLE001 - per-file fail-soft is the contract
        return FileFacts(language=language, parse_status="failed", error=repr(exc))


__all__ = [
    "FileFacts",
    "ImportFact",
    "SymbolFact",
    "language_for_path",
    "parse_source",
]
