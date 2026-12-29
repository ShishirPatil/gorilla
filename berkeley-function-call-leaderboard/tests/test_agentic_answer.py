import json
import unittest

from bfcl_eval.eval_checker.agentic_eval.agentic_checker import agentic_checker


class TestAgenticAnswer(unittest.TestCase):
    def test_context_cannot_supply_the_answer(self):
        for response in (
            "{'answer': 'I do not know', 'context': 'I found 7 candidates.'}",
            json.dumps({"context": "Seven was proposed.", "answer": "six"}),
            {"answer": "", "context": "7"},
            "{'context': '7'}",
        ):
            with self.subTest(response=response):
                result = agentic_checker(response, ["7", "seven"])
                self.assertFalse(result["valid"])
                self.assertEqual(result["error_type"], "agentic:answer_not_found")
                self.assertEqual(result["details"]["model_response"], str(response))

    def test_null_is_missing_but_zero_and_false_are_answers(self):
        self.assertFalse(agentic_checker('{"answer": null}', ["none"])["valid"])
        self.assertTrue(agentic_checker('{"answer": 0, "context": null}', ["0"])["valid"])
        self.assertTrue(agentic_checker({"answer": False}, ["false"])["valid"])

    def test_answer_keeps_normalization_and_alternatives(self):
        response = {"answer": "SEVEN.", "context": "I didn't count the last game."}
        self.assertTrue(agentic_checker([str(response)], ["7", "seven"])["valid"])

    def test_unstructured_responses_keep_text_matching(self):
        for response in ("The team won seven games.", "{seven games}", '{"note": "seven"}'):
            with self.subTest(response=response):
                self.assertTrue(agentic_checker(response, ["7", "seven"])["valid"])


if __name__ == "__main__":
    unittest.main()
