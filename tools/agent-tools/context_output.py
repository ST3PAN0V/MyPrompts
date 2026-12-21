"""Bound the text shown to Codex. Commands run once; raw test logs are independent."""

import contextlib
import difflib
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from functools import lru_cache
from pathlib import Path

DEFAULT = 1000
MONITOR = 400
MAX_RECORD = 256 * 1024
DAY = 86400


@lru_cache(maxsize=1)
def encoder():
    # Offline, private wheel and vocabulary, with no change to subprocess environments.
    package = Path(__file__).resolve().parent / "tokenizer"
    ranks = package / "ranks"
    data = ranks / "fb374d419588a4632f3f557e76b4b70aebbca790"
    expected = "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d"
    if not data.exists() or hashlib.sha256(data.read_bytes()).hexdigest() != expected:
        raise ValueError("Нет проверенного словаря o200k_base")
    sys.path.insert(0, str(package))
    import tiktoken

    old = os.environ.get("TIKTOKEN_CACHE_DIR")
    os.environ["TIKTOKEN_CACHE_DIR"] = str(ranks)
    try:
        return tiktoken.get_encoding("o200k_base")
    finally:
        if old is None:
            del os.environ["TIKTOKEN_CACHE_DIR"]
        else:
            os.environ["TIKTOKEN_CACHE_DIR"] = old


def preview(stream, budget, hint):
    """Return original bytes when they fit. Keep both ends and a visible omission."""
    size = stream.seek(0, os.SEEK_END)
    stream.seek(0)
    if size <= budget:
        return stream.read(), False
    window = max(16384, budget * 12)
    head = stream.read(window)
    try:
        enc = encoder()
    except (ImportError, ValueError, OSError):
        # A byte is a conservative upper bound for ordinary BPE tokens.
        note = b"\n[byte limit: tokenizer unavailable; use --full]\n"
        return head[: budget - len(note)].decode(errors="ignore").encode() + note, True
    tokens = enc.encode_ordinary(head.decode(errors="replace"))
    if size > window and (size < 2 * window or len(tokens) <= budget) and size <= budget * 128:
        head += stream.read()
        tokens = enc.encode_ordinary(head.decode(errors="replace"))
    if size == len(head):
        if len(tokens) <= budget:
            return head, False
        tail = tokens
    else:
        stream.seek(-window, os.SEEK_END)
        tail = enc.encode_ordinary(stream.read().decode(errors="replace"))
    note = f"\n… Сокращено, лимит {budget} токенов. {hint} …\n"
    space = budget - len(enc.encode_ordinary(note)) - 4
    while space >= 2:
        n = space * 2 // 3
        start = enc.decode(tokens[:n], errors="ignore")
        end = enc.decode(tail[-(space - n) :], errors="ignore")
        if start.rfind("\n") >= len(start) // 2:
            start = start.rsplit("\n", 1)[0]
        if 0 <= end.find("\n") < len(end) // 2:
            end = end.split("\n", 1)[1]
        text = start + note + end
        if len(enc.encode_ordinary(text)) <= budget:
            return text.encode(), True
        space -= 8
    return note.encode(), True


def digest(value):
    return hashlib.sha256(os.fsencode(value)).hexdigest()


def cache_dir():
    # One private directory per Unix user. Only our own records expire.
    folder = Path(tempfile.gettempdir()) / f"codex-agent-tools-{os.getuid()}"
    folder.mkdir(mode=0o700, exist_ok=True)
    st = folder.lstat()
    if folder.is_symlink() or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise OSError("Небезопасный каталог временных данных")
    for record in folder.glob("*.json"):
        if re.fullmatch(r"[a-f0-9]{64}-[a-f0-9]{64}-(read|monitor)\.json", record.name):
            with contextlib.suppress(OSError):
                if record.lstat().st_mtime < time.time() - DAY:
                    record.unlink()
    return folder


