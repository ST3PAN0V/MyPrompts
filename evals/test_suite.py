"""Exercise scoring failures with synthetic observations only."""

import contextlib
import io
import tempfile
from pathlib import Path
import unittest

from suite import KINDS, check_repo, fingerprint, report, score, template


class ScoringTests(unittest.TestCase):
    def setUp(self):
        self.skills = {"target", "helper"}
        self.item = dict(
            id="90",
            skill="target",
            direct="a",
            variant="b",
            negative="c",
            accept="d",
            reject="e",
            negative_no_skills=True,
        )
        self.cases = {f"90.{kind}": self.item for kind in KINDS}
        self.digest = fingerprint([self.item])
        self.data = template(["90.direct", "90.negative"], self.cases)
        self.data.update(revision="fixture", model="fixture")
        for run, used in zip(self.data["runs"], [["target"], []]):
            run.update(used=used, ok=True, evidence="synthetic control")

    def read(self):
        return score(self.data, self.cases, self.digest, self.skills)

    def test_false_activation_and_wrong_result_do_not_cancel_each_other(self):
        old = self.read()
        direct, negative = self.data["runs"]
        direct.update(used=[])
        negative.update(ok=False)
        new = self.read()
        self.assertFalse(new["90.direct"]["route"])
        self.assertTrue(new["90.direct"]["behavior"])
        self.assertFalse(new["90.negative"]["behavior"])
        negative.update(used=["target"])
        self.assertFalse(self.read()["90.negative"]["route"])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(report(old), 0)
            self.assertEqual(report(new, old), 1)
            direct.update(used=None)
            negative.update(used=[], ok=True)
            self.assertEqual(report(self.read(), old), 2)

    def test_other_scope_can_require_same_skill_and_changed_criteria(self):
        del self.item["negative_no_skills"]
        self.item["negative_same_skill"] = True
        self.digest = fingerprint([self.item])
        self.data["suite"] = self.digest
        self.assertFalse(self.read()["90.negative"]["route"])
        self.data["runs"][1]["used"] = ["target"]
        self.assertTrue(self.read()["90.negative"]["route"])
        self.data["suite"] = template(self.cases, self.cases)["suite"]
        self.item["negative_same_skill"] = False
        self.digest = fingerprint([self.item])
        with self.assertRaises(ValueError):
            self.read()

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

    def test_subset_tracks_only_its_prompts_and_criteria(self):
        old = self.read()
        subset = self.data["suite"]
        self.data["suite"] = self.digest  # Legacy subset
        self.assertEqual(self.read(), old)
        self.item["variant"] = "unrelated edit"
        self.digest = fingerprint([self.item])
        self.data["suite"] = subset
        self.assertEqual(self.read(), old)
        for field in ("direct", "accept", "reject", "negative_no_skills"):
            original = self.item[field]
            self.item[field] = False if original is True else "changed"
            with self.assertRaises(ValueError):
                self.read()
            self.item[field] = original

    def test_selection_survives_catalog_growth_and_shrinkage(self):
        item = dict(self.item, id="91", direct="new")
        more = {**self.cases, **{f"91.{kind}": item for kind in KINDS}}
        bigger = fingerprint([self.item, item])
        for before, after, new_hash in (
            (self.cases, more, bigger),
            (more, self.cases, self.digest),
        ):
            data = template(list(self.cases), before)
            data.update(model="fixture", revision="fixture")
            self.assertEqual(
                score(data, after, new_hash, self.skills).keys(), self.cases.keys()
            )

    def test_extra_skills_and_measurements_use_only_matching_pairs(self):
        direct, negative = self.data["runs"]
        direct.update(tool_calls=0)
        old = self.read()
        direct.update(used=["target", "helper"], tool_calls=2)
        negative.update(tool_calls=100)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(report(self.read(), old), 0)
        self.assertIn("0 → 1 (helper × 1)", output.getvalue())
        self.assertIn("tool_calls медиана по 1/2: 0 → 2", output.getvalue())
        new = self.read()
        direct.update(used=None)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(report(new, self.read()), 2)
        self.assertNotIn("helper", output.getvalue())
        negative.update(tool_calls=False)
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
        self.data["runs"][1].update(used=["helper"])
        self.assertFalse(self.read()["90.negative"]["route"])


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
                (skill.parent / "page(1).md").write_text("# Page")
                skill.write_text(
                    body + "[Page](page(1).md)\n~~~md\n[Example](absent.md)\n~~~\n"
                )
                check_repo(root)
                for broken in (
                    "[Broken](\nmissing.md)",
                    "[Broken]\n\n[Broken]:\n  missing.md",
                ):
                    skill.write_text(body + broken)
                    with self.assertRaises(ValueError):
                        check_repo(root)
                skill.write_text(body + "[Broken]( <no such file.md> )")
                with self.assertRaises(ValueError):
                    check_repo(root)
                skill.write_text(body + "[a]: missing.md\n[a]: page(1).md\n")
                with self.assertRaises(ValueError):
                    check_repo(root)
                skill.write_text(body.replace("---", "---invalid", 1))
                with self.assertRaises(ValueError):
                    check_repo(root)
                skill.write_text(body + "\n[Подробнее][guide]\n\n[guide]: nowhere.md\n")
                with self.assertRaises(ValueError):
                    check_repo(root)
