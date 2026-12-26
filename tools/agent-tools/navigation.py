"""Static source navigation. Never import or execute the project being examined."""

import argparse
import ast
import collections
import os
import posixpath
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

PY = {".py", ".pyi"}
JS = {".js", ".mjs", ".cjs"}
MODULE = "<module>"


@dataclass
class Symbol:
    name: str
    start: int
    end: int
    signature: str = ""


def qualify(owner, name):
    return owner + "." + name if owner else name


def dirname(name):
    return name.rpartition(".")[0]


def short(name):
    return name.rpartition(".")[2]


def annotation(node):
    if node is None:
        return ""
    if any(
        isinstance(c, (ast.Call, ast.Constant))
        and not (isinstance(c, ast.Constant) and c.value is None)
        for c in ast.walk(node)
    ):
        return "…"
    return ast.unparse(node)


def py_signature(node):
    if isinstance(node, ast.ClassDef):
        return " [class]"
    a = node.args

    def arg(x):
        return x.arg + (": " + annotation(x.annotation) if x.annotation else "")

    items = []
    positional = a.posonlyargs + a.args
    for i, x in enumerate(positional):
        items.append(arg(x) + ("=…" if i >= len(positional) - len(a.defaults) else ""))
        if i + 1 == len(a.posonlyargs):
            items.append("/")
    if a.vararg or a.kwonlyargs:
        items.append("*" + (arg(a.vararg) if a.vararg else ""))
    for x, default in zip(a.kwonlyargs, a.kw_defaults, strict=True):
        items.append(arg(x) + ("=…" if default else ""))
    if a.kwarg:
        items.append("**" + arg(a.kwarg))
    result = "(" + ", ".join(items) + ")"
    if node.returns:
        result += " -> " + annotation(node.returns)
    return result + (" [async]" if isinstance(node, ast.AsyncFunctionDef) else "")


def py_target(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return py_target(node.value) + "." + node.attr
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr":
        if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
            attr = node.args[1].value
            if isinstance(attr, str) and attr.isidentifier():
                return "?." + attr
    return "?"


class PythonVisitor(ast.NodeVisitor):
    def __init__(self, source, lines):
        self.src = source
        self.lines = lines
        self.owner = ""
        self.deferred = False

    def definition(self, node):
        name = qualify(self.owner, node.name)
        first = node.lineno
        if node.decorator_list:
            first = node.decorator_list[0].lineno
            while first > 1 and not self.lines[first - 1].lstrip().startswith(b"@"):
                first -= 1
        sig = py_signature(node) if self.src.signatures else ""
        self.src.symbols.append(Symbol(name, first, node.end_lineno, sig))
        # Decorators, defaults and class bases belong to the enclosing scope.
        if self.src.links:
            if not isinstance(node, ast.ClassDef):
                a = node.args
                params = [*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg]
                self.src.parameters[name].update(p.arg for p in params if p)
            for field, value in ast.iter_fields(node):
                if field != "body":
                    for child in value if isinstance(value, list) else [value]:
                        if isinstance(child, ast.AST):
                            self.visit(child)
        old = self.owner, self.deferred
        self.owner, self.deferred = name, False
        for child in node.body:
            self.visit(child)
        self.owner, self.deferred = old

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = definition

    def visit_Lambda(self, node):
        old = self.deferred
        self.deferred = True
        self.generic_visit(node)
        self.deferred = old

    def visit_Import(self, node):
        for a in node.names:
            key = a.asname or a.name.split(".")[0]
            self.src.aliases[self.owner, key].add(a.name if a.asname else key)

    def visit_ImportFrom(self, node):
        prefix = node.module or ""
        if node.level:
            parts = self.src.path.parts[: -node.level]
            prefix = ".".join([*parts, prefix]).strip(".")
        for a in node.names:
            self.src.aliases[self.owner, a.asname or a.name].add(qualify(prefix, a.name))

    def visit_Call(self, node):
        if self.src.links:
            self.src.calls.append((self.owner, node.lineno, py_target(node.func), self.deferred))
        self.generic_visit(node)


class Source:
    def __init__(self, path, raw, *, signatures=False, links=False, references=None):
        self.path = path
        self.refs = set()
        if references:
            self.refs = {n for n, line in enumerate(raw.splitlines(), 1) if references.search(line)}
        self.symbols = []
        self.calls = []
        self.aliases = collections.defaultdict(set)
        self.parameters = collections.defaultdict(set)
        self.default_export = None
        self.links = links
        self.signatures = signatures
        if path.suffix in PY:
            tree = ast.parse(raw, filename=str(path))
            PythonVisitor(self, raw.splitlines(True)).visit(tree)
        elif path.suffix in JS:
            from javascript import parse_js

            parse_js(self, raw)
        else:
            raise ValueError(
                "Используйте Python, JS, MJS, CJS или agent-tools read FILE --lines A:B."
            )

    def expand(self, owner, expr):
        head, _, tail = expr.partition(".")
        while True:
            key = (owner, head)
            if key in self.aliases:
                return {p + ("." + tail if tail else "") for p in self.aliases[key]}
            if head in self.parameters.get(owner, ()):
                return set()
            if not owner:
                return {expr}
            owner = dirname(owner)


def symbols_for_read(path, raw):
    try:
        return [(s.name, s.start, s.end) for s in Source(path, raw).symbols]
    except SyntaxError as exc:
        raise ValueError(f"{exc}. Используйте agent-tools read FILE --lines A:B.") from exc


def git(root, *args):
    return subprocess.check_output(
        ["git", "--no-optional-locks", "-C", str(root), *args], stderr=sys.stderr
    )


def git_root():
    p = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True)
    return Path(os.fsdecode(p.stdout.rstrip(b"\n"))) if p.returncode == 0 else None


