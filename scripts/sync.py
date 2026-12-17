"""Локальное обновление уже установленного MyPrompts из чистого Git HEAD."""

import argparse
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = "https://github.com/ST3PAN0V/MyPrompts"
BLOCK = re.compile(
    rb"^<!-- BEGIN MyPrompts \| SHA: ([0-9a-f]{40}(?:[0-9a-f]{24})?)"
    rb"(?: \| " + re.escape(SOURCE.encode()) + rb")? -->(\r?\n)"
    rb"(.*?)^<!-- END MyPrompts -->(?=\r?$)",
    re.MULTILINE | re.DOTALL,
)


def git(*args):
    result = subprocess.run(
        ["git", "--no-optional-locks", "-C", ROOT, *args],
        env={**os.environ, "GIT_ALLOW_PROTOCOL": ""},
        capture_output=True,
    )
    if result.returncode:
        raise ValueError(
            f"Git не выполнил {args[0]}. Нужна локальная история от установленного SHA до HEAD."
        )
    return result.stdout


def snapshot(sha):
    files = {}
    listing = git("ls-tree", "-rz", sha, "--", "global/AGENTS.md", "skills")
    for record in listing.split(b"\0")[:-1]:
        header, name = record.decode().split("\t", 1)
        mode, kind, oid = header.split()
        if mode != "100644" or kind != "blob" or ".." in Path(name).parts:
            raise ValueError(f"Неподдерживаемый файл в Git: {name}")
        files[Path(name)] = git("cat-file", "blob", oid)
    rules = files.pop(Path("global/AGENTS.md"), b"")
    skills = {path.relative_to("skills"): data for path, data in files.items()}
    if (
        not rules.strip()
        or not skills
        or any(not skills.get(Path(p.parts[0]) / "SKILL.md") for p in skills)
    ):
        raise ValueError(f"Неполная версия MyPrompts в Git: {sha}")
    rules = rules.replace(b"\r\n", b"\n")
    if not rules.endswith(b"\n"):
        rules += b"\n"
    return rules, skills


def disabled(config):
    if not config.exists() and not config.is_symlink():
        return set()
    try:
        import tomllib
    except ImportError:
        try:
            import tomli as tomllib
        except ImportError:
            raise ValueError(
                "Для чтения config.toml нужен Python 3.11+ или tomli."
            ) from None
    names = set()
    try:
        with config.open("rb") as stream:
            settings = tomllib.load(stream)
        for entry in settings.get("skills", {}).get("config", []):
            if entry.get("enabled") is False:
                path = Path(entry["path"])
                names.add(path.parent.name if path.name == "SKILL.md" else path.name)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ValueError(
            f"Не удалось проверить отключённые навыки в {config}"
        ) from None
    return names


def local_files(folder, expected):
    directories = {parent for p in expected for parent in p.parents}
    found = {}

    def visit(path):
        relative = path.relative_to(folder)
        if path.is_symlink():
            raise ValueError(f"Неподдерживаемый путь: {path}")
        if relative in directories and path.is_dir():
            for child in path.iterdir():
                visit(child)
        elif relative in expected and path.is_file():
            found[relative] = path.read_bytes()
        else:
            raise ValueError(f"Посторонний файл или каталог: {path}")

    for name in sorted({p.parts[0] for p in expected}):
        skill = folder / name
        if skill.exists() or skill.is_symlink():
            visit(skill)
    return found


