"""Проверки на временной вымышленной установке и локальной истории Git."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import sync

sys.path.insert(0, str(sync.ROOT / "tools/agent-tools"))
import install  # noqa: E402

sys.path.pop(0)


class Update(unittest.TestCase):
    def install(self, algorithm="sha1"):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        repo = self.repo = base / "repo"
        home = self.home = base / "codex"
        skills = self.skills = base / "skills"
        home.mkdir()
        (repo / "global").mkdir(parents=True)
        (repo / "skills/a/assets").mkdir(parents=True)
        (repo / "scripts").mkdir()
        shutil.copyfile(sync.__file__, repo / "scripts/sync.py")
        shutil.copytree(
            install.SOURCE,
            repo / "tools/agent-tools",
            ignore=shutil.ignore_patterns("__pycache__"),
        )

        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(base),
            "PYTHONPATH": os.pathsep.join(sys.path),
            "CODEX_HOME": str(home),
            "GIT_CONFIG_NOSYSTEM": "1",
        }

        def git(*args):
            output = subprocess.check_output(["git", "-C", repo, *args], env=self.env)
            return output.decode().strip()

        self.git = git
        git("init", "-q", "--object-format=" + algorithm)
        git("config", "user.name", "Test")
        git("config", "user.email", "test@example.org")
        for version in ("old", "new"):
            for name in (
                "global/AGENTS.md",
                "skills/a/SKILL.md",
                "skills/a/assets/item",
            ):
                (repo / name).write_text(version + "\n")
            if version == "new":
                (repo / "skills/b").mkdir()
                (repo / "skills/b/SKILL.md").write_text("new\n")
            git("add", ".")
            git("commit", "-qm", version)
            if version == "old":
                shutil.copytree(repo / "skills", skills)
                self.old = git("rev-parse", "HEAD")
        self.head = git("rev-parse", "HEAD")
        (skills / "other").mkdir()
        (skills / "other/SKILL.md").write_text("custom")
        (home / "AGENTS.md").write_text("inactive")
        self.rules = home / "AGENTS.override.md"
        self.rules.write_bytes(
            f"личное\r\n<!-- BEGIN MyPrompts | SHA: {self.old} -->\r\n"
            "old\r\n<!-- END MyPrompts -->\r\nпосле".encode()
        )
        self.asset = skills / "a/assets/item"

    def run_cli(self, *args, ok=True):
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                self.repo / "scripts/sync.py",
                "--skills-dir",
                self.skills,
                *args,
            ],
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode == 0, ok, result.stderr + result.stdout)
        return result.stdout + result.stderr

    def state(self):
        return {
            p: (p.read_bytes(), p.stat().st_mtime_ns)
            for root in (self.home, self.skills)
            for p in root.rglob("*")
            if p.is_file()
        }

    def new_profile(self):
        self.install()
        shutil.rmtree(self.skills / "a")
        self.rules.write_bytes(b"personal\r\n")
        self.env["PIP_NO_INDEX"] = "1"
        return self.home.parent / ".local/bin/agent-tools"

    def test_dirty_installer_is_not_loaded_even_for_preview(self):
        self.install()
        (self.repo / "tools/agent-tools/install.py").write_text("raise RuntimeError('loaded')\n")
        before = self.state()
        for flags in ((), ("--without-agent-tools",)):
            self.assertIn("чистая рабочая копия", self.run_cli(*flags, ok=False))
        self.assertEqual(self.state(), before)

    def test_new_profile_default_conflicts_and_opt_out(self):
        command = self.new_profile()
        before = self.state()
        self.assertIn(str(command), self.run_cli())
        self.assertFalse(command.parent.exists())
        self.assertEqual(self.state(), before)
        command.parent.mkdir(parents=True)
        command.write_text("custom")
        self.assertIn("Команда уже занята", self.run_cli("--apply", ok=False))
        self.assertEqual(self.state(), before)
        self.run_cli("--apply", "--without-agent-tools")
        installed = self.state()
        self.assertTrue(self.rules.read_bytes().startswith(b"personal\r\n"))
        self.assertEqual(self.rules.read_bytes().count(b"BEGIN MyPrompts"), 1)
        self.assertNotIn(b"agent-tools", self.rules.read_bytes())
        self.assertEqual(self.asset.read_text(), "new\n")
        self.run_cli("--apply")
        self.assertEqual(self.state(), installed)
        self.assertIn("Команда уже занята", self.run_cli("--with-agent-tools", ok=False))
        self.assertEqual(command.read_text(), "custom")

    def test_new_profile_combined_install_and_retry(self):
        command = self.new_profile()
        self.rules.unlink()
        (self.home / "AGENTS.md").unlink()
        self.home.rmdir()
        # Keep the actual installer, profile and CLI. Stub only dependency downloads and checks.
        with (
            patch.object(sync, "ROOT", self.repo),
            patch.dict(os.environ, self.env, clear=True),
            patch.object(install, "SOURCE", self.repo / "tools/agent-tools"),
            patch.object(install, "run"),
            redirect_stdout(None),
        ):

            def apply(**kwargs):
                sync.sync(self.home, self.skills, True, **kwargs)

            with patch.object(install, "build", side_effect=OSError("build failed")):
                with self.assertRaisesRegex(OSError, "build failed"):
                    apply()
            self.assertFalse(command.is_symlink())
            self.assertFalse(self.home.exists())
            self.assertFalse(self.asset.exists())
            apply()
            profile = self.home / "AGENTS.md"
            self.assertEqual(profile.read_bytes().count(b"BEGIN MyPrompts"), 1)
            self.assertEqual(profile.read_bytes().count(b"<!-- agent-tools sha256="), 1)
            self.assertTrue(command.is_file())
            self.assertEqual(self.asset.read_text(), "new\n")
            before = self.state()
            target = command.readlink()
            apply()
            apply(tools=False)
            self.assertEqual(self.state(), before)
            self.assertEqual(command.readlink(), target)
            intact = profile.read_bytes()
            self.asset.unlink()
            for token in (b"monitor", b"<!-- agent-tools sha256=", b"<!-- /agent-tools -->"):
                with self.subTest(damage=token):
                    changed = intact.replace(token, b"changed")
                    profile.write_bytes(changed)
                    with self.assertRaises(ValueError):
                        apply()
                    self.assertFalse(self.asset.exists())
                    self.assertEqual(profile.read_bytes(), changed)

    def test_preview_apply_repeat_and_repair(self):
        for algorithm in ("sha1", "sha256"):
            with self.subTest(algorithm=algorithm):
                self.install(algorithm)
                before = self.state()
                self.assertIn(self.head, self.run_cli())
                self.assertEqual(before, self.state())
                self.run_cli("--apply")
                applied = self.state()
                self.assertEqual(
                    self.rules.read_bytes(),
                    f"личное\r\n<!-- BEGIN MyPrompts | SHA: {self.head} | {sync.SOURCE} -->\r\n"
                    "new\r\n<!-- END MyPrompts -->\r\nпосле".encode(),
                )
                for path in (self.home / "AGENTS.md", self.skills / "other/SKILL.md"):
                    self.assertEqual(applied[path], before[path])
                self.assertEqual((self.skills / "b/SKILL.md").read_text(), "new\n")
                self.run_cli("--apply")
                self.assertEqual(applied, self.state())
                self.asset.unlink()
                self.run_cli("--apply")
                self.assertEqual(self.asset.read_text(), "new\n")
                self.assertEqual(self.state()[self.rules], applied[self.rules])

    def test_conflict_prevents_all_writes(self):
        for reason, expected in {
            "dirty": "чистая рабочая копия",
            "foreign": "b/SKILL.md",
            "personal": "в блоке MyPrompts",
            "changed": "a/assets/item",
            "disabled": "Отключены в config.toml",
            "symlink": "Неподдерживаемый путь",
            "directory": "Посторонний файл или каталог",
        }.items():
            with self.subTest(reason=reason):
                self.install()
                if reason == "dirty":
                    (self.repo / "untracked").touch()
                elif reason == "foreign":
                    (self.skills / "b").mkdir()
                    (self.skills / "b/SKILL.md").write_text("custom")
                elif reason == "personal":
                    self.rules.write_bytes(self.rules.read_bytes().replace(b"old", b"mine"))
                elif reason == "changed":
                    self.asset.write_text("custom")
                elif reason == "disabled":
                    (self.home / "config.toml").write_text(
                        f'[[skills.config]]\npath = "{self.skills}/a/SKILL.md"\nenabled = false\n'
                    )
                elif reason == "directory":
                    self.asset.unlink()
                    self.asset.mkdir()
                else:
                    self.asset.unlink()
                    self.asset.symlink_to(self.skills / "other/SKILL.md")
                before = self.state()
                self.assertIn(expected, self.run_cli("--apply", ok=False))
                self.assertEqual(before, self.state())

    def test_retire_skill_with_conflict_and_resume(self):
        self.install()
        self.git("rm", "-qr", "skills/a")
        self.git("commit", "-qm", "retire a")
        before = self.state()
        self.assertIn("Убрать", self.run_cli())
        self.assertIn("--prune", self.run_cli("--apply", ok=False))
        self.assertEqual(before, self.state())
        self.asset.write_text("custom")
        conflict = self.state()
        self.assertIn("a/assets/item", self.run_cli("--apply", "--prune", ok=False))
        self.assertEqual(conflict, self.state())
        self.asset.write_text("old\n")
        # Прерывание после удаления первого файла старого навыка.
        (self.skills / "a/SKILL.md").unlink()
        self.run_cli("--apply", "--prune")
        self.assertFalse((self.skills / "a").exists())
        self.assertEqual((self.skills / "other/SKILL.md").read_text(), "custom")
        self.assertEqual((self.skills / "b/SKILL.md").read_text(), "new\n")
        self.assertIn(self.git("rev-parse", "HEAD"), self.rules.read_text())
        applied = self.state()
        self.run_cli("--apply")
        self.assertEqual(applied, self.state())

    def test_interruption_and_change_before_verification(self):
        self.install()
        write = install.replace

        def interrupted(*args):
            write(*args)
            raise OSError("interrupted")

        def changed(*args):
            write(*args)
            self.asset.write_text("external edit")

        with (
            patch.object(sync, "ROOT", self.repo),
            patch.dict(os.environ, self.env, clear=True),
            redirect_stdout(None),
        ):
            with patch.object(install, "replace", interrupted), self.assertRaises(OSError):
                sync.sync(self.home, self.skills, True)
            self.assertIn(self.old, self.rules.read_text())
            self.assertEqual((self.skills / "a/SKILL.md").read_text(), "new\n")
            with patch.object(install, "replace", changed), self.assertRaises(ValueError):
                sync.sync(self.home, self.skills, True)
            self.assertIn(self.old, self.rules.read_text())
            self.assertEqual(self.asset.read_text(), "external edit")
        self.asset.write_text("old\n")
        self.run_cli("--apply")
        self.assertIn(self.head, self.rules.read_text())
        self.assertEqual(self.asset.read_text(), "new\n")


if __name__ == "__main__":
    unittest.main()
