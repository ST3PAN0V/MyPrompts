"""Install only the CLI and its Codex instructions. Preview by default."""

import argparse
import hashlib
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

SOURCE = Path(__file__).resolve().parent
PROGRAM = "agent-tools"
CODE = (
    PROGRAM,
    "context_output.py",
    "navigation.py",
    "javascript.py",
    "check_context.py",
    "check_navigation.py",
)
PACKAGES = {
    "lib": ("tree-sitter==0.26.1", "tree-sitter-javascript==0.25.0"),
    "tokenizer": ("tiktoken==0.14.0", "regex==2026.9.29"),
}
START = b"<!-- agent-tools sha256="
END = b"<!-- /agent-tools -->"
TITLE = "## Контекст Codex".encode()
HEADING = re.compile(r"^[ \t]*#{1,6}[ \t]+Контекст[ \t]+Codex[ \t]*#*[ \t]*\r?$", re.I | re.M)


def rules(original, incoming):
    """Own only our block. Adopt a previous unmarked section only on an exact match."""
    newline = b"\r\n" if b"\r\n" in original else b"\n"
    body = incoming.replace(b"\r\n", b"\n").strip() + b"\n"
    if not body.startswith(TITLE + b"\n") or body.count(TITLE) != 1:
        raise ValueError("Неверный CONTEXT.md")
    checksum = hashlib.sha256(body).hexdigest().encode()
    block = (START + checksum + b" -->\n" + body + END).replace(b"\n", newline)
    headings = HEADING.findall(original.decode("utf-8-sig"))
    if START in original or END in original:
        match = re.search(
            re.escape(START) + rb"([a-f0-9]{64}) -->\r?\n(.*?)" + re.escape(END), original, re.S
        )
        if (
            not match
            or original.count(START) != 1
            or original.count(END) != 1
            or len(headings) != 1
            or hashlib.sha256(match[2].replace(b"\r\n", b"\n")).hexdigest().encode() != match[1]
        ):
            raise ValueError("Проверьте местные изменения в блоке agent-tools.")
        return original[: match.start()] + block + original[match.end() :]
    if headings or TITLE in original:
        plain = body.rstrip().replace(b"\n", newline)
        before, matched, after = original.partition(plain)
        if (
            len(headings) != 1
            or not matched
            or (before and not before.endswith(b"\n"))
            or (after and not after.startswith(newline))
        ):
            raise ValueError("Уже есть отличающийся раздел «Контекст Codex».")
        return before + block + after
    return original + (newline * 2 if original else b"") + block + newline


def run(*args, **kw):
    subprocess.run([sys.executable, "-IB", *args], check=True, **kw)


def build(stage, sources):
    for name, data in sources.items():
        (stage / name).write_bytes(data)
    (stage / PROGRAM).chmod(0o755)
    for folder, pins in PACKAGES.items():
        run(
            "-m",
            "pip",
            "--disable-pip-version-check",
            "install",
            "--no-compile",
            "--only-binary=:all:",
            "--target",
            stage / folder,
            *pins,
        )
    # tiktoken verifies the downloaded vocabulary. The CLI also checks it before use.
    run(
        "-c",
        "import sys; sys.path.insert(0,sys.argv[1]); import tiktoken; "
        "tiktoken.get_encoding('o200k_base')",
        stage / "tokenizer",
        env={**os.environ, "TIKTOKEN_CACHE_DIR": str(stage / "tokenizer/ranks")},
    )