def replace(path, before, after, staging):
    # При прерывании временный файл останется вне каталогов навыков.
    stream = tempfile.NamedTemporaryFile(dir=staging, delete=False)
    tmp = Path(stream.name)
    try:
        with stream:
            stream.write(after)
        if (
            path.resolve() != path
            or (path.read_bytes() if path.exists() else None) != before
        ):
            raise ValueError(f"Путь изменился во время обновления: {path}")
        path.parent.mkdir(parents=True, exist_ok=True)
        if before is not None:
            tmp.chmod(path.stat().st_mode & 0o777)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def sync(home, folder, apply, prune=False):
    if git("status", "--porcelain", "--untracked-files=normal"):
        raise ValueError("Нужна чистая рабочая копия MyPrompts.")
    override = home / "AGENTS.override.md"
    agents = (
        override if override.exists() or override.is_symlink() else home / "AGENTS.md"
    )
    for path in (agents, folder):
        if path.resolve() != path or path.is_relative_to(ROOT):
            raise ValueError(f"Нужен обычный путь вне исходного репозитория: {path}")
    original = agents.read_bytes()
    block = BLOCK.search(original)
    if not block or any(
        original.count(tag) != 1 for tag in (b"BEGIN MyPrompts", b"END MyPrompts")
    ):
        raise ValueError(
            f"Нужен один установленный блок MyPrompts с полным SHA в {agents}."
        )
    base = block[1].decode()
    head = git("rev-parse", "HEAD").decode().strip()
    if len(base) != len(head):
        raise ValueError("Формат установленного SHA отличается от формата Git.")
    git("merge-base", "--is-ancestor", base, head)
    old_rules, old = snapshot(base)
    rules, target = snapshot(head) if head != base else (old_rules, old)
    removed = sorted(old.keys() - target.keys())
    managed = old | target
    blocked = disabled(home / "config.toml") & {p.parts[0] for p in managed}
    if blocked:
        raise ValueError(f"Отключены в config.toml: {', '.join(sorted(blocked))}")
    if block[3].replace(b"\r\n", b"\n") not in (old_rules, rules):
        raise ValueError(f"Местные изменения в блоке MyPrompts: {agents}")
    marker = f"<!-- BEGIN MyPrompts | SHA: {head} | {SOURCE} -->\n".encode()
    body = (marker + rules + b"<!-- END MyPrompts -->").replace(b"\n", block[2])
    updated = original[: block.start()] + body + original[block.end() :]

    local = local_files(folder, managed)
    for path in old:
        if path.name == "SKILL.md" and path not in local and path in target:
            raise ValueError(f"Не найден установленный навык: {folder / path}")
    conflicts = [p for p, data in local.items() if data not in (old.get(p), target.get(p))]
    if conflicts:
        raise ValueError(
            "Локальные изменения или чужие файлы: " + ", ".join(map(str, conflicts))
        )
    changes = sorted(p for p in target if local.get(p) != target[p])
    print(f"{base} → {head}")
    for path in changes:
        print(folder / path)
    obsolete = [p for p in removed if p in local]
    for path in obsolete:
        print(f"Убрать: {folder / path}")
    if updated != original:
        print(agents)
    if not changes and not obsolete and updated == original:
        print("Файлы уже соответствуют HEAD.")
        return
    if not apply:
        print("Проверка без записи. Для обновления добавьте --apply.")
        return
    if removed and not prune:
        raise ValueError("Для перехода с удалением ресурсов нужен --prune.")
    for path in changes:
        replace(folder / path, local.get(path), target[path], folder)
    # Сначала устанавливаем новые ресурсы. Убираем лишь совпавшие со старой версией.
    for path in obsolete:
        file = folder / path
        if file.resolve() != file or file.read_bytes() != old[path]:
            raise ValueError(f"Изменён старый ресурс: {file}")
        file.unlink()
    retained = {d for p in target for d in p.parents}
    retired = {d for p in removed for d in p.parents} - retained
    for directory in sorted(retired, key=lambda p: len(p.parts), reverse=True):
        path = folder / directory
        if path.exists():
            path.rmdir()
    if local_files(folder, managed) != target:
        raise ValueError("Повторная проверка навыков не прошла. SHA не обновлён.")
    if updated != original:
        replace(agents, original, updated, home)
    if agents.read_bytes() != updated:
        raise ValueError(f"Проверьте содержимое {agents}.")
    print("Файлы MyPrompts обновлены.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--codex-home", type=Path, default=os.getenv("CODEX_HOME") or "~/.codex"
    )
    parser.add_argument("--skills-dir", type=Path, default="~/.agents/skills")
    parser.add_argument("--apply", action="store_true", help="записать изменения")
    parser.add_argument("--prune", action="store_true", help="убрать устаревшие управляемые файлы")
    args = parser.parse_args()
    try:
        sync(
            args.codex_home.expanduser().absolute(),
            args.skills_dir.expanduser().absolute(),
            args.apply,
            args.prune,
        )
    except (ValueError, OSError, RuntimeError) as error:
        sys.exit(f"Обновление остановлено. {error}")