def session():
    value = os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_SESSION_ID")
    if not value:
        return None
    cwd = Path.cwd()
    project = next(
        (p for p in (cwd, *cwd.parents) if (p / ".git").is_file() or (p / ".git/HEAD").is_file()),
        cwd,
    )
    return digest(f"{value}\0{project}")


def forget(path):
    if not session():
        raise ValueError("Нет идентификатора чата.")
    key = digest(path.resolve()) if path else "*"
    for record in cache_dir().glob(f"{session()}-{key}-*.json"):
        if record.name.endswith(("-read.json", "-monitor.json")):
            record.unlink()
    print("Память чтений и наблюдения очищена для этого проекта и чата.")


def rememberable(path):
    name = path.name.lower()
    if {".ssh", ".aws", ".gnupg", ".kube", ".git"}.intersection(path.parts):
        return False
    return (
        name not in ("auth.json", ".netrc", ".npmrc")
        and path.suffix.lower()
        not in {".pem", ".key", ".session", ".log", ".sqlite3", ".db", ".p12"}
        and not name.startswith((".env", "id_rsa", "id_ed25519"))
        and not any(
            x in name
            for x in ("secret", "credential", "password", ".env", "access.local", "constants.py")
        )
    )


def valid_memory(obj, mode):
    if not isinstance(obj, dict):
        return False
    if mode == "monitor":
        cur = obj.get("cursor")
        return (
            isinstance(cur, dict)
            and all(
                type(cur.get(k)) is int and cur[k] >= 0
                for k in ("dev", "ino", "end", "mtime", "offset", "lines")
            )
            and cur["offset"] <= cur["end"]
            and isinstance(cur.get("tail"), str)
        )
    for entry in obj.values():
        if not isinstance(entry, dict) or not isinstance(entry.get("text"), str):
            return False
        span = entry.get("span")
        if span is not None and not (
            isinstance(span, list)
            and len(span) == 2
            and all(type(n) is int for n in span)
            and 1 <= span[0] <= span[1]
        ):
            return False
    return True


class Memory:
    """One view per selector. Never acknowledge a shortened code fragment as seen."""

    def __init__(self, path, mode, disabled=False):
        self.path = None
        self.data = {}
        self.pending = None
        if disabled or not session():
            return
        try:
            path = path.resolve()
            if mode == "read" and not rememberable(path):
                return
            self.path = cache_dir() / f"{session()}-{digest(path)}-{mode}.json"
            if (
                self.path.is_file()
                and not self.path.is_symlink()
                and self.path.stat().st_size <= MAX_RECORD
            ):
                obj = json.loads(self.path.read_text())
                if valid_memory(obj, mode):
                    self.data = obj
        except (OSError, ValueError, RecursionError):
            self.data = {}

    def save(self):
        if not self.path or self.pending is None:
            return
        try:
            key, value = self.pending
            self.data.pop(key, None)
            self.data[key] = value
            while self.data:
                buf = json.dumps(self.data, ensure_ascii=False).encode()
                if len(buf) <= MAX_RECORD:
                    break
                del self.data[next(iter(self.data))]
            if not self.data:
                self.path.unlink(missing_ok=True)
                return
            with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as out:
                out.write(buf)
            os.replace(out.name, self.path)
        except (OSError, ValueError):
            pass

    def invalidate(self):
        if self.path:
            with contextlib.suppress(OSError):
                self.path.unlink(missing_ok=True)

    def fragment(self, raw, selector, full, span=None, source_digest=None, location=None):
        if not self.path:
            return raw
        try:
            current = raw.decode()
        except UnicodeDecodeError:
            self.invalidate()
            return raw
        key = digest(selector)
        old = self.data.get(key)
        if re.search(
            r"(?i)пароль|password|BEGIN [^\n]*PRIVATE KEY|(?:api[_-]?key|token|secret|authorization|access[_-]?key)[\x22\x27]?\s*[:=]",
            current,
        ):
            self.invalidate()
            return raw
        if span:
            # Merge the latest visible version of each numbered line. A range
            # extending past EOF also tells us which lines have disappeared.
            start, end = span
            previous = {}
            for entry in self.data.values():
                if not entry.get("span"):
                    continue
                first, last = entry["span"]
                if first > end or last < start:
                    continue
                for n in list(previous):
                    if first <= n <= last:
                        del previous[n]
                for n, line in enumerate(entry["text"].split("\n")[:-1], first):
                    if start <= n <= end:
                        previous[n] = line + "\n"
            old = {"text": "".join(previous[n] for n in sorted(previous))} if previous else None
        self.pending = (key, dict(text=current, span=span, source=source_digest))
        if full or old is None:
            return raw
        if old["text"] == current:
            if source_digest and old.get("source") != source_digest:
                return "Структура прежняя, содержимое файла изменилось. Проверьте код.\n".encode()
            pos = f" L{location[0]}–{location[1]}." if location else ""
            return f"Уже показано. Фрагмент без изменений.{pos} Повторить с --full.\n".encode()

        # Split only on physical line endings; keep the distinction at EOF.
        def lines(s):
            return [x.decode() for x in s.encode().splitlines(keepends=True)]

        previous = lines(old["text"])
        updated = lines(current)
        if max(len(previous), len(updated)) > 5000:
            return raw
        patch = difflib.unified_diff(previous, updated, "previous", "current", n=2)
        return "".join(
            x if x.endswith("\n") else x + "\n\\ No newline at end of file\n" for x in patch
        ).encode()


