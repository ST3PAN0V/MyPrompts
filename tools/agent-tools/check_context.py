"""Offline regression check of context budgets and handoffs, using synthetic data only."""

import os
import stat
import subprocess as sp
import sys
import tempfile
from pathlib import Path

here = Path(__file__).resolve().parent
tool = here / "agent-tools"
sys.path.insert(0, str(here))
from context_output import encoder  # noqa: E402

enc = encoder()


def cli(*args, code=0, chat="one", cwd=None, limit=1000, env=None):
    child = dict(os.environ, TMPDIR=str(root), CODEX_THREAD_ID=chat, CODEX_SESSION_ID="")
    if env:
        child.update(env)
    result = sp.run([tool, *args], cwd=cwd or work, env=child, capture_output=True, timeout=20)
    text = (result.stdout + result.stderr).decode()
    assert result.returncode == code, (result.returncode, text[:120])
    if limit:
        assert len(enc.encode_ordinary(text)) <= limit, (args[:2], len(text))
    return text


with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    work = root / "work"
    work.mkdir()
    source = work / "sample.py"
    body = "def price(a):\n    return a + 1\n"
    source.write_text(body)
    assert cli("read", source, "price") == body
    assert "без изменений" in cli("read", source, "price")
    assert cli("read", source, "price", chat="two") == body
    for _ in range(2):
        assert cli("read", source, "price", chat="") == body
    assert cli("read", "--no-memory", source, "price") == body
    assert cli("read", source, "price", "--full") == body
    new = body.replace("+ 1", "+ 2")
    source.write_text(new)
    patch = cli("read", source, "price")
    assert "-    return a + 1" in patch and "+    return a + 2" in patch
    cli("forget", source)
    assert cli("read", source, "price") == new
    assert "+    return a + 2" in cli("read", source, "price", chat="two")
    other = root / "second"
    other.mkdir()
    (other / source.name).write_text(new)
    assert cli("read", source.name, "price", cwd=other) == new
    shared = other / "shared.py"
    shared.symlink_to(source)
    assert cli("read", shared, "price", cwd=other) == new
    cli("forget", cwd=other)
    assert "без изменений" in cli("read", source, "price")
    clip = work / "eof.txt"
    clip.write_text("1\n2\n3\n")
    cli("read", clip, "--lines", "1:3")
    clip.write_text("1\n2\n")
    assert "-3: 3" in cli("read", clip, "--lines", "1:4")
    clip.write_text("1\n2\n3\n")
    assert "+3: 3" in cli("read", clip, "--lines", "1:3")
    cli("read", clip, "--find", "3")
    clip.write_text("1\n2\n")
    cli("read", clip, "--find", "3", code=1)
    clip.write_text("1\n2\n3\n")
    assert "3: 3" in cli("read", clip, "--find", "3")
    secret = root / "config.json"
    secret.write_text('{"token":"synthetic-only"}')
    cli("read", secret, "--lines", "1:1")
    assert not any(
        b"synthetic-only" in f.read_bytes() for f in root.glob("codex-agent-tools-*/*.json")
    )
    cli("read", source, "--lines", "1:2")
    assert "без изменений" in cli("read", source, "--lines", "2:2")
    source.write_text(body)
    assert "+2:     return a + 1" in cli("read", source, "--lines", "1:2")
    source.write_text(new)
    assert "+2:     return a + 2" in cli("read", source, "--lines", "2:2")
    cli("read", source)
    source.write_text(body)
    assert "содержимое файла изменилось" in cli("read", source)
    for cache in root.glob("codex-agent-tools-*/*.json"):
        assert stat.S_IMODE(cache.stat().st_mode) == 0o600
        assert stat.S_IMODE(cache.parent.stat().st_mode) == 0o700
    print("read: isolation, opt-out, overlapping ranges, reverts, outline, full and forget OK")

    large = "def batch():\n" + "".join(f"    queue('вывод {n} € 🚀')\n" for n in range(330))
    source.write_text(large)
    for _ in range(2):
        clipped = cli("read", source, "batch")
        assert "Сокращено" in clipped and "вывод 329" in clipped and "вывод 170" not in clipped
    assert "Сокращено" in cli("--tokens", "1500", "read", source, "batch", limit=1500)
    assert cli("--full", "read", source, "batch", limit=None) == large
    assert "без изменений" in cli("read", source, "batch")
    source.write_text(large.replace("вывод 170", "НОВОЕ 170"))
    patch = cli("read", source, "batch")
    assert "+    queue('НОВОЕ 170" in patch and "вывод 329" not in patch
    bindir = root / "bin"
    bindir.mkdir()
    git = bindir / "git"
    git.write_text("#!/bin/sh\nseq 5000 >&2\nexit 5\n")
    git.chmod(0o700)
    assert "Сокращено" in cli(
        "--tokens", "128", "diff", env={"PATH": str(bindir) + ":/usr/bin"}, limit=128, code=5
    )
    print("budget: cap, expansion, hidden middle retained as unread, git stderr OK")

    log = root / "events.log"
    log.write_text("INFO start\n" * 500 + "ERROR HTTP 503 slow\n")
    assert "503×1@L501" in cli("monitor", log, limit=400)
    assert "Новых записей нет" in cli("monitor", log)
    for cache in root.glob("codex-agent-tools-*/*-monitor.json"):
        cache.write_text('{"cursor":null}')
    assert "503×1@L501" in cli("monitor", log, limit=400)
    with log.open("a") as f:
        f.write("WARN retry\nERROR HTTP 429 busy")
    added = cli("--full", "monitor", log)
    assert "L502" in added and "L503" in added and "503 slow" not in added
    assert "Новых записей нет" in cli("monitor", log)
    with log.open("a") as f:
        f.write(" again\n")
    assert "busy again" in cli("monitor", log)
    log.rename(root / "previous")
    log.write_text("CRITICAL rotated\n")
    assert "rotated" in cli("monitor", log)
    log.write_text("INFO ok\n")
    assert "перезаписан" in cli("monitor", log)
    with log.open("a") as f:
        f.write(
            "".join(f"ERROR HTTP 50{n % 10} fault {n} " + "extra " * 50 + "\n" for n in range(1000))
        )
    added = cli("monitor", log, limit=400)
    assert "ERROR×1000" in added and "Сокращено" in added
    log.write_text("ERROR number 1\n" + "INFO ok\n" * 900)
    cli("monitor", log, limit=400)
    log.write_text("ERROR number 2\n" + "INFO ok\n" * 900 + "INFO done\n")
    assert "number 2" in cli("monitor", log, limit=400)
    print("monitor: append, partial record, rotation, truncation and 400 tokens OK")

    command = [
        sys.executable,
        "-c",
        'import sys;open("counter","a").write("1");print(sys.argv[1:]);print("1 failed in 0.1s");print("WARN line\\n"*3000);print("2 passed in 0.1s");sys.exit(23)',
        "--tokens",
        "128",
        "--full",
        "--no-memory",
    ]
    for op in ("test", "run"):
        summary = cli(op, "--", *command, code=23)
        saved = Path(summary.splitlines()[0].split("=", 1)[1])
        assert "exit=23" in summary and stat.S_IMODE(saved.stat().st_mode) == 0o600
        assert saved.read_text().count("WARN line") == 3000
        assert "['--tokens', '128', '--full', '--no-memory']" in saved.read_text()
        cli(op, "--save", saved, "--", *command, code=1)
    assert (work / "counter").read_text() == "11"
    long_path = work / ("x9w3" * 58)
    small = cli(
        "--tokens",
        "128",
        "run",
        "--save",
        long_path,
        "--",
        sys.executable,
        "-c",
        'print("hi " * 9000)',
        limit=128,
    )
    assert "--save" in small and "exit=0" in small and long_path.stat().st_size == 27001
    multi = cli(
        "test", "--", sys.executable, "-c", 'print("1 failed in 0.1s");print("2 passed in 0.1s")'
    )
    assert "ВНИМАНИЕ" in multi and "1 failed" in multi and "2 passed" in multi
    sp.run(["git", "init", "-qb", "main"], cwd=work, check=True)
    handoff = cli("handoff", "--goal", "review", "--next", "verify")
    assert "main" in handoff and "sample.py" in handoff and "verify" in handoff
    print("run/test: exactly once, exit, log, child flags, mixed status and handoff OK")
