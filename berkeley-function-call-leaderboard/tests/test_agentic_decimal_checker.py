import json
import unittest
from pathlib import Path

from bfcl_eval.eval_checker.agentic_eval.agentic_checker import agentic_checker


class AgenticDecimalCheckerTest(unittest.TestCase):
    def test_published_numeric_answers_keep_their_decimal_points(self):
        cases = [
            ("memory", "memory_22-customer-22", "The amount is $49.99.", True),
            ("memory", "memory_22-customer-22", "The amount is $4,999.", False),
            ("memory", "memory_22-customer-22", "The amount is $49.999.", False),
            ("web_search", "web_search_1", "They won 7 games.", True),
            ("web_search", "web_search_1", "They won 7.5 games.", False),
            ("web_search", "web_search_1", "They won 17.7 games.", False),
            ("web_search", "web_search_86", "He is 1.82 m tall.", True),
            ("web_search", "web_search_86", "His height is 182 cm.", True),
        ]
        data = (
            Path(__file__).resolve().parents[1] / "bfcl_eval" / "data" / "possible_answer"
        )
        for category, case_id, response, expected in cases:
            with self.subTest(case=case_id, response=response):
                with (data / f"BFCL_v4_{category}.json").open(encoding="utf-8") as stream:
                    row = next(row for row in map(json.loads, stream) if row["id"] == case_id)
                result = agentic_checker(response, row["ground_truth"])
                self.assertEqual(expected, result["valid"])


if __name__ == "__main__":
    unittest.main()
