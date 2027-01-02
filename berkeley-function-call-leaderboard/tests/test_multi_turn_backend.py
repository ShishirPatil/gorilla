import unittest
from unittest.mock import patch

from bfcl_eval.eval_checker.multi_turn_eval import multi_turn_utils
from bfcl_eval.model_handler.base_handler import BaseHandler


def filesystem(handler, task="multi_turn_base_0"):
    _, instances = multi_turn_utils.execute_multi_turn_func_call(
        func_call_list=[],
        initial_config={"GorillaFileSystem": {"root": {"user": {"contents": {}}}}},
        involved_classes=["GorillaFileSystem"],
        model_name=handler.model_name_underline_replaced,
        test_entry_id=task,
    )
    return instances["GorillaFileSystem"]


class TestMultiTurnBackend(unittest.TestCase):
    def test_shared_api_name_does_not_share_state(self):
        fc = BaseHandler("vendor/model", 0, "vendor/model-FC", is_fc_model=True)
        prompt = BaseHandler("vendor/model", 0, "vendor/model", is_fc_model=False)

        for first, second in ((fc, prompt), (prompt, fc)):
            with self.subTest(first=first.registry_name), patch.dict(
                vars(multi_turn_utils)
            ):
                filesystem(first).touch("first.txt")
                # Later turns of the same task must still see the file.
                self.assertEqual(
                    filesystem(first).ls()["current_directory_content"], ["first.txt"]
                )
                self.assertEqual(
                    filesystem(second).ls()["current_directory_content"], []
                )
                self.assertEqual(first.model_name, "vendor/model")

    @patch.dict(vars(multi_turn_utils))
    def test_tasks_are_independent(self):
        model = BaseHandler("vendor/model", 0, "vendor/model", is_fc_model=False)
        filesystem(model).touch("first.txt")
        other = filesystem(model, "multi_turn_base_1")
        self.assertEqual(other.ls()["current_directory_content"], [])