def check(folder, sources):
    if folder.is_symlink() or any(
        (folder / f).is_symlink() or (folder / f).read_bytes() != data
        for f, data in sources.items()
    ):
        raise ValueError(f"Файлы версии изменены: {folder}")
    with tempfile.TemporaryDirectory() as tmp:
        # Do not let an inherited GIT_DIR, index or template redirect the test repository.
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(TMPDIR=tmp, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        for name in ("check_navigation.py", "check_context.py"):
            run(folder / name, cwd=tmp, env=env)


def read(path):
    if path.is_symlink():
        raise ValueError(f"Нельзя заменить ссылку {path}")
    return path.read_bytes() if path.exists() else None


def current(link):
    if link.is_symlink():
        return link.readlink()
    if link.exists():
        raise ValueError(f"Команда уже занята: {link}")
    return None


def active_profile(home):
    override = home / "AGENTS.override.md"
    return override if override.exists() or override.is_symlink() else home / "AGENTS.md"


def install(prefix, home, apply, *, base_profile=None, before_activate=None):
    profile = active_profile(home)
    link = prefix / "bin" / PROGRAM
    base = prefix / "share/myprompts" / PROGRAM
    for folder in (base, link.parent, home):
        if folder.resolve() != folder or folder.is_relative_to(SOURCE):
            raise ValueError(f"Ожидается обычный каталог вне исходников утилиты: {folder}")
    original = read(profile)
    incoming = (SOURCE / "CONTEXT.md").read_bytes()
    contents = original or b""
    if base_profile is not None:
        expected_path, expected_bytes, contents = base_profile
        if profile != expected_path or original != expected_bytes:
            raise ValueError("Профиль изменился после проверки MyPrompts.")
    updated = rules(contents, incoming)
    old = current(link)
    if old is not None:
        previous = Path(os.path.abspath(link.parent / old))
        if link.resolve() != previous:
            raise ValueError(f"Непрямая ссылка: {link}")
        if previous == prefix / "lib" / PROGRAM / PROGRAM:
            if any((previous.parent / f).read_bytes() != (SOURCE / f).read_bytes() for f in CODE):
                raise ValueError("Локальная версия agent-tools отличается. Проверьте вручную.")
        elif not (
            previous.parent.parent == base
            and previous.name == PROGRAM
            and re.fullmatch("[0-9a-f]{64}", previous.parent.name)
        ):
            raise ValueError(f"Чужая ссылка: {link}")
    if re.search(r"\s", sys.executable):
        raise ValueError("Выберите интерпретатор Python без пробелов в пути.")
    sources = {
        f: (SOURCE / f).read_bytes() for f in (*CODE, "README.md", "CONTEXT.md", "install.py")
    }
    sources["CONTEXT.md"] = incoming
    sources[PROGRAM] = (
        b"#!" + os.fsencode(sys.executable) + b" -I\n" + sources[PROGRAM].split(b"\n", 1)[1]
    )
    version = hashlib.sha256(repr((PACKAGES, sys.version)).encode())
    for name, data in sources.items():
        version.update(name.encode() + b"\0" + data + b"\0")
    release = base / version.hexdigest()
    target = release / PROGRAM
    print(f"{link} → {target}", flush=True)
    print(f"{profile} — " + ("обновить" if updated != original else "без изменений"), flush=True)
    if not apply:
        print("Без записи и сети. Установка и проверка — с --apply.")
        return
    base.mkdir(parents=True, exist_ok=True)
    if release.exists():
        check(release, sources)
    else:
        with tempfile.TemporaryDirectory(dir=base) as tmp:
            stage = Path(tmp) / "build"
            stage.mkdir()
            build(stage, sources)
            check(stage, sources)
            stage.rename(release)

    def ensure_unchanged():
        if active_profile(home) != profile or current(link) != old or read(profile) != original:
            raise ValueError("Профиль или команда изменились во время установки.")

    if before_activate is not None:
        ensure_unchanged()
        before_activate()
    if old == target and updated == original:
        ensure_unchanged()
        print("Уже установлено.")
        return
    link.parent.mkdir(parents=True, exist_ok=True)
    home.mkdir(parents=True, exist_ok=True)
    with (
        tempfile.TemporaryDirectory(dir=link.parent) as tmp,
        tempfile.TemporaryDirectory(dir=home) as conf,
    ):
        pending = Path(tmp) / PROGRAM
        pending.symlink_to(target)
        staged = Path(conf) / profile.name
        staged.write_bytes(updated)
        staged.chmod(profile.stat().st_mode & 0o777 if original is not None else 0o600)
        ensure_unchanged()
        pending.replace(link)
        try:
            if updated != original:
                staged.replace(profile)
        except BaseException:
            if old is None:
                link.unlink()
            else:
                pending.symlink_to(old)
                pending.replace(link)
            raise
    print("Установлены agent-tools и правила. Проверьте PATH и откройте новый чат.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--prefix", type=Path, default="~/.local")
    parser.add_argument("--codex-home", type=Path, default=os.getenv("CODEX_HOME") or "~/.codex")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        install(
            args.prefix.expanduser().absolute(), args.codex_home.expanduser().absolute(), args.apply
        )
    except (ValueError, OSError, subprocess.CalledProcessError) as err:
        sys.exit(f"Установка остановлена. {err}")
