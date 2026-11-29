"""Symbol slicing for the C2 context strategy.

C1 shows whole neighbouring files. C2 shows only what the file being migrated
actually touches across file boundaries:

  1. the declarations of symbols it imports from local modules, with function
     bodies elided (signatures, JSDoc and types are what matter for typing);
  2. type declarations those signatures refer to, from the same module;
  3. the lines where other local modules use this file's exports.

Everything is parsed with tree-sitter's TypeScript grammar, which also accepts
the CommonJS JavaScript this pipeline migrates. All matching is syntactic and
best-effort: when a usage cannot be resolved to specific symbols, the module's
whole export surface (bodies elided) is used instead, so C2 never silently
shows less than the file needs to see.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from tree_sitter import Language, Node, Parser
import tree_sitter_typescript

from .analyzer import _resolve

_PARSER = Parser(Language(tree_sitter_typescript.language_typescript()))

DEFAULT = "<default>"          # the value assigned to module.exports / export =
ELIDED = "{ … }"
_FUNCTION_LIKE = {"function_declaration", "function_expression", "arrow_function",
                  "method_definition", "generator_function_declaration",
                  "generator_function"}
_TYPE_DECLS = {"interface_declaration", "type_alias_declaration",
               "enum_declaration", "class_declaration", "abstract_class_declaration"}
_MAX_CALL_SITES = 8            # per importer
_MAX_CALL_SITE_CHARS = 160     # per line
_MAX_CALL_SITE_LINES = 10      # per call site: the enclosing statement, capped
# `import("./x").Name` in TS type positions and in JSDoc (`@typedef {import(...)...}`)
_IMPORT_TYPE = re.compile(r"""import\(\s*['"](\.[^'"]+)['"]\s*\)\.([A-Za-z_$][\w$]*)""")


# --------------------------------------------------------------------------
# parsing helpers
# --------------------------------------------------------------------------

def parse(text: str) -> tuple[Node, bytes]:
    data = text.encode("utf-8")
    return _PARSER.parse(data).root_node, data


def _walk(node: Node):
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        stack.extend(reversed(n.children))


def _txt(node: Node | None) -> str:
    return node.text.decode("utf-8", errors="replace") if node is not None else ""


def _string_value(node: Node | None) -> str | None:
    if node is None or node.type != "string":
        return None
    return _txt(node)[1:-1]


def _require_spec(node: Node | None) -> str | None:
    """`require('./x')` or `require('./x').prop` -> './x'."""
    while node is not None and node.type == "member_expression":
        node = node.child_by_field_name("object")
    if node is None or node.type != "call_expression":
        return None
    fn = node.child_by_field_name("function")
    args = node.child_by_field_name("arguments")
    if _txt(fn) != "require" or args is None or not args.named_children:
        return None
    return _string_value(args.named_children[0])


def elide(node: Node, data: bytes) -> str:
    """Source of `node` with every outermost function body replaced by `{ … }`.

    Short expression-bodied arrows are kept: `x => x.type === 'open'` is
    cheaper to show than to describe.
    """
    spans: list[tuple[int, int]] = []
    for n in _walk(node):
        if n.type not in _FUNCTION_LIKE:
            continue
        body = n.child_by_field_name("body")
        if body is None:
            continue
        if body.type != "statement_block" and body.end_byte - body.start_byte <= 80:
            continue
        if any(s <= body.start_byte and body.end_byte <= e for s, e in spans):
            continue
        spans.append((body.start_byte, body.end_byte))
    out = data[node.start_byte:node.end_byte]
    base = node.start_byte
    for s, e in sorted(spans, reverse=True):
        out = out[:s - base] + ELIDED.encode() + out[e - base:]
    return out.decode("utf-8", errors="replace")


def _leading_doc(node: Node, data: bytes) -> str:
    """The `/** ... */` comment directly above a top-level statement, if any."""
    prev = node.prev_sibling
    if prev is not None and prev.type == "comment" and _txt(prev).startswith("/**"):
        return _txt(prev) + "\n"
    return ""


# --------------------------------------------------------------------------
# what a module exports
# --------------------------------------------------------------------------

@dataclass
class Surface:
    """A module's exports and top-level declarations, keyed by name."""
    exports: dict[str, str] = field(default_factory=dict)       # symbol -> snippet
    declarations: dict[str, str] = field(default_factory=dict)  # name -> snippet
    types: dict[str, str] = field(default_factory=dict)         # type name -> snippet
    default_name: str | None = None   # `module.exports = foo` -> "foo"
    form: str = ""                    # how the module exports: "export =", "module.exports", ...
    object_keys: list[str] = field(default_factory=list)  # `module.exports = { a, b }` keys


