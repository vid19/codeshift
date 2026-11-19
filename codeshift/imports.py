"""Keep literal module paths valid when a source file changes its extension."""
import os
from pathlib import Path

from tree_sitter import Language, Parser
import tree_sitter_typescript


def update_callers(index, source, destination):
    """Edit only module specifiers in migratable callers, inside the task checkpoint."""
    parser = Parser(Language(tree_sitter_typescript.language_typescript()))
    original = Path(index.abs_path(source)).resolve()
    changed = []
    for caller in index.get(source).importers:
        path = Path(index.abs_path(caller))
        if not path.exists():
            path = path.with_suffix(".ts")
        if not path.is_file():
            continue
        data = path.read_bytes()
        if original.suffix.encode() not in data:
            continue
        spans = []
        nodes = [parser.parse(data).root_node]
        while nodes:
            node = nodes.pop()
            nodes.extend(node.named_children)
            literal = node.child_by_field_name("source")
            if node.type == "call_expression":
                callee = node.child_by_field_name("function")
                args = node.child_by_field_name("arguments")
                if callee and callee.text in (b"require", b"require.resolve", b"import") and args and args.named_children:
                    literal = args.named_children[0]
            if literal is None or literal.type != "string":
                continue
            spec = literal.text[1:-1].decode()
            if spec.startswith(".") and spec.endswith(original.suffix) and (path.parent / spec).resolve() == original:
                spans.append((literal.end_byte - 1 - len(original.suffix), literal.end_byte - 1))
        if spans:
            for start, end in sorted(spans, reverse=True):
                data = data[:start] + Path(destination).suffix.encode() + data[end:]
            path.write_bytes(data)
            changed.append(os.path.relpath(path, index.root))
    return changed
