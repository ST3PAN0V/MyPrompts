"""File-level static dependencies, shared by related, impact and affected tests."""

import argparse
import ast
import fnmatch
import glob
import os
import shlex
import subprocess
import sys
from collections import defaultdict, deque
from pathlib import Path

from navigation import JS, PY, Source, git, git_root, paths


def changes(root):
    # Both sides of a rename matter. Never read a deleted or ignored file.
    names = set()
    for args in (
        ("diff", "--cached", "--no-renames", "--name-only"),
        ("diff", "--no-renames", "--name-only"),
        ("ls-files", "--others", "--exclude-standard"),
    ):
        names.update(Path(os.fsdecode(p)) for p in git(root, *args, "-z", "--").split(b"\0") if p)
    return names


def config(raw):
    try:
        import tomllib
    except ImportError:
        sys.path.append(str(Path(__file__).resolve().parent / "lib"))
        import tomli as tomllib
    try:
        tool = tomllib.loads(raw.decode("utf8")).get("tool", {})
        pytest = tool.get("pytest", {})
        options = pytest.get("ini_options", pytest)
        related = tool.get("agent-tools", {}).get("related", {})
        if not isinstance(options, dict) or not isinstance(related, dict):
            raise ValueError
        return options, related
    except (ValueError, AttributeError) as error:
        raise ValueError(
            "Проверьте TOML и таблицы tool.pytest.ini_options, tool.agent-tools.related."
        ) from error


def words(value):
    if isinstance(value, str):
        return shlex.split(value)
    if isinstance(value, list) and all(isinstance(s, str) for s in value):
        return value
    raise ValueError("Ожидается строка или список строк в pyproject.toml.")


def conftest_ignores(root, files, changed):
    """Read literal exclusions from the working tree and the last commit."""
    configs = {p for p in files | changed if p.name == "conftest.py"}
    for path in configs:
        if path in files:
            yield from literal_ignores(path, (root / path).read_bytes())
        if path in changed and has_head(root) and git(root, "ls-tree", "HEAD", "--", str(path)):
            yield from literal_ignores(path, git(root, "show", f"HEAD:{path}"))


def literal_ignores(path, raw):
    if b"collect_ignore" not in raw:
        return
    for node in ast.parse(raw).body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        for target in targets:
            if not isinstance(target, ast.Name) or target.id not in {
                "collect_ignore",
                "collect_ignore_glob",
            }:
                continue
            if isinstance(node.value, (ast.List, ast.Tuple, ast.Set)):
                for item in node.value.elts:
                    if isinstance(item, ast.Constant) and isinstance(item.value, str):
                        yield target.id, path.parent / item.value


def pytest_files(root, files, options, ignores):
    parser = argparse.ArgumentParser(allow_abbrev=False, add_help=False)
    parser.add_argument("--ignore", action="append", default=[])
    parser.add_argument("--ignore-glob", action="append", default=[])
    opts, other = parser.parse_known_args(words(options.get("addopts", "")))
    if any(not arg.startswith("-") or arg == "--" for arg in other):
        raise ValueError(
            "Проверьте addopts в pyproject.toml: лишние пути или отдельные значения. "
            "Для значений используйте --параметр=значение."
        )
    for key, path in ignores:
        (opts.ignore if key == "collect_ignore" else opts.ignore_glob).append(path)
    testpaths = words(options.get("testpaths", []))
    roots = set()
    for pattern in testpaths:
        if Path(pattern).is_absolute() or ".." in Path(pattern).parts:
            raise ValueError("Укажите testpaths внутри репозитория относительно корня.")
        roots.update(Path(p) for p in glob.iglob(pattern, root_dir=root, recursive=True))
    norecurse = words(
        options.get("norecursedirs", "*.egg .* _darcs build CVS dist node_modules venv {arch}")
    )
    patterns = words(options.get("python_files", ["test_*.py", "*_test.py"]))
    excluded = {os.path.normpath(root / name) for name in opts.ignore}
    globs = [os.path.normpath(root / name) for name in opts.ignore_glob]
    for p in files:
        if p.suffix != ".py" or not any(p.match(pat) for pat in patterns):
            continue
        if testpaths and not roots.intersection((p, *p.parents)):
            continue
        if any(d.match(pat) for d in p.parents if d.name for pat in norecurse):
            continue
        candidates = [str(root / q) for q in (p, *p.parents)]
        if excluded.intersection(candidates) or any(
            fnmatch.fnmatchcase(candidate, glob) for glob in globs for candidate in candidates
        ):
            continue
        yield p