def paths(root, scope):
    if root:
        raw = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
        rows = sorted({Path(os.fsdecode(p)) for p in raw.split(b"\0") if p})
    else:
        root = Path.cwd()
        rows = []
        for parent, dirs, names in os.walk(root):
            dirs[:] = sorted(
                d
                for d in dirs
                if not d.startswith(".")
                and d not in {"node_modules", "__pycache__", "venv", "dist", "build", "target"}
            )
            rows.extend(
                (Path(parent) / n).relative_to(root) for n in sorted(names) if not n.startswith(".")
            )
    if scope:
        prefix = Path(os.path.abspath(scope)).relative_to(root)
        rows = [p for p in rows if p.is_relative_to(prefix)]
    return [
        p
        for p in rows
        if (root / p).is_file()
        and not (root / p).is_symlink()
        and (root / p).resolve().is_relative_to(root)
    ]


def read_source(root, path, **options):
    try:
        return Source(path, (root / path).read_bytes(), **options)
    except (SyntaxError, ValueError, OSError, RecursionError) as err:
        print(f"! {path}: {err}", file=sys.stderr)
        return None


def outline(args):
    root = git_root()
    files = paths(root, args.path)
    root = root or Path.cwd()
    if not files:
        raise ValueError("Нет доступных файлов для карты.")
    if not (args.symbols or args.signatures or args.find or (args.path and args.path.is_file())):
        groups = collections.defaultdict(list)
        for f in files:
            groups[f.parent].append(f.name)
        print(
            f"{len(files)} files | {sum(p.suffix in PY for p in files)} Python | {sum(p.suffix in JS for p in files)} JS"
        )
        for folder, names in groups.items():
            print(f"{folder}/  " + "  ".join(names))
        return 0
    failed = found = printed = 0
    for p in files:
        if p.suffix not in PY | JS:
            if not args.find or args.find in str(p):
                if not args.limit or found < args.limit:
                    print(f"{p}  [file]")
                    printed += 1
                found += 1
            continue
        src = read_source(root, p, signatures=args.signatures)
        if src is None:
            failed += 1
            continue
        rows = [s for s in src.symbols if not args.find or args.find in s.name]
        if rows or not args.find or args.find in str(p):
            count = max(1, len(rows))
            if not args.limit or found < args.limit:
                print(p)
                shown = rows[: args.limit - found] if args.limit else rows
                for s in shown:
                    print(f"  {s.start}-{s.end} {s.name}{s.signature}")
                printed += max(1, len(shown))
            found += count
    if printed < found:
        print(f"Показано {printed} из {found}. Уточните путь или --find. Все записи: --limit 0.")
    return 2 if failed else int(not found)