def follow(stream, memory):
    """Observe an append-only file, including the last line if still being written."""
    st = os.fstat(stream.fileno())
    end = st.st_size
    old = memory.data.get("cursor", {})
    pos = old.get("end", 0)

    def anchor(size):
        stream.seek(0)
        check = hashlib.sha256(stream.read(min(size, 4096)))
        if size > 4096:
            stream.seek(max(4096, size - 4096))
            check.update(stream.read(size - stream.tell()))
        return check.hexdigest()

    same = (
        old
        and old["dev"] == st.st_dev
        and old["ino"] == st.st_ino
        and pos <= end
        and anchor(pos) == old["tail"]
        and (pos != end or old["mtime"] == st.st_mtime_ns)
    )
    if same and pos == end:
        print("Новых записей нет.")
        return
    if not memory.path:
        print("Позиция не сохраняется. Читаю с начала.")
    elif old and not same:
        print("Журнал заменён или перезаписан. Читаю с начала.")
    offset = old["offset"] if same else 0
    n = old["lines"] if same else 0
    print(f"С L{n + 1}.", flush=True)
    stream.seek(offset)
    while stream.tell() < end:
        line = stream.readline(end - stream.tell())
        if not line:
            print("Файл изменился во время чтения. Позиция не обновлена.")
            return
        yield n + 1, line.decode(errors="replace")
        if line.endswith(b"\n"):
            n += 1
            offset = stream.tell()
    memory.pending = (
        "cursor",
        dict(
            dev=st.st_dev,
            ino=st.st_ino,
            end=end,
            mtime=st.st_mtime_ns,
            lines=n,
            offset=offset,
            tail=anchor(end),
        ),
    )


def handoff(args):
    def git(*params):
        return subprocess.run(
            ["git", "--no-optional-locks", *params], capture_output=True, text=True
        )

    root = git("rev-parse", "--show-toplevel")
    print("Каталог", root.stdout.strip() if not root.returncode else Path.cwd())
    if not root.returncode:
        rev = git("rev-parse", "--verify", "HEAD")
        branch = git("branch", "--show-current")
        status = git("status", "--porcelain", "--untracked-files=normal")
        print("Git", branch.stdout.strip() or "detached", rev.stdout.strip() or "без коммита")
        if status.returncode:
            print("Состояние Git не проверено.")
        else:
            paths = status.stdout.splitlines()
            print("Строк в git status", len(paths))
            for line in paths[:10]:
                print(line)
            if len(paths) > 10:
                print("Полный список в git status --short.")
    print("Цель —", args.goal)
    print("Готово —", args.done or "не указано")
    print("Проверки —", args.checks or "не указаны")
    print("Ограничения и риски —", args.risk or "уточнить перед продолжением")
    print("Дальше —", args.next)


