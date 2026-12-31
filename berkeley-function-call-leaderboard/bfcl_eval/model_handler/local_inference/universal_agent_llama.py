import json
import re
from typing import Any

from bfcl_eval.model_handler.local_inference.base_oss_handler import OSSHandler
from bfcl_eval.model_handler.utils import (
    convert_to_function_call,
    default_decode_ast_prompting,
)
from overrides import override

THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
FINAL_RE = re.compile(r"<final_answer>(.*?)</final_answer>", re.DOTALL | re.IGNORECASE)


def _parse_balanced_json(raw: str) -> dict[str, Any] | None:
    s = raw.strip()
    if not s.startswith("{"):
        return None
    diff = s.count("{") - s.count("}")
    if diff > 0:
        s += "}" * diff
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _extract_tool_calls(text: str) -> list[dict[str, Any]]:
    """
    Extract all JSON function calls {"name": ..., "arguments": {...}} from the
    model output, handling both closed <tool_call>...</tool_call> blocks and
    unclosed <tool_call>{...} blocks terminated directly by <|eot_id|>.
    """
    cleaned = THINK_RE.sub("", text).strip()
    calls: list[dict[str, Any]] = []
    decoder = json.JSONDecoder()
    i = 0
    n = len(cleaned)
    while i < n:
        pos = cleaned.find("{", i)
        if pos == -1:
            break
        obj = None
        end_pos = pos + 1
        try:
            parsed, end_idx = decoder.raw_decode(cleaned, pos)
            if isinstance(parsed, dict):
                obj = parsed
                end_pos = end_idx
        except Exception:
            seg_end = cleaned.find("</tool_call>", pos)
            seg = cleaned[pos:seg_end] if seg_end != -1 else cleaned[pos:]
            obj = _parse_balanced_json(seg)
            if obj is not None:
                end_pos = seg_end + len("</tool_call>") if seg_end != -1 else n
        if isinstance(obj, dict) and "name" in obj and isinstance(obj.get("arguments"), dict):
            name = str(obj.get("name", "")).strip()
            args = obj["arguments"]
            if name == "mcp_call" and isinstance(args, dict) and args.get("tool"):
                name = str(args["tool"]).strip()
                args = args.get("arguments", {}) if isinstance(args.get("arguments"), dict) else {}
            if name and isinstance(args, dict):
                calls.append({name: args})
            i = end_pos
        else:
            i = pos + 1
    return calls


class UniversalAgentLlamaHandler(OSSHandler):
    """
    BFCL Function-Calling handler for issoufzousko07/Universal_Agent_Llama_3.2_3B
    (Universal IA Research).

    Supports native <think>...</think> reasoning traces followed by
    <tool_call>{"name": ..., "arguments": {...}}</tool_call> and
    <final_answer>...</final_answer> blocks on the Llama 3.2 chat template.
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
        # Llama 3.2 stop tokens: <|eot_id|> (128009), <|end_of_text|> (128001)
        self.stop_token_ids = [128009, 128001]

    @override
    def _pre_query_processing_prompting(self, test_entry: dict) -> dict:
        functions: list = test_entry["function"]
        # FC model uses its own dedicated system prompt in _format_prompt;
        # do NOT inject BFCL's [func(a=1)] prompting instructions.
        return {"message": [], "function": functions}

    @override
    def _format_prompt(self, messages, function):
        tool_spec = json.dumps(function, ensure_ascii=False) if function else "[]"
        sys_instruction = (
            "You are Universal Agent (Universal IA), an autonomous function-calling assistant.\n"
            "When one or more tools are needed, briefly think inside <think>...</think> and emit each call as:\n"
            '<tool_call>{"name": "function_name", "arguments": {...}}</tool_call>\n'
            "If no tool is appropriate or after finishing, answer inside <final_answer>...</final_answer>.\n"
            f"Available functions (JSON schema):\n{tool_spec}"
        )

        formatted = "<|begin_of_text|>"
        has_sys = bool(messages) and messages[0].get("role") == "system"
        if has_sys:
            merged_sys = messages[0]["content"].strip() + "\n\n" + sys_instruction
            formatted += f"<|start_header_id|>system<|end_header_id|>\n\n{merged_sys}<|eot_id|>"
            rest = messages[1:]
        else:
            formatted += f"<|start_header_id|>system<|end_header_id|>\n\n{sys_instruction}<|eot_id|>"
            rest = messages

        for message in rest:
            role = message.get("role", "user")
            content = str(message.get("content", "")).strip()
            formatted += f"<|start_header_id|>{role}<|end_header_id|>\n\n{content}<|eot_id|>"

        formatted += "<|start_header_id|>assistant<|end_header_id|>\n\n"
        return formatted

    @override
    def _add_execution_results_prompting(
        self, inference_data: dict, execution_results: list[str], model_response_data: dict
    ) -> dict:
        joined = "\n".join(str(r) for r in execution_results)
        inference_data["message"].append(
            {
                "role": "user",
                "content": f"[Observation]\n{joined}",
            }
        )
        return inference_data

    @override
    def decode_ast(self, result, language, has_tool_call_tag=False):
        if isinstance(result, str):
            calls = _extract_tool_calls(result)
            if calls:
                return calls
            cleaned = THINK_RE.sub("", result).strip()
            m_fin = FINAL_RE.search(cleaned)
            if m_fin:
                cleaned = m_fin.group(1).strip()
            return default_decode_ast_prompting(cleaned, language)
        return default_decode_ast_prompting(result, language)

    @override
    def decode_execute(self, result, has_tool_call_tag=False):
        if isinstance(result, str):
            calls = _extract_tool_calls(result)
            if calls:
                return convert_to_function_call(calls)
            raise ValueError(f"No tool call found in assistant response: {result[:120]}")
        raise ValueError("Unsupported non-string response")