def has_head(root):
    return not subprocess.run(
        ["git", "-C", root, "rev-parse", "--verify", "--quiet", "HEAD"],
        stdout=subprocess.DEVNULL,
    ).returncode


def selection(root, files, changed):
    cfg = Path("pyproject.toml")
    path = root / cfg
    if path.is_symlink() or (cfg in changed and not path.is_file()):
        raise ValueError("Восстановите pyproject.toml и проверьте исключения тестов.")
    options, related = config(path.read_bytes()) if path.exists() else ({}, {})
    ignores = list(conftest_ignores(root, files, changed))
    tests = set(pytest_files(root, files, options, ignores))
    # A local edit must not silently enable tests excluded by the committed policy.
    if cfg in changed and has_head(root) and git(root, "ls-tree", "HEAD", "--", str(cfg)):
        original, _ = config(git(root, "show", "HEAD:pyproject.toml"))
        tests.intersection_update(pytest_files(root, files, original, ignores))
    return options, related, tests


def python_deps(src, raw, modules, resources):
    tree = ast.parse(raw, filename=str(src))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield from modules.get(Path(*alias.name.split(".")), ())
        elif isinstance(node, ast.ImportFrom):
            if node.level > len(src.parts):
                continue
            base = src.parents[node.level - 1] if node.level else Path()
            module = base.joinpath(*(node.module or "").split("."))
            yield from modules.get(module, ())
            for alias in node.names:
                yield from modules.get(module / alias.name, ())
        elif resources and isinstance(node, ast.Constant) and isinstance(node.value, str):
            # Test wrappers commonly start Node or read JSON via Path(__file__).
            yield from resources.get(node.value.rsplit("/", 1)[-1], ())


def js_deps(src, raw, files, resources):
    from javascript import field, parser, text

    tree = parser().parse(raw)
    if tree.root_node.has_error:
        raise ValueError
    loads_files = b"readFile" in raw
    builds_js_paths = loads_files and b".js" in raw
    todo = [tree.root_node]
    while todo:
        node = todo.pop()
        todo.extend(node.named_children)
        if loads_files and node.type == "string":
            # Node test harnesses also load fixtures and arrays of script names.
            spec = text(node)[1:-1]
            if spec.startswith(("./", "../")):
                path = Path(os.path.normpath(src.parent / spec))
                if path in files:
                    yield path
            elif "/" not in spec:
                yield from resources.get(spec, ())
                if builds_js_paths:
                    yield from resources.get(spec + ".js", ())
        literal = None
        if node.type in {"import_statement", "export_statement"}:
            literal = field(node, "source")
        elif node.type == "call_expression" and text(field(node, "function")) in (
            "require",
            "import",
        ):
            args = field(node, "arguments").named_children
            if args:
                literal = args[0]
        if not literal or literal.type != "string":
            continue
        spec = text(literal)[1:-1]
        if not spec.startswith(("./", "../")):
            continue
        base = Path(os.path.normpath(src.parent / spec))
        if base in files:
            yield base
        else:
            for ext in JS:
                for p in (Path(str(base) + ext), base / ("index" + ext)):
                    if p in files:
                        yield p


def graph(root, files, known, options, related, tests):
    modules = defaultdict(set)
    resources = defaultdict(set)
    prefixes = [Path(), Path("src"), *map(Path, words(options.get("pythonpath", [])))]
    if "--import-mode=importlib" not in words(options.get("addopts", "")):
        # In prepend/append mode pytest adds the test package root to sys.path.
        for test in tests:
            directory = test.parent
            while directory.name and directory / "__init__.py" in files:
                directory = directory.parent
            if directory not in prefixes:
                prefixes.append(directory)
    for p in known:
        if p.suffix in JS | {".json", ".html", ".css"}:
            resources[p.name].add(p)
        if p.suffix not in PY:
            continue
        for prefix in prefixes:
            if p.is_relative_to(prefix):
                name = p.relative_to(prefix).with_suffix("")
                modules[name.parent if name.name == "__init__" else name].add(p)

    edges = defaultdict(set)
    failed = []
    for src in sorted(files):
        if src.suffix not in PY | JS:
            continue
        try:
            raw = (root / src).read_bytes()
            if src.suffix in PY:
                edges[src].update(
                    python_deps(src, raw, modules, resources if src in tests else None)
                )
                for dep in edges[src] | {src}:
                    edges[src].update(
                        d / "__init__.py" for d in dep.parents if d / "__init__.py" in known
                    )
            else:
                edges[src].update(js_deps(src, raw, known, resources))
        except (OSError, ValueError, SyntaxError, RecursionError):
            failed.append(src)
        if src in tests:
            edges[src].update(d / "conftest.py" for d in src.parents if d / "conftest.py" in known)
        edges[src].discard(src)

    for name, patterns in related.items():
        src = Path(name)
        if src not in files:
            raise ValueError(f"{name}: проверьте путь потребителя в tool.agent-tools.related.")
        for pattern in words(patterns):
            matches = {p for p in known if fnmatch.fnmatchcase(str(p), pattern)}
            if not matches:
                raise ValueError(f"{pattern}: нет файлов. Обновите связи {name} в pyproject.toml.")
            edges[src].update(matches - {src})
    return edges, failed