def default_import(src, expanded, dest, symbol):
    if not expanded.endswith(".default") or dest.default_export != symbol.name:
        return False
    spec = expanded.removesuffix(".default")
    if not spec.startswith("."):
        return False
    imported = Path(posixpath.normpath(src.path.parent / spec))
    return imported == dest.path or (not imported.suffix and imported == dest.path.with_suffix(""))


def calls(args):
    root = git_root()
    selector, sep, name = args.symbol.rpartition(":")
    if not name or not short(name) or (sep and not selector):
        raise ValueError("Нужно имя или FILE:NAME.")
    files = paths(root, args.path)
    root = root or Path.cwd()
    target = None
    if sep:
        local = Path(os.path.abspath(selector)).relative_to(root)
        target = local if local in files or selector.startswith(("./", "../")) else Path(selector)
        if target not in files:
            raise ValueError("Файл вне области поиска.")
    supported = PY | JS
    if target:
        supported = PY if target.suffix in PY else JS
    refs = None
    if getattr(args, "refs", False):
        refs = re.compile(rb"(?<![\w$])" + re.escape(short(name).encode()) + rb"(?![\w$])")
    sources = []
    matches = []
    failed = 0
    for p in files:
        if p.suffix not in supported or (args.op == "calls" and target and p != target):
            continue
        src = read_source(root, p, links=True, references=refs)
        if src is None:
            if p == target:
                return 2
            failed += 1
            continue
        sources.append(src)
        if not target or target == p:
            matches.extend(
                (src, s) for s in src.symbols if s.name == name or s.name.endswith("." + name)
            )
    if target and any(s.name == name for _, s in matches):
        matches = [(src, s) for src, s in matches if s.name == name]
    if len(matches) > 1:
        for src, s in matches:
            print(f"{src.path}:{s.name} L{s.start}")
        raise ValueError("Несколько определений. Уточните FILE:Class.method или область поиска.")
    if failed and not matches and args.op == "calls":
        return 2
    if not sources:
        raise ValueError("Нет разобранных файлов в области поиска.")
    if not matches and (args.op == "calls" or target):
        raise ValueError("Определение не найдено.")
    if matches:
        dest, symbol = matches[0]
        print(f"{dest.path}:{symbol.name} L{symbol.start}-{symbol.end}")
    results = collections.defaultdict(list)
    unresolved = 0
    other = {}
    for src in sources:
        if matches and (src.path.suffix in JS) != (dest.path.suffix in JS):
            continue
        if args.op == "calls" and src is not dest:
            continue
        for owner, line, expr, deferred in src.calls:
            if args.op == "calls" and owner != symbol.name:
                continue
            expanded = src.expand(owner, expr)
            if args.op == "calls":
                label = expr
                if expanded and expanded != {expr}:
                    label += " (" + " | ".join(sorted(expanded)) + ")"
            else:
                if expr == "?":
                    unresolved += 1
                default = matches and any(default_import(src, e, dest, symbol) for e in expanded)
                if (
                    not default
                    and short(name) != short(expr)
                    and not any(short(name) == short(e) for e in expanded)
                ):
                    continue
                direct = False
                if matches and (len(expanded) == 1 or expr.startswith(("self.", "cls."))):
                    module = ".".join(dest.path.with_suffix("").parts)
                    direct = (
                        default
                        or module + "." + symbol.name in expanded
                        or (
                            src is dest
                            and (
                                expr == symbol.name
                                or (
                                    expr.startswith(("self.", "cls.", "this."))
                                    and dirname(owner) == dirname(symbol.name)
                                    and short(expr) == short(symbol.name)
                                )
                            )
                        )
                    )
                label = ("" if direct else "? ") + f"{src.path} {owner or MODULE}"
                if expr != short(name):
                    label += " -> " + expr
            if deferred:
                label = ("? " if not label.startswith("?") else "") + label + " [callback]"
            results[label].append(line)
            src.refs.discard(line)
        if src.refs:
            other[src.path] = sorted(src.refs)
    print("Статический поиск. ? — цель не определена точно.")
    for label, lines in results.items():
        print(f"{label} L" + ",".join(map(str, sorted(lines))))
    if unresolved:
        print(f"В области поиска {unresolved} вызовов без статического имени.")
    if not results:
        print("Явных вызовов не найдено.")
    if other:
        print("Другие строки с именем (включая определения, импорты и строки):")
        for path, lines in other.items():
            print(f"{path} L" + ",".join(map(str, lines)))
    return 2 if failed else 0


