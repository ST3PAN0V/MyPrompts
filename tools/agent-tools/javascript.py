"""JavaScript syntax only. No Node or project plugins are executed."""

import sys
from functools import lru_cache
from pathlib import Path

from navigation import Symbol, qualify

sys.path.append(str(Path(__file__).resolve().parent / "lib"))
import tree_sitter_javascript
from tree_sitter import Language, Parser


@lru_cache(maxsize=1)
def parser():
    return Parser(Language(tree_sitter_javascript.language()))


def field(node, key):
    return node.child_by_field_name(key)


def text(node):
    return node.text.decode("utf8") if node else ""


def unwrap(node):
    while node and node.type == "parenthesized_expression":
        node = node.named_children[0]
    return node


def value(node):
    node = unwrap(node)
    if not node:
        return "?"
    if node.type in (
        "identifier",
        "property_identifier",
        "private_property_identifier",
        "this",
        "super",
    ):
        return text(node)
    if node.type == "member_expression":
        return value(field(node, "object")) + "." + value(field(node, "property"))
    if node.type == "subscript_expression":
        key = field(node, "index")
        if key and key.type == "string" and text(key)[1:-1].isidentifier():
            return value(field(node, "object")) + "." + text(key)[1:-1]
    return "?"


def name_of(node):
    key = field(node, "name")
    start = node
    outer = node
    while outer.parent and outer.parent.type == "parenthesized_expression":
        outer = outer.parent
    if (
        outer.parent
        and outer.parent.type == "call_expression"
        and field(outer.parent, "function") == outer
    ):
        outer = outer.parent
    parent = outer.parent
    for kind, attr in [
        ("variable_declarator", "name"),
        ("pair", "key"),
        ("field_definition", "property"),
        ("assignment_expression", "left"),
    ]:
        if (
            parent
            and parent.type == kind
            and field(parent, "value" if kind != "assignment_expression" else "right") == outer
        ):
            key = field(parent, attr)
            start = parent
            break
    if start.parent and start.parent.type in (
        "lexical_declaration",
        "variable_declaration",
        "expression_statement",
    ):
        if sum(c.type == "variable_declarator" for c in start.parent.named_children) <= 1:
            start = start.parent
    if start.parent and start.parent.type == "export_statement":
        start = start.parent
    if not key:
        return "", start
    name = value(key)
    if key.type == "string" and text(key)[1:-1].isidentifier():
        name = text(key)[1:-1]
    # Include the object name for const obj = {method() {...}}.
    container = parent if node.type == "method_definition" else start.parent
    if (
        container
        and container.type == "object"
        and container.parent
        and container.parent.type == "variable_declarator"
    ):
        name = qualify(value(field(container.parent, "name")), name)
    return name, start


def arguments(node):
    params = field(node, "parameters")
    one = field(node, "parameter")
    names = []
    for arg in params.named_children if params else [one] if one else []:
        if arg.type == "comment":
            continue
        if arg.type == "assignment_pattern":
            names.append(value(field(arg, "left")) + "=…")
        elif arg.type == "rest_pattern":
            names.append("..." + value(arg.named_children[0]))
        else:
            names.append(value(arg))
    return names


def signature(node):
    suffix = " [async]" if any(c.type == "async" for c in node.children) else ""
    return "(" + ", ".join(arguments(node)) + ")" + suffix


FUNCTIONS = {
    "function_declaration",
    "function_expression",
    "generator_function_declaration",
    "generator_function",
    "arrow_function",
    "method_definition",
}
CLASSES = {"class_declaration", "class"}


def parse_js(src, raw):
    raw.decode("utf8")
    tree = parser().parse(raw)
    if tree.root_node.has_error:
        raise ValueError("Синтаксис JS не разобран, проверьте исходник.")

    def walk(node, owner="", deferred=False):
        if node.type in FUNCTIONS | CLASSES:
            name, start = name_of(node)
            if (
                not name
                and start.type == "export_statement"
                and any(t.type == "default" for t in start.children)
            ):
                name = "default"
            if name:
                owner = qualify(owner, name)
                sig = ""
                if src.links and node.type in FUNCTIONS:
                    src.parameters[owner].update(
                        a.removeprefix("...").removesuffix("=…") for a in arguments(node)
                    )
                if src.signatures:
                    sig = " [class]" if node.type in CLASSES else signature(node)
                src.symbols.append(
                    Symbol(owner, start.start_point.row + 1, start.end_point.row + 1, sig)
                )
                deferred = False
            else:
                outer = node
                while outer.parent and outer.parent.type == "parenthesized_expression":
                    outer = outer.parent
                if not (
                    outer.parent
                    and outer.parent.type == "call_expression"
                    and field(outer.parent, "function") == outer
                ):
                    deferred = True
        if src.links:
            if node.type == "export_statement" and any(t.type == "default" for t in node.children):
                decl = field(node, "declaration")
                key = field(decl, "name") if decl else field(node, "value")
                src.default_export = text(key) if key and key.type == "identifier" else "default"
            if node.type in ("call_expression", "new_expression"):
                fn = field(node, "function") or field(node, "constructor")
                src.calls.append((owner, node.start_point.row + 1, value(fn), deferred))
            elif node.type == "import_statement":
                module = text(field(node, "source"))[1:-1]
                for clause in node.named_children:
                    if clause.type != "import_clause":
                        continue
                    for part in clause.named_children:
                        if part.type == "named_imports":
                            for item in part.named_children:
                                if item.type == "import_specifier":
                                    key = field(item, "name")
                                    alias = field(item, "alias") or key
                                    src.aliases["", text(alias)].add(module + "." + text(key))
                        elif part.type == "namespace_import":
                            src.aliases["", text(part.named_children[-1])].add(module)
                        elif part.type == "identifier":
                            src.aliases["", text(part)].add(module + ".default")
        for child in node.named_children:
            walk(child, owner, deferred)

    walk(tree.root_node)
