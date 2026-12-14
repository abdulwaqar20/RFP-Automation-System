"""LLM step: validation of the model's answers, with a fake model (no network needed)."""
import os
import tempfile
import unittest
from pathlib import Path

from rfp_pipeline.llm import check_rewrite, load_config, numbers_in, parse_json, review_questions


class FakeModel:
    def __init__(self, replies):
        self.replies = list(replies)

    def complete_json(self, prompt):
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def question(qid, qtype="yes_no", text="Does the company meet this requirement?", fid="F-1"):
    return {"qid": qid, "group": "eligibility", "type": qtype, "text": text, "finding_ids": [fid], "flags": [],
            "source": {"text": "source"}}


REQ = "Submit an affidavit (Rs.100 stamp paper or above) confirming they are not blacklisted or in litigation."
RESULT = {"findings": [{"id": "F-1", "data": {"requirement": REQ}}]}


class ValidationTest(unittest.TestCase):
    def test_numbers(self):
        self.assertEqual(numbers_in("two (02) years, PKR 1,800,000 and 16 staff"), {"2", "1800000", "16"})

    def test_good_rewrite(self):
        self.assertIsNone(check_rewrite(REQ, "Can you sign an affidavit on Rs.100 stamp paper that you are not "
                                             "blacklisted or in litigation?"))

    def test_rewrite_that_drops_or_invents_a_number_is_rejected(self):
        self.assertIn("drops", check_rewrite(REQ, "Can you sign an affidavit that you are not blacklisted?"))
        self.assertIn("adds", check_rewrite(REQ, "Can you sign a Rs.100 affidavit within 7 days?"))
        self.assertEqual(check_rewrite(REQ, "Rs.100 affidavit."), "not a question")

    def test_parse_json_ignores_thinking(self):
        self.assertEqual(parse_json('<think>hmm {"x": 0}</think> Sure: {"question": "Ok?"}'), {"question": "Ok?"})
        with self.assertRaises(ValueError):
            parse_json("no json here")


class ReviewTest(unittest.TestCase):
    def test_rewrite_reject_ambiguity_and_errors(self):
        qs = [question("Q-1"), question("Q-2"), question("Q-3", qtype="count", text="How many?"), question("Q-4")]
        model = FakeModel([
            {"question": "Can you sign an affidavit on Rs.100 stamp paper that you are not blacklisted or in "
                         "litigation?", "ambiguous": False, "ambiguity": ""},
            {"question": "Are you not blacklisted?", "ambiguous": False, "ambiguity": ""},          # drops 100
            {"question": "ignored for count questions?", "ambiguous": True,
             "ambiguity": "'3' could be years or systems."},
            RuntimeError("worker went offline"),
        ])
        stats = review_questions(qs, RESULT, model)
        self.assertEqual((stats["checked"], stats["rewritten"], stats["rejected"], stats["ambiguous"],
                          stats["errors"]), (3, 1, 1, 1, 1))
        self.assertIn("Rs.100", qs[0]["text"])
        self.assertEqual(qs[1]["text"], "Does the company meet this requirement?")   # template kept
        self.assertIn("drops", qs[1]["llm"]["rejected"])
        self.assertEqual(qs[2]["text"], "How many?")                                 # value questions not reworded
        self.assertTrue(qs[2]["flags"][0].startswith("AI check: possibly ambiguous"))
        self.assertNotIn("llm", qs[3])                                                # error: left untouched


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self.saved = {k: os.environ.pop(k) for k in list(os.environ) if k.startswith("LLM_")}

    def tearDown(self):
        for k in [k for k in os.environ if k.startswith("LLM_")]:
            del os.environ[k]
        os.environ.update(self.saved)

    def env_file(self, text):
        f = Path(tempfile.mkdtemp()) / ".env"
        f.write_text(text, encoding="utf-8")
        return f

    def test_not_configured_or_placeholder(self):
        self.assertIsNone(load_config(self.env_file("")))
        self.assertIsNone(load_config(self.env_file("LLM_BASE_URL=https://xxxx.trycloudflare.com/v1")))

    def test_from_file_and_environment_wins(self):
        f = self.env_file("LLM_BASE_URL=https://abc.trycloudflare.com/v1/\nLLM_API_KEY=secret\n")
        cfg = load_config(f)
        self.assertEqual((cfg.base_url, cfg.api_key, cfg.model, cfg.stream),
                         ("https://abc.trycloudflare.com/v1", "secret", "qwen2.5:14b", True))
        os.environ["LLM_BASE_URL"] = ""
        self.assertIsNone(load_config(f))


if __name__ == "__main__":
    unittest.main()
