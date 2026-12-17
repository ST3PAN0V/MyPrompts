"""Exercise scoring failures with synthetic observations only."""

import contextlib
import io
import tempfile
from pathlib import Path
import unittest

from suite import ROOT, check_repo, load_cases, report, score, template


class ScoringTests(unittest.TestCase):
    def setUp(self):
        self.skills = {p.name for p in (ROOT / "skills").iterdir() if p.is_dir()}
        self.cases, self.digest = load_cases(ROOT, self.skills)
        self.data = template(["03.direct", "03.negative"], self.digest)
        self.data.update(revision="fixture", model="fixture")
        for run, used in zip(self.data["runs"], [["review"], []]):
            run.update(used=used, ok=True, evidence="synthetic control")

    def read(self):
        return score(self.data, self.cases, self.digest, self.skills)

    def test_false_activation_and_wrong_result_do_not_cancel_each_other(self):
        old = self.read()
        direct, negative = self.data["runs"]
        direct.update(used=[])
        negative.update(ok=False)
        new = self.read()
        self.assertFalse(new["03.direct"]["route"])
        self.assertTrue(new["03.direct"]["behavior"])
        self.assertFalse(new["03.negative"]["behavior"])
        negative.update(used=["review"])
        self.assertFalse(self.read()["03.negative"]["route"])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(report(old), 0)
            self.assertEqual(report(new, old), 1)
            direct.update(used=None)
            negative.update(used=[], ok=True)
            self.assertEqual(report(self.read(), old), 2)

    def test_unmatched_suites_missing_results_and_duplicate_rows_are_rejected(self):
        old = self.read()
        self.data["suite"] = "changed"
        with self.assertRaises(ValueError):
            self.read()
        self.data["suite"] = self.digest
        self.data["runs"].pop()
        with self.assertRaises(ValueError):
            report(self.read(), old)
        self.data["runs"] *= 2
        with self.assertRaises(ValueError):
            self.read()

    def test_verdict_without_evidence_is_rejected(self):
        self.data["runs"][0]["evidence"] = ""
        with self.assertRaises(ValueError):
            self.read()

    def test_missing_baseline_cannot_confirm_a_comparison(self):
        new = self.read()
        for row in self.data["runs"]:
            row.update(used=None, ok=None, evidence="")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(report(new, self.read()), 2)

    def test_behavior_only_does_not_count_deliberate_omission_as_regression(self):
        old = self.read()
        self.data["runs"][0].update(used=[])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(report(self.read(), old, behavior_only=True), 0)
        self.assertNotIn("route", output.getvalue())

    def test_no_skills_rule_catches_unrelated_workflows(self):
        self.data["runs"][1].update(used=["global-review"])
        self.assertFalse(self.read()["03.negative"]["route"])


class RepositoryTests(unittest.TestCase):
    def test_bad_frontmatter_and_reference_link_break_the_check(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            for name in ("README.md", "AGENTS.md", "global/AGENTS.md"):
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text("# Sample")
            skill = root / "skills/review/SKILL.md"
            (skill.parent / "agents").mkdir(parents=True)
            (skill.parent / "agents/openai.yaml").write_text(
                "interface: {display_name: a, short_description: b, default_prompt: c}"
            )
            body = "---\nname: review\ndescription: Check changes\n---\n# Review\n"
            skill.write_text(body)
            with contextlib.redirect_stdout(io.StringIO()):
                check_repo(root)
                (skill.parent / "two words.md").write_text("# Details")
                example = "`[example](absent.md)`\n[Guide](<two words.md>)\n"
                skill.write_text(body + example)
                check_repo(root)
                skill.write_text(body.replace("---", "---invalid", 1))
                with self.assertRaises(ValueError):
                    check_repo(root)
                skill.write_text(body + "\n[Подробнее][guide]\n\n[guide]: nowhere.md\n")
                with self.assertRaises(ValueError):
                    check_repo(root)
