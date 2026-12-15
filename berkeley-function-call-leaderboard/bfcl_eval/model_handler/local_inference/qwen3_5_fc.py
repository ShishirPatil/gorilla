import ast
import copy
import json
import re
import threading
from typing import Any

from bfcl_eval.model_handler.local_inference.base_oss_handler import OSSHandler
from bfcl_eval.model_handler.utils import convert_to_function_call
from overrides import override


QWEN35_TOOLS_INSTRUCTION = (
    "\n\nIf you choose to call a function ONLY reply in the following format with NO suffix:\n\n"
    "<tool_call>\n"
    "<function=example_function_name>\n"
    "<parameter=example_parameter_1>\n"
    "value_1\n"
    "</parameter>\n"
    "<parameter=example_parameter_2>\n"
    "This is the value for the second parameter\n"
    "that can span\n"
    "multiple lines\n"
    "</parameter>\n"
    "</function>\n"
    "</tool_call>\n\n"
    "<IMPORTANT>\n"
    "Reminder:\n"
    "- Function calls MUST follow the specified format: an inner <function=...></function> block must be nested within <tool_call></tool_call> XML tags\n"
    "- Required parameters MUST be specified\n"
    "- You may provide optional reasoning for your function call in natural language BEFORE the function call, but NOT after\n"
    "- If there is no function call available, answer the question like normal with your current knowledge and do not tell the user about function calls\n"
    "</IMPORTANT>"
)