def _decl_name(node: Node) -> list[str]:
    if node.type in ("lexical_declaration", "variable_declaration"):
        return [_txt(d.child_by_field_name("name")) for d in node.named_children
                if d.type == "variable_declarator"
                and d.child_by_field_name("name") is not None
                and d.child_by_field_name("name").type == "identifier"]
    name = node.child_by_field_name("name")
    return [_txt(name)] if name is not None else []


def _export_target(left: Node) -> str | None:
    """`exports.foo` / `module.exports.foo` -> 'foo'; `module.exports` -> DEFAULT."""
    if left.type != "member_expression":
        return None
    obj, prop = left.child_by_field_name("object"), left.child_by_field_name("property")
    if _txt(left) == "module.exports":
        return DEFAULT
    if _txt(obj) in ("exports", "module.exports") and prop is not None:
        return _txt(prop)
    return None


def _is_exports_object(node: Node | None) -> bool:
    """`exports`, `module.exports` or `module["exports"]`."""
    if node is None:
        return False
    if node.type == "identifier":
        return _txt(node) == "exports"
    if node.type == "member_expression":
        return (_txt(node.child_by_field_name("object")) == "module"
                and _txt(node.child_by_field_name("property")) == "exports")
    if node.type == "subscript_expression":
        return (_txt(node.child_by_field_name("object")) == "module"
                and _string_value(node.child_by_field_name("index")) == "exports")
    if node.type == "parenthesized_expression" and node.named_children:
        return _is_exports_object(node.named_children[0])
    return False


def _writes_exports(left: Node | None) -> bool:
    """Assigning to `module.exports` itself, or to a key of an exports object."""
    if left is None:
        return False
    if left.type != "identifier" and _is_exports_object(left):
        return True
    return (left.type in ("member_expression", "subscript_expression")
            and _is_exports_object(left.child_by_field_name("object")))


def runtime_exports(text: str) -> list[tuple[int, str]]:
    """Runtime CommonJS export writes anywhere in the file, as (line, snippet).

    `module.exports = …`, `module["exports"] = …`, `exports.x = …`,
    `exports["x"] = …`, and `Object.defineProperty/assign(exports, …)`.
    TypeScript derives no typed exports from these, so a `.ts` importer of the
    file sees nothing. (Kept separate from `_export_target`, which C2 uses.)
    """
    root, _ = parse(text)
    found = []
    for n in _walk(root):
        if n.type in ("assignment_expression", "augmented_assignment_expression"):
            left = n.child_by_field_name("left")
            if _writes_exports(left):
                found.append((n.start_point[0] + 1, _txt(left)))
        elif n.type == "call_expression":
            fn, args = n.child_by_field_name("function"), n.child_by_field_name("arguments")
            if (_txt(fn) in ("Object.defineProperty", "Object.defineProperties", "Object.assign")
                    and args is not None and args.named_children
                    and _is_exports_object(args.named_children[0])):
                found.append((n.start_point[0] + 1, f"{_txt(fn)}({_txt(args.named_children[0])}, …)"))
    return found


def es_exports(text: str) -> list[tuple[int, str]]:
    """Top-level ES/TS export statements other than `export = …`, as (line, snippet).

    `export default`, `export const/function/class`, `export { … }`,
    `export * from`, top-level `export type/interface` and `export import`.
    Exports inside a `namespace` are nested, so they are not reported.
    """
    root, _ = parse(text)
    found = []
    for stmt in root.named_children:
        if stmt.type != "export_statement":
            continue
        tokens = [c.type for c in stmt.children]
        if tokens[:2] == ["export", "="]:
            continue
        found.append((stmt.start_point[0] + 1, " ".join(_txt(stmt).split())[:60]))
    return found


