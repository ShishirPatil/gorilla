"""Regression tests for BFCL AST nested type checking and `any`-typed collections."""

import json
import sys
import types
from pathlib import Path

import pytest

try:
    from bfcl_eval.eval_checker.ast_eval.ast_checker import ast_checker, type_checker
except ModuleNotFoundError:
    # Allow running AST checker tests offline without optional API client SDKs
    # imported transitively by bfcl_eval.constants.model_config.
    _stub = types.ModuleType("bfcl_eval.constants.model_config")

    class _ModelConfigStub:
        def __init__(self, underscore_to_dot: bool = False):
            self.underscore_to_dot = underscore_to_dot

    _stub.MODEL_CONFIG_MAPPING = {
        "gorilla-openfunctions-v2": _ModelConfigStub(underscore_to_dot=False),
        "gpt-4o-2024-11-20-FC": _ModelConfigStub(underscore_to_dot=True),
    }
    sys.modules["bfcl_eval.constants.model_config"] = _stub
    from bfcl_eval.eval_checker.ast_eval.ast_checker import ast_checker, type_checker

from bfcl_eval.constants.enums import Language
from bfcl_eval.eval_checker.ast_eval.type_convertor.java_type_converter import (
    java_type_converter,
)
from bfcl_eval.eval_checker.ast_eval.type_convertor.js_type_converter import (
    js_type_converter,
)

DATA_DIR = Path(__file__).resolve().parent.parent / "bfcl_eval" / "data"
MODEL_NAME = "gorilla-openfunctions-v2"


def _make_array_func(name: str, param: str, item_type: str, required=None) -> list[dict]:
    return [
        {
            "name": name,
            "description": "test helper",
            "parameters": {
                "type": "dict",
                "properties": {
                    param: {
                        "type": "array",
                        "items": {"type": item_type},
                        "description": "test param",
                    }
                },
                "required": required if required is not None else [],
            },
        }
    ]


def _load_bfcl_entry(category_file: str, entry_id: str) -> tuple[dict, dict]:
    prompt_path = DATA_DIR / category_file
    answer_path = DATA_DIR / "possible_answer" / category_file
    with prompt_path.open(encoding="utf-8") as fp, answer_path.open(encoding="utf-8") as fa:
        for prompt_line, answer_line in zip(fp, fa):
            prompt = json.loads(prompt_line)
            answer = json.loads(answer_line)
            if prompt["id"] == entry_id:
                return prompt, answer
    raise AssertionError(f"Entry {entry_id} not found in {category_file}")


