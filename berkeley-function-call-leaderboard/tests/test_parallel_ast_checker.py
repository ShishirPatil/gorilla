import json
import unittest
from itertools import permutations
from pathlib import Path

from bfcl_eval.constants.enums import Language
from bfcl_eval.eval_checker.ast_eval.ast_checker import ast_checker


class ParallelASTCheckerTest(unittest.TestCase):
    def test_overlapping_answers_are_matched_independently_of_call_order(self):
        # The published parallel_178 row accepts either company for the first
        # date, then requires Apple for that same date in another answer.
        data = Path(__file__).resolve().parents[1] / "bfcl_eval" / "data"
        case_file = "BFCL_v4_parallel.json"

        def read_case(path):
            with path.open(encoding="utf-8") as stream:
                return next(
                    row for row in map(json.loads, stream) if row["id"] == "parallel_178"
                )

        prompt = read_case(data / case_file)
        answers = read_case(data / "possible_answer" / case_file)["ground_truth"]

        def stock_call(company, date):
            return {
                "get_stock_price": {
                    "company_name": company,
                    "date": date,
                    "exchange": "NASDAQ",
                }
            }

        calls = [
            stock_call("Apple", "2022-01-01"),
            stock_call("Microsoft", "2022-02-01"),
            stock_call("Microsoft", "2022-01-01"),
            stock_call("Apple", "2022-02-01"),
        ]
        def valid(output):
            result = ast_checker(
                prompt["function"],
                list(output),
                answers,
                Language.PYTHON,
                "parallel",
                "offline",
            )
            return result["valid"]

        for order in permutations(calls):
            with self.subTest(order=order):
                self.assertTrue(valid(order))

        self.assertFalse(valid([calls[2], *calls[1:]]))


if __name__ == "__main__":
    unittest.main()