def command(argv):
    parser = argparse.ArgumentParser(prog="agent-tools " + argv[0])
    if argv[0] == "map":
        parser.epilog = "Связи: agent-tools map --related [FILE[:NAME] | NAME] [--limit N]"
        parser.add_argument("--symbols", action="store_true")
        parser.add_argument("--signatures", action="store_true")
        parser.add_argument("--find", metavar="NAME")
        parser.add_argument("--limit", type=int, default=200, help="Limit symbol rows (0 for all)")
    else:
        parser.add_argument("symbol", metavar="[FILE:]NAME")
        if argv[0] == "callers":
            parser.add_argument(
                "--refs",
                action="store_true",
                help="Include other lines with the name, including strings and imports",
            )
    parser.add_argument("path", nargs="?", type=Path)
    args = parser.parse_args(argv[1:])
    if getattr(args, "limit", 0) < 0:
        parser.error("--limit должен быть неотрицательным")
    args.op = argv[0]
    return outline(args) if args.op == "map" else calls(args)


def changed_symbols(src, ranges):
    # Assign lines to the innermost definition. A module-level edit must remain visible.
    owners = {}
    for s in src.symbols:
        for i in range(s.start, s.end + 1):
            current = owners.setdefault(i, [])
            # Two declarations on one line can both be affected (notably JS).
            if (
                current
                and s.name.startswith(current[-1].name + ".")
                and current[-1].start < i < current[-1].end
            ):
                current.pop()
            current.append(s)
    touched = {}
    for start, length in ranges:
        for i in range(start, start + length):
            if i not in owners:
                touched.setdefault(MODULE, i)
            else:
                for s in owners[i]:
                    touched.setdefault(s.name, i)
    return touched


