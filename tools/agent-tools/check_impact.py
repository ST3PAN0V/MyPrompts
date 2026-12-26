"""Black-box checks in a disposable repository. No project modules or real runners."""

import os
import subprocess as sp
import tempfile
from pathlib import Path

exe = Path(__file__).with_name("agent-tools").resolve()


def cli(*args, code=0, cwd=None):
    r = sp.run([exe, "--full", *args], cwd=cwd, text=True, capture_output=True, timeout=15)
    assert r.returncode == code, (args, r.returncode, r.stdout[-400:], r.stderr[-400:])
    return r.stdout + r.stderr


def save(name, text):
    path = Path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def git(*args):
    sp.check_call(
        [
            "git",
            "-c",
            "user.name=QA",
            "-c",
            "user.email=qa@example.invalid",
            "-c",
            "commit.gpgsign=false",
            *args,
        ]
    )


with tempfile.TemporaryDirectory() as work:
    os.chdir(work)
    git("init", "-qb", "main")
    save(
        "pyproject.toml",
        """
[tool.pytest.ini_options]
testpaths = ["tests"]
addopts = "--ignore=tests/test_real.py --ignore-glob tests/test_live_*.py"
[tool.agent-tools.related]
"tests/test_view.py" = ["web/page.*"]
""",
    )
    save("core/rates.py", "def convert(x): return x\n")
    save("core/cart.py", "from .rates import convert as price\nimport checkout\n")
    save("checkout.py", "import core.cart\n")
    save("tests/test_total.py", "from checkout import total\n")
    save("tests/test_real.py", "import checkout\n")
    save("tests/test_live_shop.py", "import checkout\n")
    save("other/test_external.py", "import checkout\n")
    save("tests/test_view.py", "pass\n")
    save("tests/test_other.py", "pass\n")
    save("web/page.mjs", 'export {render} from "./ui.js";\n')
    save("web/ui.js", 'const icon = require("./icon"); export function render() {}\n')
    save("web/icon.cjs", "module.exports = 1;\n")
    save(".gitignore", ".venv/\nignored.py\n")
    git("add", ".")
    git("commit", "-qm", "base")
    save("ignored.py", "this is not python")
    save(".venv/bin/python", "#!/bin/sh\nprintf '%s\\n' \"$@\" >> ran\nexit 7\n")
    Path(".venv/bin/python").chmod(0o755)
    info = cli("map", "--related", "core/rates.py:convert")
    assert "core/cart.py" in info and "convert" in info and "test_total.py" in info, info
    cli("test", "--affected", code=5)
    assert not Path("ran").exists()
    save("core/rates.py", "def convert(x): return x * 2\n")
    git("add", "core")
    Path("web/icon.cjs").unlink()
    save("tests/test_new file.py", "pass\n")
    save("tests/test_live_new.py", "pass\n")
    Path("tests/test_link.py").symlink_to("../ignored.py")
    info = cli("impact", cwd="core")
    for term in (
        "core/rates.py",
        "web/icon.cjs",
        "tests/test_total.py",
        "tests/test_view.py",
        "tests/test_new file.py",
    ):
        assert term in info, (term, info)
    preview = cli("test", "--affected", "--dry-run")
    assert not Path("ran").exists() and "test_total.py" in preview
    cli("test", "--affected", "--save", "test.log", code=7)
    actual = Path("ran").read_text().splitlines()
    assert [a for a in actual if a.endswith(".py")] == [
        "tests/test_new file.py",
        "tests/test_total.py",
        "tests/test_view.py",
    ], actual
    assert Path("test.log").exists()
    cli("test", "--affected", "tests/test_real.py", code=5)
    save("tests/conftest.py", "import core.rates\n")
    assert "tests/test_other.py" in cli("test", "--affected", "--dry-run", "tests/conftest.py")
    # Explicit pytest paths must not bypass exclusions when editing the configuration.
    cfg = Path("pyproject.toml")
    before = cfg.read_text()
    save(cfg, before.replace("--ignore=tests/test_real.py", "tests/test_real.py"))
    cli("test", "--affected", "core/rates.py", code=2)
    assert actual == Path("ran").read_text().splitlines()
    cfg.unlink()
    cli("test", "--affected", "tests/test_real.py", code=2)
    save(cfg, before.replace("--ignore-glob tests/", "--ignore-glob ./tests/"))
    cli("test", "--affected", "tests/test_live_shop.py", code=5)
    save(cfg, before.replace("--ignore=tests/test_real.py", ""))
    cli("test", "--affected", "tests/test_real.py", code=5)
    save(cfg, before)
    save("cases/data.json", "{}")
    save("tests/test_case.py", 'import json\ndata = "cases/data.json"\n')
    assert "test_case.py" in cli("test", "--affected", "--dry-run", "cases/data.json")
    assert "core/rates.py" in cli("map", "--related", "convert")
    Path("tests").rename("private")
    Path("tests").symlink_to("private", target_is_directory=True)
    save(".gitignore", ".venv/\nignored.py\nprivate/\n")
    save(cfg, before.split("[tool.agent-tools.related]")[0])
    cli("test", "--affected", "core/rates.py", code=5)
    Path("tests").unlink()
    Path("private").rename("tests")
    save(cfg, before)
    save("services/a/tests/test_widget.py", "import checkout\n")
    save(cfg, before.replace('["tests"]', '["tests", "services/*/tests"]'))
    git("add", "pyproject.toml", "services")
    git("commit", "-qm", "extend suite")
    assert "test_widget.py" in cli("test", "--affected", "--dry-run", "core/rates.py")
    save("tests/__init__.py", "")
    save("tests/test_raw_[id].py", "pass")
    save(cfg, before.replace("--ignore=tests/test_real.py", "--ignore=tests/test_raw_[id].py"))
    affected = cli("test", "--affected", "--dry-run", "tests/__init__.py")
    assert "test_total.py" in affected and "test_raw_[id].py" not in affected
    cli("test", "--affected", "tests/test_raw_[id].py", code=5)
    for file, section in (("setup.cfg", "tool:pytest"), ("tox.ini", "pytest")):
        save(file, f"[{section}]\naddopts = --ignore=tests/test_total.py\n")
        cli("test", "--affected", "tests/test_total.py", code=2)
        Path(file).unlink()
    save(cfg, '[tool.pytest]\naddopts = ["--ignore=tests/test_total.py"]\n')
    cli("test", "--affected", "tests/test_total.py", code=5)
    save(cfg, before)
    save("web/broken.js", "function (")
    cli("test", "--affected", code=2)
    assert actual == Path("ran").read_text().splitlines()
    print("impact: cycles, Git changes, JS, pytest scope, dry run and exit status OK")
