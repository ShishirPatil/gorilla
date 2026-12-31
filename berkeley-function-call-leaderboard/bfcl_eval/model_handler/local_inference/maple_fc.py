import ast
import copy
import json
import re
from typing import Any, Dict, List, Optional, Tuple

from bfcl_eval.constants.type_mappings import GORILLA_TO_OPENAPI
from bfcl_eval.model_handler.local_inference.base_oss_handler import OSSHandler
from overrides import override

# Regex patterns for Gemma-4 / Maple reasoning channels and tool-call syntax
_CHANNEL_THOUGHT_RE = re.compile(
    r"<\|channel>\s*thought\b[^\n]*\n?(.*?)<channel\|>",
    re.DOTALL | re.IGNORECASE,
)
_XML_THOUGHT_RE = re.compile(
    r"<(?:thought|think)>(.*?)</(?:thought|think)>",
    re.DOTALL | re.IGNORECASE,
)
_GEMMA4_TOOL_HEADER_RE = re.compile(
    r"<\|tool_call>\s*call:([A-Za-z_][A-Za-z0-9_.\-:]*)\s*"
)
_GEMMA4_TOOL_CLOSE_RE = re.compile(r"\s*<(?:tool_call\||\|tool_call\|)>")
_GEMMA4_STR_DELIM_RE = re.compile(r'<\|"\|>(.*?)<\|"\|>', re.DOTALL)
_QWEN_XML_TOOL_CALL_RE = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.DOTALL)
_FENCED_JSON_RE = re.compile(r"```(?:json|JSON)?[ \t]*\n?(.*?)\n?[ \t]*```", re.DOTALL)
_TOOL_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.\-:]{0,127}$")
_TRAILING_CONTROL_RE = re.compile(r"(?:\s*(?:<turn\|>|<\|tool_response>|<eos>))+\s*$")

_PY_TO_JSON_LITERALS: Dict[str, str] = {
    "True": "true",
    "False": "false",
    "None": "null",
}
_JSON_TO_PY_LITERALS: Dict[str, str] = {
    "true": "True",
    "false": "False",
    "null": "None",
}


