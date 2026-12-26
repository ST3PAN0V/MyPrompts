"""Offline profile and activation checks. Real dependency checks run during installation."""

import contextlib
import io
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import install  # noqa: E402


class Installation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.prefix = self.root / "local"
        self.command = self.prefix / "bin/agent-tools"
        self.home = self.root / "codex"
        self.home.mkdir()
        self.profile = self.home / "AGENTS.md"
        self.body = (install.SOURCE / "CONTEXT.md").read_bytes()
        self.original = b"My settings\r\n\r\n" + self.body.replace(b"\n", b"\r\n")
        self.original += b"\r\n<!-- BEGIN MyPrompts -->\r\nMain\r\n<!-- END MyPrompts -->\r\n"
        self.profile.write_bytes(self.original)

    def legacy_command(self):
        legacy = self.prefix / "lib/agent-tools"
        legacy.mkdir(parents=True)
        for name in install.CODE:
            shutil.copyfile(install.SOURCE / name, legacy / name)
        self.command.symlink_to("../lib/agent-tools/agent-tools")
        return legacy / "agent-tools"

    def apply(self, write=True):
        with contextlib.redirect_stdout(io.StringIO()):
            install.install(self.prefix, self.home, write)

    @patch.object(install, "run")
    @patch.dict("os.environ", PYTEST_ADDOPTS="-q")
    def test_existing_rules_activation_and_update(self, run):
        self.apply(False)
        self.assertFalse(self.prefix.exists())
        self.assertEqual(self.profile.read_bytes(), self.original)
        run.assert_not_called()
        self.apply()
        check = next(call for call in run.call_args_list if "check_impact.py" in str(call.args[0]))
        self.assertFalse("PYTEST_ADDOPTS" in check.kwargs["env"])
        first = self.command.resolve()
        profile = self.profile.read_bytes()
        self.assertEqual(profile.count(install.TITLE), 1)
        self.assertTrue(profile.startswith(b"My settings\r\n"))
        self.assertTrue(profile.endswith(self.original[self.original.index(b"<!-- BEGIN") :]))
        self.assertNotIn(b"\n", profile.replace(b"\r\n", b""))
        self.assertIn(b"monitor", subprocess.check_output([self.command, "--help"]))
        with patch.object(install, "build", side_effect=AssertionError):
            self.apply()
        self.assertEqual(self.command.resolve(), first)
        self.assertEqual(self.profile.read_bytes(), profile)

        other = self.root / "other"
        other.mkdir()
        for name in (*install.CODE, "CONTEXT.md", "README.md", "install.py"):
            shutil.copyfile(install.SOURCE / name, other / name)
        (other / "CONTEXT.md").write_bytes(self.body + b"\nNew rule.\n")
        with patch.object(install, "SOURCE", other):
            with patch.object(install, "check", side_effect=ValueError("broken")):
                with self.assertRaisesRegex(ValueError, "broken"):
                    self.apply()
            self.assertEqual(self.profile.read_bytes(), profile)
            self.assertEqual(self.command.resolve(), first)
            self.apply()
            self.assertNotEqual(self.command.resolve(), first)
            self.assertTrue(first.exists())
            self.assertEqual(self.profile.read_bytes().count(b"New rule."), 1)
            changed = self.profile.read_bytes().replace(b"New rule.", b"Private edit.")
            self.profile.write_bytes(changed)
            with self.assertRaises(ValueError):
                self.apply()
            self.assertEqual(self.profile.read_bytes(), changed)

    @patch.object(install, "run")
    def test_profile_changed_while_checking(self, run):
        override = self.home / "AGENTS.override.md"
        with patch.object(install, "check", side_effect=lambda *_: override.write_bytes(b"other")):
            with self.assertRaisesRegex(ValueError, "изменились"):
                self.apply()
        self.assertFalse(self.command.is_symlink())
        self.assertEqual(self.profile.read_bytes(), self.original)
        self.assertEqual(override.read_bytes(), b"other")
        override.unlink()
        self.apply()
        before = self.profile.read_bytes()
        with patch.object(install, "check", side_effect=lambda *_: override.write_bytes(b"other")):
            with self.assertRaisesRegex(ValueError, "изменились"):
                self.apply()
        self.assertEqual(self.profile.read_bytes(), before)

    @patch.object(install, "run")
    def test_profile_write_failure_restores_previous_command(self, run):
        def refuse(profile, *args):
            self.assertEqual(profile, self.profile)
            self.assertTrue(self.command.is_file())
            raise OSError("no space")

        for old in (None, Path("../lib/agent-tools/agent-tools")):
            if old:
                self.legacy_command()
            with self.subTest(old=old), patch.object(install, "replace", refuse):
                with self.assertRaisesRegex(OSError, "no space"):
                    self.apply()
                self.assertEqual(install.current(self.command), old)
                self.assertEqual(self.profile.read_bytes(), self.original)

    @patch.object(install, "run")
    def test_conflicts_and_override(self, run):
        self.profile.write_bytes(self.original.replace(install.TITLE, "#  Контекст Codex".encode()))
        with self.assertRaises(ValueError):
            self.apply()
        self.profile.write_bytes(self.original.replace(b"monitor", b"custom"))
        with self.assertRaises(ValueError):
            self.apply()
        override = self.home / "AGENTS.override.md"
        override.write_bytes(b"Local preferences")
        self.command.parent.mkdir(parents=True)
        self.command.symlink_to(self.root / "other-tool")
        with self.assertRaises(ValueError):
            self.apply()
        run.assert_not_called()
        self.assertEqual(override.read_bytes(), b"Local preferences")
        self.command.unlink()
        previous = self.legacy_command()
        self.apply()
        self.assertNotEqual(self.command.resolve(), previous)
        self.assertTrue(override.read_bytes().startswith(b"Local preferences"))
        self.assertEqual(override.read_bytes().count(install.TITLE), 1)
        self.assertEqual(self.profile.read_bytes(), self.original.replace(b"monitor", b"custom"))


if __name__ == "__main__":
    unittest.main()