class TestOptionalNestedTypeChecking:
    """Bug 1: type_checker must not bypass nested checks on optional/non-list entries
    or fall through without returning on nested type failure.
    """

    def test_optional_int_array_rejects_bool_elements(self):
        func_desc = _make_array_func("set_ids", "ids", "integer")
        possible_answer = [{"set_ids": {"ids": [[1, 2], ""]}}]

        result = ast_checker(
            func_description=func_desc,
            model_output=[{"set_ids": {"ids": [True, 2]}}],
            possible_answer=possible_answer,
            language=Language.PYTHON,
            test_category="simple_python",
            model_name=MODEL_NAME,
        )
        assert not result["valid"], result
        assert result["error_type"] == "type_error:nested"

    def test_optional_int_array_rejects_float_elements(self):
        func_desc = _make_array_func("set_ids", "ids", "integer")
        possible_answer = [{"set_ids": {"ids": ["", [1, 2]]}}]

        result = ast_checker(
            func_description=func_desc,
            model_output=[{"set_ids": {"ids": [1.0, 2.0]}}],
            possible_answer=possible_answer,
            language=Language.PYTHON,
            test_category="simple_python",
            model_name=MODEL_NAME,
        )
        assert not result["valid"], result
        assert result["error_type"] == "type_error:nested"

    def test_optional_bool_array_rejects_int_elements(self):
        func_desc = _make_array_func("set_flags", "flags", "boolean")
        possible_answer = [{"set_flags": {"flags": [[True, False], ""]}}]

        result = ast_checker(
            func_description=func_desc,
            model_output=[{"set_flags": {"flags": [1, 0]}}],
            possible_answer=possible_answer,
            language=Language.PYTHON,
            test_category="simple_python",
            model_name=MODEL_NAME,
        )
        assert not result["valid"], result
        assert result["error_type"] == "type_error:nested"

    def test_optional_string_array_reports_nested_type_error(self):
        func_desc = _make_array_func("concert.find_nearby", "amenities", "string")
        possible_answer = [{"concert.find_nearby": {"amenities": [["Parking"], ""]}}]

        result = ast_checker(
            func_description=func_desc,
            model_output=[{"concert.find_nearby": {"amenities": [123]}}],
            possible_answer=possible_answer,
            language=Language.PYTHON,
            test_category="simple_python",
            model_name=MODEL_NAME,
        )
        assert not result["valid"], result
        assert result["error_type"] == "type_error:nested"

    def test_optional_only_dict_array_does_not_bypass_or_fall_through(self):
        # Mirrors real BFCL entries such as multiple_178 / simple_python_335 (deck: [""])
        res = type_checker("deck", ["not_a_dict"], [""], "array", list, dict)
        assert not res["valid"], res
        assert res["error_type"] == "type_error:nested"
        assert res["is_variable"] is False
        assert len(res["error"]) == 1
        assert "Nested type checking failed" in res["error"][0]

    def test_non_optional_nested_failure_does_not_set_is_variable(self):
        res = type_checker("ids", ["bad"], [[1, 2]], "array", list, int)
        assert not res["valid"], res
        assert res["error_type"] == "type_error:nested"
        assert res["is_variable"] is False

    def test_optional_array_valid_cases_still_pass(self):
        func_desc = _make_array_func("set_ids", "ids", "integer")
        possible_answer = [{"set_ids": {"ids": [[1, 2], ""]}}]

        # Valid elements
        res_valid = ast_checker(
            func_description=func_desc,
            model_output=[{"set_ids": {"ids": [1, 2]}}],
            possible_answer=possible_answer,
            language=Language.PYTHON,
            test_category="simple_python",
            model_name=MODEL_NAME,
        )
        assert res_valid["valid"], res_valid

        # Omitted optional parameter
        res_omitted = ast_checker(
            func_description=func_desc,
            model_output=[{"set_ids": {}}],
            possible_answer=possible_answer,
            language=Language.PYTHON,
            test_category="simple_python",
            model_name=MODEL_NAME,
        )
        assert res_omitted["valid"], res_omitted

    def test_array_with_variable_elements_still_passes(self):
        res = type_checker("ids", ["var_a", "var_b"], [["var_a", "var_b"]], "array", list, int)
        assert res["valid"], res