def seeds(root, names, known):
    result = set()
    for name in names:
        local = Path(os.path.abspath(name)).relative_to(root)
        matches = {p for p in known if p.is_relative_to(local)}
        if not matches:
            matches = {p for p in known if p.is_relative_to(name)}
        if not matches:
            raise ValueError(f"{name}: путь не найден. Проверьте git status и agent-tools map.")
        result.update(matches)
    return result


def consumers(edges, start):
    reverse = defaultdict(set)
    for src, deps in edges.items():
        for dep in deps:
            reverse[dep].add(src)
    # First predecessor gives a shortest explanation, even with import cycles.
    todo = deque(sorted(start))
    parent = dict.fromkeys(todo)
    while todo:
        dep = todo.popleft()
        for src in sorted(reverse[dep]):
            if src not in parent:
                parent[src] = dep
                todo.append(src)
    return parent


def show(title, entries, limit):
    if not entries:
        return
    print(f"{title} ({len(entries)})")
    for entry in entries[: limit or None]:
        print(" ", entry)
    if limit and len(entries) > limit:
        print(f"  … ещё {len(entries) - limit}. Все пути: --limit 0.")


def focus(root, files, changed, op, names, limit):
    known = files | changed
    symbol = ""
    if op == "map" and len(names) == 1 and ":" in names[0] and not Path(names[0]).exists():
        name, symbol = names[0].rsplit(":", 1)
        if not name or not symbol:
            raise ValueError("Укажите FILE:NAME.")
        names = [name]
    if (
        op == "map"
        and len(names) == 1
        and not symbol
        and names[0].isidentifier()
        and not Path(names[0]).exists()
        and not (root / names[0]).exists()
    ):
        symbol = names[0]
        start = set()
        for p in files:
            if p.suffix not in PY | JS:
                continue
            raw = (root / p).read_bytes()
            if symbol.encode() not in raw:
                continue
            try:
                if any(s.name.split(".")[-1] == symbol for s in Source(p, raw).symbols):
                    start.add(p)
            except (ValueError, SyntaxError, RecursionError):
                continue
        if len(start) != 1:
            show("Совпадения", sorted(start), limit)
            raise ValueError("Уточните определение: map --related FILE:NAME.")
    else:
        start = seeds(root, names, known) if names else changed
    if symbol and (
        len(start) != 1 or not start <= files or next(iter(start)).suffix not in PY | JS
    ):
        raise ValueError("Для символа укажите один существующий файл Python или JavaScript.")
    return start, symbol


# Explicit test paths can bypass pytest's collection rules. Keep the project's
# normal discovery and only narrow it. No collection or plugin loading in dry runs.
PYTEST_RUNNER = """
import sys
from pathlib import Path
import pytest

selected = {Path(p).absolute() for p in sys.argv[1:]}
del sys.argv[1:]
allowed = selected | {d for p in selected for d in p.parents}

class Selection:
    def pytest_configure(self, config):
        # A testpaths glob may expand to individual files. Collect their
        # directories instead, so that pytest also applies its ignore rules.
        roots = [Path(arg) for arg in config.args]
        config.args[:] = list(dict.fromkeys(str(p.parent if p.is_file() else p) for p in roots))

    @pytest.hookimpl(tryfirst=True)
    def pytest_ignore_collect(self, collection_path):
        if collection_path not in allowed:
            return True

    @pytest.hookimpl(hookwrapper=True)
    def pytest_collect_file(self, file_path):
        # A project hook may have returned False before pytest_ignore_collect.
        result = yield
        if file_path not in selected:
            result.force_result([])

sys.exit(pytest.main(["-q"], plugins=[Selection()]))
"""


