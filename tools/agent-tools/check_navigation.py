"""Offline acceptance of the global navigation command on a throwaway Git project."""

import os
import subprocess as sp
import tempfile
from pathlib import Path

exe = Path(__file__).resolve().with_name("agent-tools")
with tempfile.TemporaryDirectory() as d:
    root = Path(d)
    os.chdir(root)

    def save(name, data):
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(data)

    def cli(*args, code=0, cwd=root):
        r = sp.run([exe, *args], text=True, cwd=cwd, stdout=sp.PIPE, stderr=sp.PIPE, timeout=12)
        assert r.returncode == code, (args, r.returncode, r.stdout[-180:], r.stderr[-280:])
        return r.stdout + r.stderr

    def git(*args):
        return sp.check_output(
            [
                "git",
                "-c",
                "user.name=QA",
                "-c",
                "user.email=qa@example.invalid",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            text=True,
        )

    def contains(data, *parts):
        assert all(t in data for t in parts), ([t for t in parts if t not in data], data[:500])

    git("init", "-qb", "main")
    save("helpers.py", "def service(): return 42\n")
    save("alt.py", "def other(): return 43\n")
    save(
        "work.py",
        """from helpers import service as process
import alt as second
class A:
    @decorate(param=True)
    async def perform(self, /, amount: int, *, extra=42) -> None:
        def inner():
            never_inline()
        process()
        second.other()
        self.verify()
        return getattr(self,"verify")()
    def verify(self): pass
class B:
    def verify(self): pass
    def perform(self): self.verify()
def choose(test):
    if test:
        from helpers import service as op
        op()
    else:
        from alt import other as op
        op()
""",
    )
    save(
        "ui/mod.mjs",
        "export default function show() { return 7; }\nexport const named = () => show();\n",
    )
    save(
        "ui/view.js",
        """import render, { named as pin } from "./mod.mjs"
const UI = (() => {
  function run(a) {
    render(); pin();
    const deferred = () => background();
    a.forEach(x => display(x));
  }
  return {run};
})();
class Session { confirm() { this.load(); } load(){ return Promise.resolve(1); } }
const obj = { foo:()=>hello(), bar() { return this.foo(); } };
""",
    )
    save(
        "ui/inline.js",
        "const a = () => first(), b = () => second();\nclass Z {first() {a();} second() {b();}}\n",
    )
    save("multi.mjs", "const c = () => first(),\n      d = () => second();\n")
    save("top.py", "LIMIT=2\ndef old(): pass\n")
    save("staging.py", "def initial(): return 1\n")
    save(".gitignore", "private.py\n")
    save("private.py", "def DO_NOT_SCAN():pass\n")
    save("gone.py", "def gone(): pass\n")
    save("link.py", "def link(): pass\n")
    save("before.js", "function oldRoute() {}\n")
    git("add", ".")
    git("commit", "-qm", "initial")
    output = cli("map", "--signatures")
    contains(
        output,
        "A.perform(self, /, amount: int, *, extra=…) -> None",
        "UI.run(a)",
        "Session.confirm()",
        "obj.bar()",
        "obj.foo()",
        "named()",
    )
    assert "DO_NOT_SCAN" not in output
    contains(cli("map", "--symbols", "--limit", "2"), "--limit 0")
    contains(cli("calls", "perform", code=1), "A.perform", "B.perform")
    body = cli("calls", "A.perform")
    contains(body, "helpers.service", "alt.other", "self.verify", "?.verify")
    assert "never_inline" not in body
    contains(cli("callers", "helpers.py:service"), "A.perform", "choose", "op", "process")
    contains(cli("callers", "--refs", "helpers.py:service"), "helpers.py L1", "work.py L1,18")
    contains(cli("callers", "work.py:A.verify"), "self.verify", "? work.py B.perform")
    contains(cli("calls", "choose"), "helpers.service", "alt.other")
    contains(cli("callers", "ui/mod.mjs:show"), "UI.run", "render", "named")
    contains(cli("callers", "ui/mod.mjs:named"), "UI.run", "pin")
    output = cli("calls", "ui/view.js:UI.run")
    contains(output, "render", "pin", "display", "[callback]")
    assert "background" not in output
    contains(cli("read", "ui/view.js", "UI.run"), "function run(a)", "background();")
    contains(cli("read", "work.py", "A.perform"), "@decorate", "async def perform")
    assert "first" not in cli("read", "multi.mjs", "d")
    for nl in (b"\n", b"\r", b"\r\n"):
        src = b"@(\n  decor\n)\ndef code():\n    return True".replace(b"\n", nl)
        f = Path("nonstandard.py")
        f.write_bytes(b"\f" + nl + "# sep\u2028".encode() + nl + src)
        assert sp.check_output([exe, "--full", "read", f, "code"]) == src
    print(
        "map, read, names, collisions, import aliases, lexical scopes, decorators, JS callbacks OK"
    )
    save("top.py", "LIMIT=5\ndef new(): pass\n")
    save("staging.py", "def changed(): return 2\n")
    save(
        "ui/inline.js",
        "const b = () => second();\nclass Z {first() {changed();} second() {b();}}\n",
    )
    save("multi.mjs", "const c = () => changed(),\n      d = () => second();\n")
    git("mv", "before.js", "with space.js")
    git("add", "top.py", "staging.py", "ui/inline.js", "multi.mjs")
    save("staging.py", "def initial(): return 1\n")
    save("extra.py", "def only_here(): pass\n")
    Path("gone.py").unlink()
    save("add.py", "def freshly_added(): pass\n")
    git("add", "-N", "add.py")
    Path("link.py").unlink()
    Path("link.py").symlink_to("private.py")
    status = git("status", "--porcelain")
    idx = Path(".git/index").read_bytes()
    out = cli("diff", "--symbols")
    contains(
        out,
        "INDEX",
        "WORKTREE",
        "UNTRACKED",
        "only_here",
        "gone",
        "freshly_added",
        "- a ",
        "~ Z.first",
        "~ c ",
        "<module>",
        "- old ",
        "+ new ",
        "with space.js",
        "link.py",
    )
    assert "DO_NOT_SCAN" not in out
    contains(out, "- initial ", "+ changed ", "- changed ", "+ initial ")
    assert "~ d " not in out
    contains(cli("diff", "--symbols", "--cached", "--", "inline.js", cwd=root / "ui"), "- a ")
    assert "only_here" not in cli("diff", "--symbols", "--cached")
    assert cli("diff", "--full") == git("diff")
    assert cli("diff", "--full", "--cached") == git("diff", "--cached")
    assert idx == Path(".git/index").read_bytes() and status == git("status", "--porcelain")
    git("add", ".")
    git("commit", "-qm", "next")
    for a in [("HEAD~", "HEAD"), ("HEAD~..HEAD",), ("HEAD~...HEAD",)]:
        out = cli("diff", "--symbols", *a)
        contains(
            out,
            "freshly_added",
            "gone",
            "- a ",
            "~ Z.first",
            "~ c ",
            "<module>",
            "- old ",
            "+ new ",
            "with space.js",
        )
    save("ui/other.py", "def service(): return 10\n")
    save("other.py", "def service(): misleading()\n")
    assert "misleading" not in cli("calls", "./other.py:service", cwd=root / "ui")
    save("other.py", "from helpers import service as execute\ndef f(execute):execute()\n")
    assert "other.py f" not in cli("callers", "helpers.py:service")
    save(
        "ui/other.mjs",
        'import render from "./mod.mjs"; class Page { static async show(render) { render(); } }',
    )
    contains(cli("map", "ui/other.mjs", "--signatures"), "Page.show(render) [async]")
    assert "other.mjs Page.show" not in cli("callers", "ui/mod.mjs:show")
    save("broken.py", "def never(:\n")
    save("broken.js", "function broken(){")
    for op in ("calls", "callers"):
        contains(cli(op, "broken.py:never", code=2), "broken.py")
    for cmd in [("map", "--symbols"), ("diff", "--symbols")]:
        out = cli(*cmd, code=2)
        contains(out, "broken.py", "broken.js")
    print(
        "diff: Git index, worktree, untracked, add -N, rename, delete, type change, inline symbols, both sides, invalid syntax, raw equivalence OK"
    )