class Qwen35FCHandler(OSSHandler):
    """
    Local-inference Function-Calling (FC) handler for Qwen3.5-architecture models
    (including `MoAusaf/Inkling-2-Distill-Qwen3.5-2B-v3` and `MoAusaf/Inkling-2-Distill-Qwen3.5-0.8B-v3`).

    Implements the Qwen3.5 XML `<tool_call><function=...><parameter=...>...</parameter></function></tool_call>`
    and `<think>...</think>` reasoning chat template.
    """

    def __init__(
        self,
        model_name,
        temperature,
        registry_name,
        is_fc_model,
        dtype="bfloat16",
        **kwargs,
    ) -> None:
        super().__init__(model_name, temperature, registry_name, is_fc_model, dtype=dtype, **kwargs)
        self.model_name_huggingface = model_name
        self._thread_local = threading.local()

    @override
    def decode_ast(self, result, language, has_tool_call_tag):
        tool_calls = self._extract_tool_calls(result)
        if not isinstance(tool_calls, list) or any(
            not isinstance(item, dict) for item in tool_calls
        ):
            raise ValueError(f"Model did not return a list of function calls: {result}")
        return [
            {call["name"]: {k: v for k, v in call["arguments"].items()}}
            for call in tool_calls
        ]

    @override
    def decode_execute(self, result, has_tool_call_tag):
        tool_calls = self._extract_tool_calls(result)
        if not isinstance(tool_calls, list) or any(
            not isinstance(item, dict) for item in tool_calls
        ):
            raise ValueError(f"Model did not return a list of function calls: {result}")
        decoded_result = [{item["name"]: item["arguments"]} for item in tool_calls]
        return convert_to_function_call(decoded_result)

    @staticmethod
    def _bfcl_func_to_qwen35_tool(fn_doc: dict[str, Any]) -> dict[str, Any]:
        if fn_doc.get("type") == "function" and isinstance(fn_doc.get("function"), dict):
            return fn_doc
        fn = copy.deepcopy(fn_doc)

        def _normalize_schema(node: Any) -> None:
            if isinstance(node, dict):
                t = node.get("type")
                if t == "dict":
                    node["type"] = "object"
                elif t == "float":
                    node["type"] = "number"
                elif t == "tuple":
                    node["type"] = "array"
                elif t == "any":
                    node.pop("type", None)
                for val in list(node.values()):
                    _normalize_schema(val)
            elif isinstance(node, list):
                for elem in node:
                    _normalize_schema(elem)

        _normalize_schema(fn)
        return {"type": "function", "function": fn}

    @staticmethod
    def _render_arg_value(val: Any) -> str:
        if isinstance(val, (dict, list, tuple)):
            return json.dumps(val, ensure_ascii=False)
        if isinstance(val, bool):
            return "true" if val else "false"
        if val is None:
            return "null"
        return str(val)

    @classmethod
    def _render_xml_tool_calls(cls, tool_calls: list[dict[str, Any]], has_content: bool) -> str:
        out = ""
        for idx, tc in enumerate(tool_calls):
            fn = tc["function"] if "function" in tc else tc
            args = fn.get("arguments", {})
            if isinstance(args, str):
                stripped = args.strip()
                args = json.loads(stripped) if stripped not in ("", "{}", "null") else {}
            if idx == 0:
                prefix = "\n\n" if has_content else ""
            else:
                prefix = "\n"
            out += f"{prefix}<tool_call>\n<function={fn['name']}>\n"
            if isinstance(args, dict):
                for arg_name, arg_val in args.items():
                    out += (
                        f"<parameter={arg_name}>\n"
                        f"{cls._render_arg_value(arg_val)}\n"
                        f"</parameter>\n"
                    )
            out += "</function>\n</tool_call>"
        return out

    @override
    def _format_prompt(self, messages, function):
        self._thread_local.functions = function or []
        formatted_prompt = ""

        sys_text = ""
        if messages and messages[0]["role"] == "system":
            sys_text = str(messages[0].get("content") or "").strip()

        if function and len(function) > 0:
            formatted_prompt += "<|im_start|>system\n"
            formatted_prompt += "# Tools\n\nYou have access to the following functions:\n\n<tools>"
            for tool in function:
                oai_tool = self._bfcl_func_to_qwen35_tool(tool)
                formatted_prompt += f"\n{json.dumps(oai_tool, ensure_ascii=False)}"
            formatted_prompt += "\n</tools>"
            formatted_prompt += QWEN35_TOOLS_INSTRUCTION
            if sys_text:
                formatted_prompt += f"\n\n{sys_text}"
            formatted_prompt += "<|im_end|>\n"
        elif messages and messages[0]["role"] == "system":
            formatted_prompt += f"<|im_start|>system\n{sys_text}<|im_end|>\n"

        last_query_index = len(messages) - 1
        for offset, message in enumerate(reversed(messages)):
            idx = len(messages) - 1 - offset
            if message["role"] == "user":
                c_str = str(message.get("content") or "").strip()
                if not (
                    c_str.startswith("<tool_response>")
                    and c_str.endswith("</tool_response>")
                ):
                    last_query_index = idx
                    break

        for idx, message in enumerate(messages):
            role = message["role"]
            content = str(message.get("content") or "").strip()

            if role == "system":
                if idx != 0:
                    formatted_prompt += f"<|im_start|>system\n{content}<|im_end|>\n"
            elif role == "user":
                formatted_prompt += f"<|im_start|>user\n{content}<|im_end|>\n"
            elif role == "assistant":
                reasoning_content = ""
                if isinstance(message.get("reasoning_content"), str):
                    reasoning_content = message["reasoning_content"]
                elif "</think>" in content:
                    parts = content.split("</think>", 1)
                    reasoning_content = parts[0].rstrip("\n").split("<think>")[-1].lstrip("\n")
                    content = parts[1].lstrip("\n")
                reasoning_content = reasoning_content.strip()

                if idx > last_query_index:
                    formatted_prompt += (
                        f"<|im_start|>assistant\n<think>\n{reasoning_content}\n</think>\n\n{content}"
                    )
                else:
                    formatted_prompt += f"<|im_start|>assistant\n{content}"

                if message.get("tool_calls"):
                    formatted_prompt += self._render_xml_tool_calls(
                        message["tool_calls"], has_content=bool(content.strip())
                    )
                formatted_prompt += "<|im_end|>\n"
            elif role == "tool":
                prev_role = messages[idx - 1]["role"] if idx > 0 else None
                next_role = messages[idx + 1]["role"] if idx < len(messages) - 1 else None
                if idx == 0 or prev_role != "tool":
                    formatted_prompt += "<|im_start|>user"
                formatted_prompt += f"\n<tool_response>\n{content}\n</tool_response>"
                if idx == len(messages) - 1 or next_role != "tool":
                    formatted_prompt += "<|im_end|>\n"

        formatted_prompt += "<|im_start|>assistant\n<think>\n"
        return formatted_prompt

    @override
    def _pre_query_processing_prompting(self, test_entry: dict) -> dict:
        functions: list = test_entry["function"]
        return {"message": [], "function": functions}

    @override
    def _parse_query_response_prompting(self, api_response: Any) -> dict:
        model_response = api_response.choices[0].text
        functions_schema = getattr(self._thread_local, "functions", None) or []

        reasoning_content = ""
        cleaned_response = model_response
        if "</think>" in model_response:
            parts = model_response.split("</think>", 1)
            reasoning_content = parts[0].rstrip("\n").split("<think>")[-1].strip()
            cleaned_response = parts[1].lstrip("\n")

        extracted_tool_calls = self._extract_tool_calls(
            cleaned_response, functions_schema=functions_schema
        )

        if len(extracted_tool_calls) > 0:
            # Serialize schema-resolved calls cleanly so standalone `bfcl evaluate` preserves exact types
            serialized_blocks = "\n".join(
                f"<tool_call>\n{json.dumps(tc, ensure_ascii=False)}\n</tool_call>"
                for tc in extracted_tool_calls
            )
            model_responses_message_for_chat_history = {
                "role": "assistant",
                "content": "",
                "tool_calls": extracted_tool_calls,
                "reasoning_content": reasoning_content,
            }
            stored_response = serialized_blocks
        else:
            model_responses_message_for_chat_history = {
                "role": "assistant",
                "content": cleaned_response,
                "reasoning_content": reasoning_content,
            }
            stored_response = cleaned_response

        return {
            "model_responses": stored_response,
            "reasoning_content": reasoning_content,
            "model_responses_message_for_chat_history": model_responses_message_for_chat_history,
            "input_token": api_response.usage.prompt_tokens,
            "output_token": api_response.usage.completion_tokens,
        }

    @override
    def _add_assistant_message_prompting(
        self, inference_data: dict, model_response_data: dict
    ) -> dict:
        inference_data["message"].append(
            model_response_data["model_responses_message_for_chat_history"]
        )
        return inference_data

    @staticmethod
    def _coerce_param_value(raw_val: str, schema_type: str = "") -> Any:
        v = raw_val.strip()
        st = (schema_type or "").lower()
        if st in ("integer", "int"):
            try:
                return int(float(v))
            except Exception:
                pass
        if st in ("float", "number"):
            try:
                f = float(v)
                return int(f) if f.is_integer() else f
            except Exception:
                pass
        if st in ("boolean", "bool"):
            if v.lower() == "true":
                return True
            if v.lower() == "false":
                return False
        if st in ("string", "str"):
            return v
        if not v:
            return ""
        for parser in (json.loads, ast.literal_eval):
            try:
                return parser(v)
            except Exception:
                pass
        return v

    @classmethod
    def _extract_tool_calls(
        cls,
        input_string: str,
        functions_schema: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        if not isinstance(input_string, str) or not input_string.strip():
            return []

        prop_types: dict[str, dict[str, str]] = {}
        for fn in functions_schema or []:
            fn_obj = fn.get("function") if fn.get("type") == "function" else fn
            if isinstance(fn_obj, dict):
                fname = fn_obj.get("name", "")
                props = (fn_obj.get("parameters") or {}).get("properties") or {}
                prop_types[fname] = {
                    pk: str(pv.get("type") or "")
                    for pk, pv in props.items()
                    if isinstance(pv, dict)
                }

        after = input_string.split("</think>")[-1] if "</think>" in input_string else input_string
        result: list[dict[str, Any]] = []

        for m_tc in re.finditer(r"<tool_call>(.*?)</tool_call>", after, flags=re.DOTALL):
            body = m_tc.group(1).strip()
            # 1. Native Qwen3.5 XML `<function=NAME><parameter=K>V</parameter></function>`
            m_fn = re.search(r"<function=([^\s>]+)>(.*?)</function>", body, flags=re.DOTALL)
            if m_fn:
                fname = m_fn.group(1).strip()
                fbody = m_fn.group(2)
                p_map = prop_types.get(fname, {})
                args_dict: dict[str, Any] = {}
                for m_p in re.finditer(
                    r"<parameter=([^\s>]+)>(.*?)</parameter>", fbody, flags=re.DOTALL
                ):
                    pk = m_p.group(1).strip()
                    pv = m_p.group(2).strip()
                    args_dict[pk] = cls._coerce_param_value(pv, p_map.get(pk, ""))
                result.append({"name": fname, "arguments": args_dict})
                continue

            # 2. Canonical JSON `{"name": ..., "arguments": ...}` block
            try:
                parsed = json.loads(body)
                if isinstance(parsed, dict) and "name" in parsed:
                    args = parsed.get("arguments", {})
                    if isinstance(args, str):
                        args = json.loads(args)
                    if isinstance(args, dict):
                        result.append({"name": parsed["name"], "arguments": args})
            except Exception:
                pass

        return result