def run_selected(selected, args, parser, view, run_command, root):
    if not selected:
        print("Связанные pytest-тесты не найдены. Проверьте косвенные связи и полный набор.")
        return 5
    show("Кандидаты pytest до правил сбора проекта", selected, 0)
    if args.dry_run:
        return 0
    python = root / ".venv/bin/python"
    if os.environ.get("PYTEST_ADDOPTS"):
        parser.error("Проверьте PYTEST_ADDOPTS и уберите из окружения перед выборочным запуском.")
    ini = (root / "setup.cfg", root / "tox.ini")
    if any(
        (root / cfg).exists()
        for cfg in ("pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml")
    ) or any(
        path.is_symlink() or (path.is_file() and b"pytest]" in path.read_bytes()) for path in ini
    ):
        parser.error("Отдельный конфиг pytest: проверьте исключения и запустите test -- КОМАНДА.")
    runner = [str(python) if python.is_file() else "python3", "-c", PYTEST_RUNNER]
    save = ["--save", str(args.save)] if args.save else []
    return run_command("test", save + ["--", *runner, *map(str, selected)], view, cwd=root)


def command(argv, view, run_command):
    op = argv[0]
    parser = argparse.ArgumentParser(prog="agent-tools " + op, allow_abbrev=False)
    if op == "map":
        parser.add_argument(
            "--related",
            required=True,
            action="store_true",
            help="Связи файлов по пути, FILE:NAME или уникальному имени",
        )
    if op == "test":
        parser.add_argument("--affected", required=True, action="store_true")
        parser.add_argument(
            "--dry-run", action="store_true", help="Только показать выбранные тесты"
        )
        parser.add_argument("--save", type=Path)
    else:
        parser.add_argument("--limit", type=int, default=12)
    parser.add_argument(
        "paths",
        nargs="*",
        metavar="PATH",
        help="Файлы или каталоги. Без путей — индекс, рабочая копия и новые файлы Git.",
    )
    args = parser.parse_args(argv[1:])
    limit = getattr(args, "limit", 0)
    if limit < 0:
        parser.error("--limit должен быть неотрицательным")
    root = git_root()
    if not root:
        raise ValueError("Перейдите в рабочую копию Git.")
    files = {p for p in paths(root, None) if (root / p).resolve() == root / p}
    changed = changes(root)
    known = files | changed
    start, symbol = focus(root, files, changed, op, args.paths, limit)
    if not start:
        print("Нет изменений. Укажите путь для анализа.")
        return 5 if op == "test" else 0
    try:
        options, related, tests = selection(root, files, changed)
    except ValueError as exc:
        print(exc)
        return 2
    edges, failed = graph(root, files, known, options, related, tests)
    parent = consumers(edges, start)
    selected = sorted(tests.intersection(parent))
    if failed:
        show("Не разобрано, проверьте синтаксис и права", failed, 10)
        if op == "test":
            print("Выбор неполный, тесты не запущены. Проверьте команду полного набора.")
            return 2
    if op == "test":
        return run_selected(selected, args, parser, view, run_command, root)

    show("Вход", sorted(start), limit)
    if op == "map":
        if len(start) == 1:
            src = next(iter(start))
            if src in files and src.suffix in PY | JS and src not in failed:
                defs = Source(src, (root / src).read_bytes()).symbols
                rows = [
                    f"{src}:{s.name} L{s.start}"
                    for s in defs
                    if not symbol or s.name == symbol or s.name.endswith("." + symbol)
                ]
                if symbol and not rows:
                    raise ValueError(f"Нет определения {symbol}. Уточните через map --find.")
                show("Определения", rows, limit)
        show("Зависимости", sorted({d for p in start for d in edges[p]} - start), limit)
    show(
        "Тесты pytest",
        [f"{p} ← {parent[p]}" if parent[p] else str(p) for p in selected],
        limit,
    )
    show(
        "Потребители (файл ← зависимость)",
        [f"{p} ← {d}" for p, d in parent.items() if d and p not in tests],
        limit,
    )
    print("Связи на уровне файлов. Динамические зависимости проверяйте отдельно.")
    return 2 if failed else 0