class TestAnyTypedCollections:
    """Bug 2: collections with items.type == 'any' should parse heterogeneous elements
    and not enforce str-only nested type checks.
    """

    def test_java_arraylist_aslist_any_parses_mixed_elements(self):
        expr = 'new ArrayList<>(Arrays.asList("userID", 42, "username", "johndoe", "isActive", true))'
        assert java_type_converter(expr, "ArrayList", "any") == [
            "userID",
            42,
            "username",
            "johndoe",
            "isActive",
            True,
        ]

    def test_java_arraylist_add_any_parses_mixed_elements(self):
        expr = 'new ArrayList<Object>() {{ add("include_defaults"); add(true); add(42); }}'
        assert java_type_converter(expr, "ArrayList", "any") == [
            "include_defaults",
            True,
            42,
        ]

    def test_java_array_any_parses_mixed_elements(self):
        expr = 'new Object[]{1, "abc", true}'
        assert java_type_converter(expr, "Array", "any") == [1, "abc", True]

    def test_js_array_any_parses_mixed_elements(self):
        assert js_type_converter('[1, "two", true]', "array", "any") == [1, "two", True]
        assert js_type_converter('new Array(3.14, "pi", false)', "array", "any") == [
            3.14,
            "pi",
            False,
        ]

    def test_bfcl_simple_java_36_passes_canonical_call(self):
        prompt, answer = _load_bfcl_entry("BFCL_v4_simple_java.json", "simple_java_36")
        model_output = [
            {
                "ObjectMapEntryReplayDecoder.decode": {
                    "parts": 'new ArrayList<>(Arrays.asList("userID", 42, "username", "johndoe", "isActive", true))',
                    "state": "processingState",
                }
            }
        ]
        result = ast_checker(
            func_description=prompt["function"],
            model_output=model_output,
            possible_answer=answer["ground_truth"],
            language=Language.JAVA,
            test_category="simple_java",
            model_name=MODEL_NAME,
        )
        assert result["valid"], result

    def test_bfcl_simple_java_36_rejects_wrong_element_value(self):
        prompt, answer = _load_bfcl_entry("BFCL_v4_simple_java.json", "simple_java_36")
        model_output = [
            {
                "ObjectMapEntryReplayDecoder.decode": {
                    "parts": 'new ArrayList<>(Arrays.asList("userID", 99, "username", "johndoe", "isActive", true))',
                    "state": "processingState",
                }
            }
        ]
        result = ast_checker(
            func_description=prompt["function"],
            model_output=model_output,
            possible_answer=answer["ground_truth"],
            language=Language.JAVA,
            test_category="simple_java",
            model_name=MODEL_NAME,
        )
        assert not result["valid"], result
        assert result["error_type"] == "value_error:list/tuple"

    @pytest.mark.parametrize(
        "params_expr",
        [
            'new ArrayList<>(Arrays.asList("include_defaults", true, "TOXCONTENT_SKIP_RUNTIME", true))',
            'new ArrayList<Object>() {{ add("include_defaults"); add(true); add("TOXCONTENT_SKIP_RUNTIME"); add(true); }}',
        ],
    )
    def test_bfcl_simple_java_65_passes_canonical_calls(self, params_expr):
        prompt, answer = _load_bfcl_entry("BFCL_v4_simple_java.json", "simple_java_65")
        model_output = [
            {
                "RootObjectMapper.doXContent": {
                    "builder": "xContentBuilderInstance",
                    "params": params_expr,
                }
            }
        ]
        result = ast_checker(
            func_description=prompt["function"],
            model_output=model_output,
            possible_answer=answer["ground_truth"],
            language=Language.JAVA,
            test_category="simple_java",
            model_name=MODEL_NAME,
        )
        assert result["valid"], result

    def test_bfcl_simple_java_69_variable_array_any_still_works(self):
        prompt, answer = _load_bfcl_entry("BFCL_v4_simple_java.json", "simple_java_69")
        valid_output = [
            {"DurationImpl.alignSigns": {"buf": "durations", "start": "2", "end": "5"}}
        ]
        res_ok = ast_checker(
            func_description=prompt["function"],
            model_output=valid_output,
            possible_answer=answer["ground_truth"],
            language=Language.JAVA,
            test_category="simple_java",
            model_name=MODEL_NAME,
        )
        assert res_ok["valid"], res_ok

        wrong_output = [
            {"DurationImpl.alignSigns": {"buf": "otherBuf", "start": "2", "end": "5"}}
        ]
        res_bad = ast_checker(
            func_description=prompt["function"],
            model_output=wrong_output,
            possible_answer=answer["ground_truth"],
            language=Language.JAVA,
            test_category="simple_java",
            model_name=MODEL_NAME,
        )
        assert not res_bad["valid"], res_bad

    def test_python_array_any_accepts_heterogeneous_elements(self):
        func_desc = _make_array_func("record", "items", "any", required=["items"])
        possible_answer = [{"record": {"items": [["label", 42, True]]}}]

        res_ok = ast_checker(
            func_description=func_desc,
            model_output=[{"record": {"items": ["label", 42, True]}}],
            possible_answer=possible_answer,
            language=Language.PYTHON,
            test_category="simple_python",
            model_name=MODEL_NAME,
        )
        assert res_ok["valid"], res_ok

        # Wrong outer type must still fail
        res_bad_outer = ast_checker(
            func_description=func_desc,
            model_output=[{"record": {"items": "not_a_list"}}],
            possible_answer=possible_answer,
            language=Language.PYTHON,
            test_category="simple_python",
            model_name=MODEL_NAME,
        )
        assert not res_bad_outer["valid"], res_bad_outer
        assert res_bad_outer["error_type"] == "type_error:simple"

    def test_js_array_any_ast_checker_passes_heterogeneous_elements(self):
        func_desc = [
            {
                "name": "emit",
                "description": "test",
                "parameters": {
                    "type": "dict",
                    "properties": {
                        "payload": {
                            "type": "array",
                            "items": {"type": "any"},
                            "description": "mixed payload",
                        }
                    },
                    "required": ["payload"],
                },
            }
        ]
        possible_answer = [{"emit": {"payload": [[1, "two", True]]}}]
        result = ast_checker(
            func_description=func_desc,
            model_output=[{"emit": {"payload": '[1, "two", true]'}}],
            possible_answer=possible_answer,
            language=Language.JAVASCRIPT,
            test_category="simple_javascript",
            model_name=MODEL_NAME,
        )
        assert result["valid"], result
