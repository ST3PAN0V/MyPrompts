"""Exercise scoring failures with synthetic observations only."""

import contextlib
import io
import unittest

from suite import ROOT, load_cases, report, score, template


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
