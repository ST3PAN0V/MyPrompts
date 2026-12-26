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
    "impact.py",
    "check_impact.py",
    "javascript.py",
    "check_context.py",
    "check_navigation.py",
)
PACKAGES = {
    "lib": ("tree-sitter==0.26.1", "tree-sitter-javascript==0.25.0", "tomli==2.5.0"),
    "tokenizer": ("tiktoken==0.14.0", "regex==2026.9.29"),
}
START = b"<!-- agent-tools sha256="
END = b"<!-- /agent-tools -->"
TITLE = "## Контекст Codex".encode()
HEADING = re.compile(r"^[ \t]*#{1,6}[ \t]+Контекст[ \t]+Codex[ \t]*#*[ \t]*\r?$", re.I | re.M)


def has_block(data):
    return START in data or END in data


def rules(original, incoming):
    """Own only our block. Adopt a previous unmarked section only on an exact match."""
    newline = b"\r\n" if b"\r\n" in original else b"\n"
    body = incoming.replace(b"\r\n", b"\n").strip() + b"\n"
    if not body.startswith(TITLE + b"\n") or body.count(TITLE) != 1:
        raise ValueError("Неверный CONTEXT.md")
    checksum = hashlib.sha256(body).hexdigest().encode()
    block = (START + checksum + b" -->\n" + body + END).replace(b"\n", newline)
    headings = HEADING.findall(original.decode("utf-8-sig"))
    if has_block(original):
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
        env.pop("PYTEST_ADDOPTS", None)
        env.update(TMPDIR=tmp, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        for name in ("check_navigation.py", "check_context.py", "check_impact.py"):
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


def replace(path, before, after, staging):
    # При прерывании временный файл останется вне каталогов навыков.
    stream = tempfile.NamedTemporaryFile(dir=staging, delete=False)
    tmp = Path(stream.name)
    try:
        with stream:
            stream.write(after)
        if path.resolve() != path or read(path) != before:
            raise ValueError(f"Путь изменился во время обновления: {path}")
        path.parent.mkdir(parents=True, exist_ok=True)
        if before is not None:
            tmp.chmod(path.stat().st_mode & 0o777)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def prepare_command(prefix, incoming, apply):
    link = prefix / "bin" / PROGRAM
    base = prefix / "share/myprompts" / PROGRAM
    for folder in (base, link.parent):
        if folder.resolve() != folder or folder.is_relative_to(SOURCE):
            raise ValueError(f"Ожидается обычный каталог вне исходников утилиты: {folder}")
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
    if not apply:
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
    return link, old, target


class Profile:
    """One snapshot and one activation for standalone and combined installs."""

    def __init__(self, home):
        self.home = home
        self.path = active_profile(home)
        if self.path.resolve() != self.path or home.is_relative_to(SOURCE):
            raise ValueError(f"Нужен обычный путь к профилю вне исходников: {self.path}")
        self.before = read(self.path)
        self.contents = self.before or b""
        self.command = None

    def prepare(self, prefix, apply):
        if prefix is not None:
            incoming = (SOURCE / "CONTEXT.md").read_bytes()
            self.contents = rules(self.contents, incoming)
            self.command = prepare_command(prefix, incoming, apply)
        print(f"{self.path} — " + ("обновить" if self.contents != self.before else "без изменений"))
        if not apply:
            print("Без записи и сети. Установка и проверка — с --apply.")

    def _verify_profile(self):
        if active_profile(self.home) != self.path or read(self.path) != self.before:
            raise ValueError("Правила изменились во время установки.")

    def verify(self):
        self._verify_profile()
        if self.command:
            link, old, _ = self.command
            if current(link) != old:
                raise ValueError("Команда или её настройки изменились во время установки.")

    def _write(self):
        self._verify_profile()
        if self.contents != self.before:
            self.home.mkdir(parents=True, exist_ok=True)
            replace(self.path, self.before, self.contents, self.home)

    def activate(self):
        if not self.command:
            return self._write()
        link, old, target = self.command
        if old == target:
            self.verify()
            return self._write()
        link.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=link.parent) as tmp:
            pending = Path(tmp) / PROGRAM
            pending.symlink_to(target)
            self.verify()
            pending.replace(link)
            try:
                self._write()
            except BaseException:
                if current(link) == target:
                    if old is None:
                        link.unlink()
                    else:
                        pending.symlink_to(old)
                        pending.replace(link)
                raise


def install(prefix, home, apply):
    profile = Profile(home)
    profile.prepare(prefix, apply)
    if apply:
        profile.activate()
        print("agent-tools проверен. Проверьте PATH и откройте новый чат.")


def parser(description):
    def path(value):
        return Path(value).expanduser().absolute()

    cli = argparse.ArgumentParser(description=description, allow_abbrev=False)
    cli.add_argument("--prefix", type=path, default="~/.local", help="префикс agent-tools")
    cli.add_argument("--codex-home", type=path, default=os.getenv("CODEX_HOME") or "~/.codex")
    cli.add_argument("--apply", action="store_true", help="записать изменения")
    return cli


if __name__ == "__main__":
    args = parser(__doc__).parse_args()
    try:
        install(args.prefix, args.codex_home, args.apply)
    except (ValueError, OSError, subprocess.CalledProcessError) as err:
        sys.exit(f"Установка остановлена. {err}")