def options(argv):
    from types import SimpleNamespace

    view = SimpleNamespace(
        full=False,
        no_memory=False,
        tokens=None,
        read_args=None,
        monitor=None,
        outline_hash=None,
        location=None,
    )
    # A child command's arguments (after --) are never interpreted here.
    argv = argv.copy()
    i = 0
    while i < len(argv) and argv[i] != "--":
        arg = argv[i]
        if arg == "--full":
            view.full = True
            argv.pop(i)
        elif arg == "--no-memory":
            view.no_memory = True
            argv.pop(i)
        elif arg == "--tokens":
            if i + 1 >= len(argv) or not argv[i + 1].isdigit() or int(argv[i + 1]) < 128:
                raise ValueError("--tokens требует число от 128.")
            view.tokens = int(argv[i + 1])
            del argv[i : i + 2]
        elif arg in ("--find", "--save", "--goal", "--done", "--checks", "--risk", "--next"):
            i += 2
        else:
            i += 1
    if view.full and argv[:1] == ["diff"] and argv[1:2] != ["--symbols"]:
        argv.insert(1, "--full")
    return view, argv


def announce_log(view, path, custom=False):
    """Make logs available while the child runs, even under a small output budget."""
    line = f"log={path}\n"
    if not view.full:
        cost = len(line.encode())
        if cost > view.remaining - 64:
            try:
                cost = len(encoder().encode_ordinary(line))
            except (ImportError, ValueError, OSError):
                pass
        if cost > view.remaining - 64:
            line = "log=файл из --save\n" if custom else f"log=$TMPDIR/{Path(path).name}\n"
            cost = len(line.encode())
        view.remaining -= cost + 1
    print(line, file=view.output, end="", flush=True)


def invoke(main, argv):
    view, argv = options(argv)
    op = argv[0] if argv else ""
    budget = view.tokens or (MONITOR if op == "monitor" else DEFAULT)
    view.output, view.remaining = sys.stdout, budget
    if view.full and op not in ("read", "monitor"):
        return main(argv, view)
    # Use a real descriptor for Git, but don't modify the child test command.
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as out:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                rc = main(argv, view)
            except SystemExit as exc:
                rc = exc.code
            except subprocess.CalledProcessError as exc:
                rc = exc.returncode
            except (OSError, SyntaxError, ValueError) as err:
                print(err)
                rc = 1
        out.flush()
        data = out.buffer
        size = data.seek(0, os.SEEK_END)
        memory = view.monitor
        if view.read_args:
            a = view.read_args
            memory = Memory(a.file, "read", view.no_memory)
            if rc or size > MAX_RECORD:
                memory.invalidate()
            else:
                selector = json.dumps([a.lines, a.find, a.symbol])
                span = list(map(int, a.lines.split(":"))) if a.lines else None
                data.seek(0)
                shown = memory.fragment(
                    data.read(), selector, view.full, span, view.outline_hash, view.location
                )
                data.seek(0)
                data.truncate()
                data.write(shown)
        if view.full:
            data.seek(0)
            sys.stdout.buffer.write(data.read())
            clipped = False
        else:
            hint = {
                "run": "Детали в log=, не повторяйте команду.",
                "test": "Детали в log=, проверьте все этапы.",
                "monitor": "См. --full read FILE --lines A:B.",
                "logs": "Сверьте исходный журнал.",
            }.get(op, "Уточните запрос или используйте --full.")
            result, clipped = preview(data, view.remaining, hint)
            sys.stdout.buffer.write(result)
        sys.stdout.buffer.flush()
        if memory and (not clipped or view.monitor):
            memory.save()
        return rc