def surface(text: str) -> Surface:
    root, data = parse(text)
    s = Surface()
    for stmt in root.named_children:
        doc = _leading_doc(stmt, data)
        decl = stmt
        if stmt.type == "export_statement":
            inner = stmt.child_by_field_name("declaration")
            if inner is not None:                      # export function/const/...
                s.form = s.form or "ES named exports"
                for name in _decl_name(inner):
                    s.exports[name] = doc + elide(stmt, data)
                decl = inner
            elif any(c.type == "=" for c in stmt.children):   # export = X
                value = stmt.named_children[-1] if stmt.named_children else None
                s.exports[DEFAULT] = doc + elide(stmt, data)
                s.form = "export ="
                if value is not None and value.type == "identifier":
                    s.default_name = _txt(value)
                elif value is not None and value.type == "object":
                    s.object_keys = _object_keys(value)
                continue
            elif any(c.type == "default" for c in stmt.children):
                s.exports[DEFAULT] = doc + elide(stmt, data)
                s.form = s.form or "ES exports"
                continue
        if decl.type in _TYPE_DECLS:
            for name in _decl_name(decl):
                s.types[name] = doc + elide(stmt, data)
        if decl.type in _TYPE_DECLS | {"function_declaration", "lexical_declaration",
                                       "variable_declaration",
                                       "generator_function_declaration"}:
            for name in _decl_name(decl):
                s.declarations[name] = doc + elide(stmt, data)
            continue
        if stmt.type != "expression_statement" or not stmt.named_children:
            continue
        expr = stmt.named_children[0]
        if expr.type != "assignment_expression":
            continue
        target = _export_target(expr.child_by_field_name("left"))
        if target is None:
            continue
        value = expr.child_by_field_name("right")
        s.exports[target] = doc + elide(stmt, data)
        if target == DEFAULT:
            s.form = "module.exports ="
        elif not s.form:
            s.form = "exports.<name> ="
        if target == DEFAULT and value is not None:
            if value.type == "identifier":
                s.default_name = _txt(value)
            elif value.type == "object":
                # module.exports = { a, b: ..., c() {} } -> each key is a symbol
                s.object_keys = _object_keys(value)
                for prop in value.named_children:
                    key = prop.child_by_field_name("key") or prop.child_by_field_name("name")
                    if prop.type == "shorthand_property_identifier":
                        s.exports.setdefault(_txt(prop), _txt(prop))
                    elif key is not None:
                        s.exports.setdefault(_txt(key), elide(prop, data))
    return s


def _object_keys(obj: Node) -> list[str]:
    keys = []
    for prop in obj.named_children:
        if prop.type == "shorthand_property_identifier":
            keys.append(_txt(prop))
        else:
            key = prop.child_by_field_name("key") or prop.child_by_field_name("name")
            if key is not None:
                keys.append(_txt(key))
    return keys


def shape_line(s: Surface, is_ts: bool) -> str:
    """One comment line saying how a module exports, so a slice of single
    members doesn't hide the container (e.g. `module.exports = { a, b }`)."""
    ts_cjs = is_ts and s.form.startswith(("module.exports", "exports."))
    if not s.object_keys and not ts_cjs:
        return ""            # the snippets themselves already show the form
    line = (f"// exports: {s.form} {{ {', '.join(s.object_keys)} }}" if s.object_keys
            else f"// exports: {s.form} …")
    if ts_cjs:
        line += ("\n// note: this .ts file assigns module.exports/exports, so TypeScript "
                 "sees no typed exports when it is imported (`import`/`typeof import`).")
    return line


def snippet_for(s: Surface, symbol: str) -> str | None:
    """Best snippet for a symbol imported from a module with surface `s`."""
    if symbol == DEFAULT:
        parts = []
        if s.default_name and s.default_name in s.declarations:
            parts.append(s.declarations[s.default_name])
        if DEFAULT in s.exports:
            parts.append(s.exports[DEFAULT])
        return "\n".join(parts) or None
    snip = s.exports.get(symbol)
    if snip is not None and snip.strip() == symbol and symbol in s.declarations:
        return s.declarations[symbol]       # shorthand `{ foo }` -> foo's declaration
    return snip or s.declarations.get(symbol) or s.types.get(symbol)


def whole_surface(s: Surface) -> str:
    """Every export, bodies elided: the fallback when usage can't be narrowed."""
    seen, parts = set(), []
    for sym in ([DEFAULT] if DEFAULT in s.exports else []) + \
               sorted(k for k in s.exports if k != DEFAULT):
        snip = snippet_for(s, sym)
        if snip and snip not in seen:
            seen.add(snip)
            parts.append(snip)
    return "\n".join(parts)