def describe(root, status, old, new, patch, live):
    a, b = old[0], new[0]
    print(f"{status} {a} -> {b}" if a != b else f"{status} {b}")
    if not any(path.suffix in PY | JS for path in (a, b)):
        print("  [file]")
        return
    if status == "T":
        print("  [file: type changed]")
        return
    if status.startswith("U"):
        raise ValueError("Конфликт индекса")

    def version(path, mode, oid, worktree=False):
        if not int(mode):
            return Source(path, b"")
        if not mode.startswith(b"100") or path.suffix not in PY | JS:
            raise ValueError("Необычный тип файла или смена языка, проверьте патч")
        if worktree:
            local = root / path
            if (
                local.is_symlink()
                or not local.is_file()
                or not local.resolve().is_relative_to(root)
            ):
                raise ValueError("Файл изменился или является ссылкой")
            raw = local.read_bytes()
        else:
            raw = git(root, "cat-file", "blob", oid)
        return Source(path, raw)

    if old[1] == b"000000" or new[1] == b"000000":
        deleted = new[1] == b"000000"
        src = version(*(old if deleted else new), worktree=live and not deleted)
        sign = "-" if deleted else "+"
        print("  " + sign + " " + MODULE, *[f"{s.name}:{s.start}" for s in src.symbols])
        return
    hunks = re.findall(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", patch, re.M)
    if not hunks:
        print("  [file: mode, rename or binary]")
        return
    before, after = version(*old), version(*new, worktree=live)
    left = changed_symbols(before, [(int(x), int(n or 1)) for x, n, _, _ in hunks])
    right = changed_symbols(after, [(int(y), int(n or 1)) for _, _, y, n in hunks])
    names_a = {s.name for s in before.symbols} | {MODULE}
    names_b = {s.name for s in after.symbols} | {MODULE}
    for sym in before.symbols:
        if sym.name not in names_b:
            left.setdefault(sym.name, sym.start)
    for sym in after.symbols:
        if sym.name not in names_a:
            right.setdefault(sym.name, sym.start)
    for name in dict.fromkeys([*left, *right]):
        sign = "-" if name not in names_b else "+" if name not in names_a else "~"
        print(f"  {sign} {name} {left.get(name, '-')}:{right.get(name, '-')}")


def diff_symbols(args):
    opts = argparse.ArgumentParser(
        prog="agent-tools diff --symbols", usage="%(prog)s [--cached | REV [REV]] [-- PATH ...]"
    )
    opts.add_argument("--cached", "--staged", action="store_true")
    opts.add_argument("refs", nargs="*")
    stop = args.index("--") if "--" in args else len(args)
    parsed = opts.parse_args(args[:stop])
    if len(parsed.refs) > 2 or (parsed.cached and len(parsed.refs) > 1):
        opts.error("Ожидается до двух ревизий")
    root = git_root()
    if not root:
        raise ValueError("Нужен репозиторий Git")
    paths_arg = args[stop + 1 :]
    cwd = Path.cwd()
    overview = not parsed.cached and not parsed.refs
    stages = (
        [("INDEX", ["--cached"]), ("WORKTREE", [])]
        if overview
        else [
            (
                "INDEX" if parsed.cached else "DIFF",
                (["--cached"] if parsed.cached else []) + parsed.refs,
            )
        ]
    )
    errors = 0
    for label, refs in stages:
        raw = git(
            cwd,
            "diff",
            "--raw",
            "-z",
            "--no-abbrev",
            "-U0",
            "--no-color",
            "--no-relative",
            "--no-ext-diff",
            "--no-textconv",
            "--find-renames",
            *refs,
            "--",
            *paths_arg,
        )
        if not raw:
            continue
        header, _, body = raw.partition(b"\0\0")
        fields = collections.deque(header.split(b"\0"))
        entries = []
        while fields:
            meta = fields.popleft()
            if meta.startswith(b"::") or not meta.startswith(b":") or len(meta.split()) != 5:
                raise ValueError("Неоднозначный diff, проверьте git status и полный патч.")
            om, nm, oh, nh, status = meta[1:].split()
            path = Path(os.fsdecode(fields.popleft()))
            new = Path(os.fsdecode(fields.popleft())) if status[:1] in (b"R", b"C") else path
            entries.append((status.decode(), (path, om, oh), (new, nm, nh)))
        patches = re.split(rb"^diff --git ", body, flags=re.M)[1:]
        # A Git type change produces a deletion and an addition in the patch stream.
        if len(patches) > len(entries) and len(patches) == len(entries) + sum(
            e[0] == "T" for e in entries
        ):
            pieces = iter(patches)
            patches = [
                next(pieces) + next(pieces) if e[0] == "T" else next(pieces) for e in entries
            ]
        if len(patches) != len(entries):
            raise ValueError("Число файлов и патчей различается. Сверьте полный diff.")
        print(label)
        live = label != "INDEX" and len(refs) < 2 and not any(".." in r for r in refs)
        for entry, patch in zip(entries, patches, strict=True):
            try:
                describe(root, *entry, patch, live)
            except (
                OSError,
                SyntaxError,
                ValueError,
                RecursionError,
                subprocess.CalledProcessError,
            ) as err:
                print(f"  ! {entry[2][0]}: {err}", file=sys.stderr)
                errors += 1
    if overview:
        raw = git(
            cwd if paths_arg else root,
            "ls-files",
            "--others",
            "--exclude-standard",
            "--full-name",
            "-z",
            "--",
            *paths_arg,
        )
        if raw:
            print("UNTRACKED")
        for p in raw.split(b"\0"):
            if not p:
                continue
            path = Path(os.fsdecode(p))
            try:
                describe(root, "?", (path, b"000000", b"0"), (path, b"100644", b"0"), b"", True)
            except (OSError, SyntaxError, ValueError, RecursionError) as err:
                print(f"  ! {path}: {err}", file=sys.stderr)
                errors += 1
    return 2 if errors else 0