class MapleFCHandler(OSSHandler):
    """
    Local inference Function Calling (FC) handler for ``standardgaussian/maple-26b``
    (Apache-2.0, post-trained from ``google/gemma-4-26B-A4B-it``).

    Uses the model's native Gemma-4 chat template via ``tokenizer.apply_chat_template``
    with OpenAI-style tool declarations and parses Gemma-4 native tool calls
    (``<|tool_call>call:name{...}<tool_call|>`` with ``<|"|>`` string delimiters and
    ``<|channel>thought...<channel|>`` reasoning blocks), with a strict JSON fallback.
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
        super().__init__(
            model_name,
            temperature,
            registry_name,
            is_fc_model,
            dtype=dtype,
            **kwargs,
        )
        self.model_name_huggingface = model_name
        # Preserve Gemma-4 special control tokens (<|tool_call>, <tool_call|>, <|"|>, <|channel>, <channel|>)
        self.skip_special_tokens = False
        # Stop cleanly on <eos> (1), <turn|> (106), and <|tool_response> (50)
        self.stop_token_ids = [1, 106, 50]

    @override
    def _pre_query_processing_prompting(self, test_entry: dict) -> dict:
        functions: list = test_entry["function"]
        # Native FC model injects tool declarations via the tokenizer chat template.
        return {"message": [], "function": functions}

    @override
    def _format_prompt(self, messages, function):
        tools = self._normalize_tools(function)
        formatted_messages = self._normalize_messages(messages)
        return self.tokenizer.apply_chat_template(
            formatted_messages,
            tools=tools if tools else None,
            tokenize=False,
            add_generation_prompt=True,
        )

    @override
    def _parse_query_response_prompting(self, api_response: Any) -> dict:
        raw_response = api_response.choices[0].text
        reasoning_content, cleaned_response = self._split_reasoning_and_content(
            raw_response
        )
        parsed_calls = self._extract_tool_calls(cleaned_response)

        openai_tool_calls = [
            {
                "id": f"call_{idx}",
                "type": "function",
                "function": {
                    "name": func_name,
                    "arguments": args_dict,
                },
            }
            for idx, (func_name, args_dict) in enumerate(parsed_calls)
        ]

        if openai_tool_calls:
            chat_history_message: Dict[str, Any] = {
                "role": "assistant",
                "content": "",
                "tool_calls": openai_tool_calls,
            }
        else:
            chat_history_message = {
                "role": "assistant",
                "content": cleaned_response,
            }

        if reasoning_content:
            chat_history_message["reasoning_content"] = reasoning_content

        return {
            "model_responses": cleaned_response,
            "reasoning_content": reasoning_content,
            "model_responses_message_for_chat_history": chat_history_message,
            "tool_calls": openai_tool_calls,
            "input_token": api_response.usage.prompt_tokens,
            "output_token": api_response.usage.completion_tokens,
        }

    @override
    def _add_assistant_message_prompting(
        self, inference_data: dict, model_response_data: dict
    ) -> dict:
        message = model_response_data.get("model_responses_message_for_chat_history")
        if message is None:
            message = {
                "role": "assistant",
                "content": model_response_data["model_responses"],
            }
        inference_data["message"].append(message)
        return inference_data

    @override
    def _add_execution_results_prompting(
        self, inference_data: dict, execution_results: list[str], model_response_data: dict
    ) -> dict:
        tool_calls = model_response_data.get("tool_calls", [])
        decoded_responses = model_response_data.get("model_responses_decoded", [])

        for idx, execution_result in enumerate(execution_results):
            content = (
                execution_result
                if isinstance(execution_result, str)
                else json.dumps(execution_result)
            )
            if idx < len(tool_calls):
                tc = tool_calls[idx]
                tool_message: Dict[str, Any] = {
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "name": tc["function"]["name"],
                    "content": content,
                }
            else:
                fallback_name = (
                    decoded_responses[idx].split("(", 1)[0].strip()
                    if idx < len(decoded_responses)
                    else "unknown"
                )
                tool_message = {
                    "role": "tool",
                    "name": fallback_name,
                    "content": content,
                }
            inference_data["message"].append(tool_message)

        return inference_data

    @override
    def decode_ast(self, result, language, has_tool_call_tag):
        parsed_calls = self._extract_tool_calls(result)
        return [{func_name: args_dict} for func_name, args_dict in parsed_calls]

    @override
    def decode_execute(self, result, has_tool_call_tag):
        parsed_calls = self._extract_tool_calls(result)
        execution_list: List[str] = []
        for func_name, args_dict in parsed_calls:
            params_str = ", ".join(f"{k}={repr(v)}" for k, v in args_dict.items())
            execution_list.append(f"{func_name}({params_str})")
        return execution_list

    # ------------------------------------------------------------------
    # Tool Schema & Chat History Normalization for Gemma-4 Chat Template
    # ------------------------------------------------------------------

    @classmethod
    def _normalize_schema(cls, schema: Any) -> Any:
        if not isinstance(schema, dict):
            return schema

        normalized = copy.deepcopy(schema)
        raw_type = normalized.get("type")
        if raw_type is None:
            normalized["type"] = "string"
        elif isinstance(raw_type, str):
            if raw_type == "float":
                normalized["format"] = "float"
                desc = normalized.get("description", "")
                if "This is a float type value." not in desc:
                    normalized["description"] = (
                        f"{desc} This is a float type value.".strip()
                    )
            normalized["type"] = GORILLA_TO_OPENAPI.get(raw_type, "string")
        elif isinstance(raw_type, list):
            normalized["type"] = [
                GORILLA_TO_OPENAPI.get(item, "string")
                if isinstance(item, str)
                else item
                for item in raw_type
            ]

        if isinstance(normalized.get("properties"), dict):
            normalized["properties"] = {
                key: cls._normalize_schema(val)
                for key, val in normalized["properties"].items()
            }
        if isinstance(normalized.get("items"), dict):
            normalized["items"] = cls._normalize_schema(normalized["items"])

        return normalized

    @classmethod
    def _normalize_tools(cls, functions: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
        if not functions:
            return []

        tools: List[Dict[str, Any]] = []
        for fn in functions:
            if (
                isinstance(fn, dict)
                and fn.get("type") == "function"
                and isinstance(fn.get("function"), dict)
            ):
                fn_obj = copy.deepcopy(fn["function"])
            else:
                fn_obj = copy.deepcopy(fn)

            fn_obj.setdefault("description", "")
            params = fn_obj.get("parameters")
            if isinstance(params, dict):
                params = cls._normalize_schema(params)
                params["type"] = "object"
                fn_obj["parameters"] = params
            if isinstance(fn_obj.get("response"), dict):
                fn_obj["response"] = cls._normalize_schema(fn_obj["response"])

            tools.append({"type": "function", "function": fn_obj})

        return tools

    @classmethod
    def _normalize_messages(cls, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        normalized: List[Dict[str, Any]] = []
        for msg in messages:
            entry = copy.deepcopy(msg)
            role = entry.get("role")

            if role == "assistant":
                raw_tool_calls = entry.get("tool_calls")
                if raw_tool_calls:
                    fixed_tool_calls: List[Dict[str, Any]] = []
                    for idx, tc in enumerate(raw_tool_calls):
                        fn_block = tc.get("function", tc) if isinstance(tc, dict) else {}
                        fn_name = fn_block.get("name", "")
                        fn_args = fn_block.get("arguments", {})
                        if isinstance(fn_args, str):
                            parsed_args = cls._parse_gemma4_object(fn_args)
                            fn_args = parsed_args if parsed_args is not None else {}
                        elif not isinstance(fn_args, dict):
                            fn_args = {}
                        fixed_tool_calls.append(
                            {
                                "id": tc.get("id", f"call_{idx}")
                                if isinstance(tc, dict)
                                else f"call_{idx}",
                                "type": "function",
                                "function": {
                                    "name": fn_name,
                                    "arguments": fn_args,
                                },
                            }
                        )
                    entry["tool_calls"] = fixed_tool_calls
                elif isinstance(entry.get("content"), str) and "<|tool_call>" in entry["content"]:
                    # Promote raw Gemma-4 assistant text into structured tool_calls so
                    # subsequent role="tool" messages are emitted by chat_template.jinja.
                    reasoning, cleaned = cls._split_reasoning_and_content(entry["content"])
                    parsed_calls = cls._extract_tool_calls(cleaned)
                    if parsed_calls:
                        entry["content"] = ""
                        entry["tool_calls"] = [
                            {
                                "id": f"call_{idx}",
                                "type": "function",
                                "function": {"name": name, "arguments": args},
                            }
                            for idx, (name, args) in enumerate(parsed_calls)
                        ]
                        if reasoning and not entry.get("reasoning_content"):
                            entry["reasoning_content"] = reasoning

            elif role == "tool":
                content = entry.get("content", "")
                if content is None:
                    entry["content"] = ""
                elif not isinstance(content, (str, list)):
                    entry["content"] = json.dumps(content)

            normalized.append(entry)

        return normalized

    # ------------------------------------------------------------------
    # Thought Stripping & Gemma-4 / JSON Tool-Call Parsing (Zero eval())
    # ------------------------------------------------------------------

    @classmethod
    def _split_reasoning_and_content(cls, text: str) -> Tuple[str, str]:
        if not isinstance(text, str) or not text:
            return "", ""

        thoughts: List[str] = []
        cleaned = text

        # Handle post-tool-response continuation where prompt ended with '<|channel>thought\n'
        # so the completion begins with reasoning text followed by '<channel|>'.
        first_close = cleaned.find("<channel|>")
        first_open = cleaned.find("<|channel>")
        if first_close != -1 and (first_open == -1 or first_close < first_open):
            leading_thought = cleaned[:first_close].strip()
            if leading_thought:
                thoughts.append(leading_thought)
            cleaned = cleaned[first_close + len("<channel|>") :]

        def _collect_thought(match: re.Match) -> str:
            body = match.group(1).strip()
            if body:
                thoughts.append(body)
            return ""

        cleaned = _CHANNEL_THOUGHT_RE.sub(_collect_thought, cleaned)
        cleaned = _XML_THOUGHT_RE.sub(_collect_thought, cleaned)
        cleaned = _TRAILING_CONTROL_RE.sub("", cleaned)

        return "\n".join(thoughts).strip(), cleaned.strip()

    @classmethod
    def _extract_tool_calls(cls, model_output: Any) -> List[Tuple[str, Dict[str, Any]]]:
        if not isinstance(model_output, str) or not model_output.strip():
            return []

        _, cleaned = cls._split_reasoning_and_content(model_output)
        if not cleaned:
            return []

        # 1. Primary dialect: Gemma-4 native <|tool_call>call:name{...}<tool_call|>
        gemma_calls = cls._extract_gemma4_tool_calls(cleaned)
        if gemma_calls:
            return gemma_calls

        # 2. Fallback dialect: standard JSON / <tool_call>{...}</tool_call>
        return cls._extract_json_fallback_calls(cleaned)

    @classmethod
    def _extract_gemma4_tool_calls(cls, text: str) -> List[Tuple[str, Dict[str, Any]]]:
        calls: List[Tuple[str, Dict[str, Any]]] = []
        n = len(text)
        pos = 0

        while pos < n:
            match = _GEMMA4_TOOL_HEADER_RE.search(text, pos)
            if match is None:
                break

            func_name = match.group(1).strip()
            after_header = match.end()

            if after_header < n and text[after_header] == "{":
                brace_end = cls._scan_balanced_braces(
                    text, after_header, allow_gemma_quotes=True
                )
                if brace_end is None:
                    pos = match.end()
                    continue

                close_match = _GEMMA4_TOOL_CLOSE_RE.match(text, brace_end)
                if close_match is not None:
                    end_idx = close_match.end()
                elif not text[brace_end:].strip():
                    # Stop-truncated trailing Gemma-4 call missing closing <tool_call|>
                    end_idx = n
                else:
                    pos = match.end()
                    continue

                args_dict = cls._parse_gemma4_object(text[after_header:brace_end])
                if func_name and args_dict is not None:
                    calls.append((func_name, args_dict))
                pos = end_idx
            else:
                # Zero-argument call without braces: <|tool_call>call:func_name<tool_call|>
                close_match = _GEMMA4_TOOL_CLOSE_RE.match(text, after_header)
                if close_match is not None:
                    if func_name:
                        calls.append((func_name, {}))
                    pos = close_match.end()
                else:
                    pos = match.end()

        return calls

    @classmethod
    def _extract_json_fallback_calls(cls, text: str) -> List[Tuple[str, Dict[str, Any]]]:
        # 2a. Explicit <tool_call>...</tool_call> XML-JSON blocks
        xml_matches = _QWEN_XML_TOOL_CALL_RE.findall(text)
        if xml_matches:
            calls: List[Tuple[str, Dict[str, Any]]] = []
            for block in xml_matches:
                calls.extend(cls._parse_json_call_payload(block, strict=False))
            if calls:
                return calls

        # 2b. Fenced ```json ... ``` blocks
        for fenced in _FENCED_JSON_RE.findall(text):
            calls = cls._parse_json_call_payload(fenced, strict=True)
            if calls:
                return calls

        # 2c. Standalone JSON object or list matching strict tool-call schema
        stripped = text.strip()
        if stripped.startswith(("{", "[")):
            return cls._parse_json_call_payload(stripped, strict=True)

        return []

    @classmethod
    def _parse_json_call_payload(
        cls, raw: str, *, strict: bool
    ) -> List[Tuple[str, Dict[str, Any]]]:
        stripped = raw.strip()
        if not stripped:
            return []

        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError:
            if stripped.startswith("{"):
                payload = cls._parse_gemma4_object(stripped)
            else:
                return []

        if isinstance(payload, dict):
            item = cls._extract_call_from_dict(payload, strict=strict)
            return [item] if item is not None else []

        if isinstance(payload, list):
            items: List[Tuple[str, Dict[str, Any]]] = []
            for elem in payload:
                if not isinstance(elem, dict):
                    return []
                parsed = cls._extract_call_from_dict(elem, strict=strict)
                if parsed is None:
                    return []
                items.append(parsed)
            return items

        return []

    @classmethod
    def _extract_call_from_dict(
        cls, payload: Dict[str, Any], *, strict: bool
    ) -> Optional[Tuple[str, Dict[str, Any]]]:
        # OpenAI tool_call wrapper: {"type": "function", "function": {"name": ..., "arguments": ...}}
        if isinstance(payload.get("function"), dict):
            if strict and not set(payload.keys()).issubset({"id", "type", "function"}):
                return None
            fn_block = payload["function"]
            raw_name = fn_block.get("name")
            if "arguments" not in fn_block and "parameters" not in fn_block:
                return None
            raw_args = fn_block.get("arguments", fn_block.get("parameters", {}))
        else:
            if strict:
                keys = set(payload.keys())
                if "name" not in keys:
                    return None
                if "arguments" not in keys and "parameters" not in keys:
                    return None
                if not keys.issubset({"id", "name", "arguments", "parameters"}):
                    return None
            raw_name = payload.get("name")
            raw_args = payload.get("arguments", payload.get("parameters", {}))

        if not isinstance(raw_name, str) or not _TOOL_NAME_RE.match(raw_name.strip()):
            return None

        if isinstance(raw_args, dict):
            args_dict: Optional[Dict[str, Any]] = raw_args
        elif isinstance(raw_args, str):
            args_dict = {} if not raw_args.strip() else cls._parse_gemma4_object(raw_args)
        else:
            args_dict = None

        if args_dict is None:
            return None

        return raw_name.strip(), args_dict

    @staticmethod
    def _scan_balanced_braces(
        text: str, start: int, *, allow_gemma_quotes: bool = True
    ) -> Optional[int]:
        n = len(text)
        if start >= n or text[start] != "{":
            return None

        stack: List[str] = ["{"]
        in_quote: Optional[str] = None
        in_gemma_quote = False
        escape = False
        i = start + 1

        while i < n:
            ch = text[i]
            if in_gemma_quote:
                if ch == "<" and text.startswith('<|"|>', i):
                    in_gemma_quote = False
                    i += 5
                else:
                    i += 1
                continue

            if in_quote is not None:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == in_quote:
                    in_quote = None
                i += 1
                continue

            if allow_gemma_quotes and ch == "<" and text.startswith('<|"|>', i):
                in_gemma_quote = True
                i += 5
                continue

            if ch in ('"', "'"):
                in_quote = ch
                i += 1
                continue

            if ch in ("{", "["):
                stack.append(ch)
            elif ch == "}":
                if stack and stack[-1] == "{":
                    stack.pop()
                    if not stack:
                        return i + 1
                else:
                    return None
            elif ch == "]":
                if stack and stack[-1] == "[":
                    stack.pop()
                else:
                    return None
            i += 1

        return None

    @classmethod
    def _parse_gemma4_object(cls, raw: str) -> Optional[Dict[str, Any]]:
        if not isinstance(raw, str):
            return None

        text = raw.strip()
        if not text:
            return None

        # Fast path: already valid JSON object
        try:
            direct = json.loads(text)
            if isinstance(direct, dict):
                return direct
        except json.JSONDecodeError:
            pass

        # Convert Gemma-4 <|"|>...<|"|> string delimiters to escaped JSON double-quoted strings
        converted = _GEMMA4_STR_DELIM_RE.sub(lambda m: json.dumps(m.group(1)), text)
        converted = cls._strip_trailing_commas_outside_strings(converted)
        json_candidate = cls._replace_literals_outside_strings(
            converted, _PY_TO_JSON_LITERALS
        )
        json_candidate = cls._quote_bare_keys_outside_strings(json_candidate)

        for candidate in (
            json_candidate,
            cls._escape_raw_control_chars_in_double_quotes(json_candidate),
        ):
            try:
                parsed = json.loads(candidate)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue

        # Safe fallback: AST-validated literal_eval restricted to JSON-compatible dict literals
        py_candidate = cls._replace_literals_outside_strings(
            cls._quote_bare_keys_outside_strings(converted),
            _JSON_TO_PY_LITERALS,
        )
        return cls._safe_ast_dict_literal(py_candidate)

    @staticmethod
    def _strip_trailing_commas_outside_strings(text: str) -> str:
        out: List[str] = []
        in_quote: Optional[str] = None
        escape = False
        n = len(text)
        i = 0

        while i < n:
            ch = text[i]
            if in_quote is not None:
                out.append(ch)
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == in_quote:
                    in_quote = None
                i += 1
                continue

            if ch in ('"', "'"):
                in_quote = ch
                out.append(ch)
                i += 1
                continue

            if ch == ",":
                j = i + 1
                while j < n and text[j] in " \t\r\n":
                    j += 1
                if j < n and text[j] in ("}", "]"):
                    i += 1
                    continue

            out.append(ch)
            i += 1

        return "".join(out)

    @staticmethod
    def _replace_literals_outside_strings(text: str, mapping: Dict[str, str]) -> str:
        out: List[str] = []
        in_quote: Optional[str] = None
        escape = False
        n = len(text)
        i = 0

        while i < n:
            ch = text[i]
            if in_quote is not None:
                out.append(ch)
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == in_quote:
                    in_quote = None
                i += 1
                continue

            if ch in ('"', "'"):
                in_quote = ch
                out.append(ch)
                i += 1
                continue

            if ch.isalpha() or ch == "_":
                j = i + 1
                while j < n and (text[j].isalnum() or text[j] == "_"):
                    j += 1
                ident = text[i:j]
                prev_ch = text[i - 1] if i > 0 else ""
                if ident in mapping and prev_ch != ".":
                    k = j
                    while k < n and text[k] in " \t\r\n":
                        k += 1
                    if k < n and text[k] == ":":
                        out.append(ident)
                    else:
                        out.append(mapping[ident])
                else:
                    out.append(ident)
                i = j
                continue

            out.append(ch)
            i += 1

        return "".join(out)

    @staticmethod
    def _quote_bare_keys_outside_strings(text: str) -> str:
        out: List[str] = []
        in_quote: Optional[str] = None
        escape = False
        prev_sig = ""
        n = len(text)
        i = 0

        while i < n:
            ch = text[i]
            if in_quote is not None:
                out.append(ch)
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == in_quote:
                    in_quote = None
                    prev_sig = '"'
                i += 1
                continue

            if ch in ('"', "'"):
                in_quote = ch
                out.append(ch)
                i += 1
                continue

            if prev_sig in ("{", ",") and (ch.isalpha() or ch == "_"):
                j = i + 1
                while j < n and (text[j].isalnum() or text[j] in ("_", "-", ".")):
                    j += 1
                ident = text[i:j]
                k = j
                while k < n and text[k] in " \t\r\n":
                    k += 1
                if k < n and text[k] == ":":
                    out.append(json.dumps(ident))
                    prev_sig = '"'
                else:
                    out.append(ident)
                    prev_sig = ident[-1]
                i = j
                continue

            out.append(ch)
            if ch not in " \t\r\n":
                prev_sig = ch
            i += 1

        return "".join(out)

    @staticmethod
    def _escape_raw_control_chars_in_double_quotes(text: str) -> str:
        out: List[str] = []
        in_dq = False
        escape = False

        for ch in text:
            if in_dq:
                if escape:
                    out.append(ch)
                    escape = False
                elif ch == "\\":
                    out.append(ch)
                    escape = True
                elif ch == '"':
                    out.append(ch)
                    in_dq = False
                elif ch == "\n":
                    out.append("\\n")
                elif ch == "\r":
                    out.append("\\r")
                elif ch == "\t":
                    out.append("\\t")
                else:
                    out.append(ch)
            else:
                if ch == '"':
                    in_dq = True
                out.append(ch)

        return "".join(out)

    @classmethod
    def _is_safe_json_ast(cls, node: ast.AST, depth: int = 0) -> bool:
        if depth > 64:
            return False
        if isinstance(node, ast.Constant):
            return type(node.value) in (str, int, float, bool, type(None))
        if isinstance(node, ast.UnaryOp):
            return (
                isinstance(node.op, (ast.UAdd, ast.USub))
                and isinstance(node.operand, ast.Constant)
                and type(node.operand.value) in (int, float)
            )
        if isinstance(node, (ast.List, ast.Tuple)):
            return all(cls._is_safe_json_ast(elt, depth + 1) for elt in node.elts)
        if isinstance(node, ast.Dict):
            return all(
                k is not None
                and isinstance(k, ast.Constant)
                and type(k.value) is str
                and cls._is_safe_json_ast(v, depth + 1)
                for k, v in zip(node.keys, node.values)
            )
        return False

    @classmethod
    def _normalize_ast_value(cls, val: Any) -> Any:
        if isinstance(val, (tuple, list)):
            return [cls._normalize_ast_value(item) for item in val]
        if isinstance(val, dict):
            return {str(k): cls._normalize_ast_value(v) for k, v in val.items()}
        return val

    @classmethod
    def _safe_ast_dict_literal(cls, text: str) -> Optional[Dict[str, Any]]:
        stripped = text.strip()
        if not (stripped.startswith("{") and stripped.endswith("}")):
            return None
        try:
            tree = ast.parse(stripped, mode="eval")
        except (SyntaxError, ValueError, MemoryError, RecursionError):
            return None
        if not isinstance(tree.body, ast.Dict) or not cls._is_safe_json_ast(tree.body):
            return None
        try:
            val = ast.literal_eval(tree)
        except (SyntaxError, ValueError, MemoryError, RecursionError):
            return None
        if not isinstance(val, dict) or not all(type(k) is str for k in val):
            return None
        return cls._normalize_ast_value(val)