def referenced_types(snippets: list[str], s: Surface, depth: int = 2) -> list[str]:
    """Names of type declarations in `s` that the snippets mention, transitively."""
    found: list[str] = []
    frontier = list(snippets)
    for _ in range(depth):
        nxt = []
        for snip in frontier:
            root, _ = parse(snip)
            for n in _walk(root):
                if n.type == "type_identifier" and _txt(n) in s.types and _txt(n) not in found:
                    found.append(_txt(n))
                    nxt.append(s.types[_txt(n)])
        frontier = nxt
    return found


# --------------------------------------------------------------------------
# what a file imports, and how it uses it
# --------------------------------------------------------------------------

@dataclass
class Binding:
    """How one file refers to one local module."""
    dep: str                                    # index rel_path of the module
    names: set[str] = field(default_factory=set)   # symbols imported by name
    local_names: set[str] = field(default_factory=set)  # identifiers bound locally
    whole: list[str] = field(default_factory=list)      # module-object bindings


def _resolve_spec(rel_path: str, spec: str, index) -> str | None:
    known = set(index.files)
    dep = _resolve(rel_path, spec, known, index.root)
    if dep is None and os.path.splitext(spec)[1] in (".ts", ".mts", ".cts"):
        # a caller rewritten to point at an already-migrated .ts file
        dep = _resolve(rel_path, os.path.splitext(spec)[0], known, index.root)
    return dep


def bindings(rel_path: str, text: str, index) -> dict[str, Binding]:
    root, _ = parse(text)
    out: dict[str, Binding] = {}

    def b(spec: str | None) -> Binding | None:
        if not spec or not spec.startswith("."):
            return None
        dep = _resolve_spec(rel_path, spec, index)
        if dep is None or dep == rel_path:
            return None
        return out.setdefault(dep, Binding(dep))

    for n in _walk(root):
        if n.type == "variable_declarator":
            value = n.child_by_field_name("value")
            bind = b(_require_spec(value))
            if bind is None:
                continue
            name = n.child_by_field_name("name")
            prop = value.child_by_field_name("property") if value.type == "member_expression" else None
            if prop is not None:                           # const m = require('./x').foo
                bind.names.add(_txt(prop))
                if name is not None and name.type == "identifier":
                    bind.local_names.add(_txt(name))
            elif name is not None and name.type == "identifier":
                bind.whole.append(_txt(name))
            elif name is not None and name.type == "object_pattern":
                for p in name.named_children:
                    if p.type == "shorthand_property_identifier_pattern":
                        bind.names.add(_txt(p)); bind.local_names.add(_txt(p))
                    elif p.type == "pair_pattern":
                        key, val = p.child_by_field_name("key"), p.child_by_field_name("value")
                        bind.names.add(_txt(key))
                        if val is not None and val.type == "identifier":
                            bind.local_names.add(_txt(val))
        elif n.type == "import_statement":
            spec_node = n.child_by_field_name("source")
            clause = next((c for c in n.named_children if c.type == "import_require_clause"), None)
            if clause is not None:                         # import x = require('./y')
                bind = b(_string_value(next((c for c in clause.named_children
                                             if c.type == "string"), None)))
                ident = next((c for c in clause.named_children if c.type == "identifier"), None)
                if bind is not None and ident is not None:
                    bind.whole.append(_txt(ident))
                continue
            bind = b(_string_value(spec_node))
            if bind is None:
                continue
            for c in _walk(n):
                if c.type == "import_clause":
                    for part in c.named_children:
                        if part.type == "identifier":      # import x from './y'
                            bind.names.add(DEFAULT); bind.local_names.add(_txt(part))
                        elif part.type == "namespace_import":
                            ident = next((x for x in part.named_children
                                          if x.type == "identifier"), None)
                            if ident is not None:
                                bind.whole.append(_txt(ident))
                elif c.type == "import_specifier":
                    name, alias = c.child_by_field_name("name"), c.child_by_field_name("alias")
                    bind.names.add(_txt(name))
                    bind.local_names.add(_txt(alias or name))
    return out


def used_members(text: str, whole_names: list[str]) -> tuple[set[str], bool]:
    """For module-object bindings: which `x.member`s are used, and whether the
    binding itself is used directly (called, passed around), i.e. its default."""
    root, _ = parse(text)
    members: set[str] = set()
    direct = False
    wanted = set(whole_names)
    for n in _walk(root):
        if n.type != "identifier" or _txt(n) not in wanted:
            continue
        parent = n.parent
        if parent is None:
            continue
        if parent.type == "variable_declarator" and parent.child_by_field_name("name") == n:
            continue                                        # the binding itself
        if parent.type in ("import_require_clause", "nested_type_identifier",
                           "nested_identifier"):
            continue                                        # type-level use: see type_members
        if parent.type == "member_expression" and parent.child_by_field_name("object") == n:
            prop = parent.child_by_field_name("property")
            if prop is not None:
                members.add(_txt(prop))
                continue
        direct = True
    return members, direct


def type_members(text: str, rel_path: str, target: str, index,
                 whole_names: list[str]) -> set[str]:
    """Type names `rel_path` reads from module `target`: `import("./t").Name`
    (TS or JSDoc) and `binding.Name` in type positions."""
    out: set[str] = set()
    for m in _IMPORT_TYPE.finditer(text):
        if _resolve_spec(rel_path, m.group(1), index) == target:
            out.add(m.group(2))
    if whole_names:
        root, _ = parse(text)
        for n in _walk(root):
            if n.type != "nested_type_identifier":
                continue
            kids = n.named_children           # (module, name); field names vary by grammar
            if len(kids) == 2 and kids[1].type == "type_identifier" \
                    and _txt(kids[0]) in whole_names:
                out.add(_txt(kids[1]))
    return out


@dataclass
class Expected:
    """What one importer needs module `target` to export."""
    values: set[str] = field(default_factory=set)
    types: set[str] = field(default_factory=set)
    direct: bool = False                 # the module value itself is called/used


def expected_exports(importer: str, text: str, target: str, index) -> Expected:
    bind = bindings(importer, text, index).get(target)
    whole = bind.whole if bind is not None else []
    e = Expected(types=type_members(text, importer, target, index, whole))
    if bind is None:
        return e
    e.values = {n for n in bind.names if n != DEFAULT}
    e.direct = DEFAULT in bind.names
    if whole:
        members, direct = used_members(text, whole)
        e.values |= members
        e.direct = e.direct or direct
    e.values -= e.types
    return e


_STATEMENT_STOP = ("statement", "declaration", "pair", "method_definition",
                   "public_field_definition")


def call_sites(text: str, local_names: set[str]) -> list[tuple[int, str]]:
    """(first line number, text) for each statement that uses one of
    `local_names`, excluding the import itself. Multi-line calls are kept
    whole up to _MAX_CALL_SITE_LINES, so their arguments are visible."""
    if not local_names:
        return []
    root, _ = parse(text)
    lines = text.splitlines()
    hits: dict[int, str] = {}
    covered: set[int] = set()
    for n in _walk(root):
        if n.type not in ("identifier", "shorthand_property_identifier") \
                or _txt(n) not in local_names:
            continue
        parent = n.parent
        if parent is not None and parent.type in ("variable_declarator",
                                                  "import_require_clause",
                                                  "import_specifier",
                                                  "import_clause"):
            if parent.type != "variable_declarator" or parent.child_by_field_name("name") == n:
                continue
        if parent is not None and parent.type in ("shorthand_property_identifier_pattern",
                                                  "pair_pattern", "object_pattern"):
            continue
        row = n.start_point[0]
        if row in covered:
            continue
        first = lines[row].strip() if row < len(lines) else ""
        if "require(" in first or first.startswith("import "):
            continue
        stmt = n
        while stmt.parent is not None and stmt.parent.type != "program" \
                and not stmt.type.endswith(_STATEMENT_STOP):
            stmt = stmt.parent
        start = stmt.start_point[0] if stmt.start_point[0] == row else row
        end = min(stmt.end_point[0], start + _MAX_CALL_SITE_LINES - 1)
        if stmt.type in ("if_statement", "for_statement", "while_statement",
                         "for_in_statement", "switch_statement", "class_declaration",
                         "function_declaration", "method_definition", "pair"):
            end = row                       # don't pull in a whole block body
        chunk = []
        for r in range(row, end + 1):
            line = lines[r].rstrip() if r < len(lines) else ""
            if len(line.strip()) > _MAX_CALL_SITE_CHARS:
                line = line[:_MAX_CALL_SITE_CHARS] + " …"
            chunk.append(line)
            covered.add(r)
        if end > row and stmt.end_point[0] > end:
            chunk.append("  …")
        hits.setdefault(row + 1, _dedent(chunk))
    return sorted(hits.items())[:_MAX_CALL_SITES]


def _dedent(chunk: list[str]) -> str:
    if len(chunk) == 1:
        return chunk[0].strip()
    pad = min((len(l) - len(l.lstrip()) for l in chunk if l.strip()), default=0)
    return "\n".join(l[pad:] for l in chunk)
