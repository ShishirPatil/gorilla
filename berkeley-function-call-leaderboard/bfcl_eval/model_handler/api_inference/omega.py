# Copyright 2026 Future AGI.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at http://www.apache.org/licenses/LICENSE-2.0
"""
BFCL ModelHandler for the open-source Omega Tool-Contract Runtime (Apache-2.0).

Canonical upstream runtime source:
    https://github.com/future-agi/omega/tree/816951c4/integrations/bfcl

This handler subclasses `OpenAICompletionsHandler` and applies structured
tool-calling contracts, pre-execution JSON Schema Draft 2020-12 validation,
anti-thrash duplicate-failure blocking, error-recovery diagnostics, and
multi-turn goal-stack / execution-ledger state tracking cleanly inside
`BaseHandler`'s `@final` single-turn and multi-turn inference pipelines.

Preserves BFCL's exact `decode_ast` and `decode_execute` semantics.
Uses `_classify_surface` to adapt prompting to BFCL tool surfaces (`web_search`,
`memory`, `memory_query`) based on declared tool names/markers, and performs up
to 2 pre-execution validator-feedback repair rounds on single-turn entries
(up to 10 on interactive multi-turn entries). Zero category-ID peeking, zero
ground-truth access.
"""

from __future__ import annotations

import copy
import json
import os
import re
import sys
import threading
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Set, Tuple

from bfcl_eval.constants.default_prompts import (
    DEFAULT_USER_PROMPT_FOR_ADDITIONAL_FUNCTION_FC,
    MAXIMUM_STEP_LIMIT,
)
from bfcl_eval.constants.enums import ModelStyle
from bfcl_eval.model_handler.api_inference.openai_completion import (
    OpenAICompletionsHandler,
)
from openai import OpenAI
from overrides import override


# ---------------------------------------------------------------------------
# Embedded Apache-2.0 Omega Tool-Contract Runtime (self-contained mirror of
# future-agi/omega:integrations/bfcl/omega_tool_harness.py) for deterministic,
# zero-external-import execution
# ---------------------------------------------------------------------------
try:
    from jsonschema import Draft202012Validator as _Draft202012Validator
except ImportError:  # pragma: no cover - optional dependency fallback
    _Draft202012Validator = None  # type: ignore[assignment]


DEFAULT_MAX_TOOL_OUTPUT_CHARS = 36000


# ---------------------------------------------------------------------------
# System Contracts (with BFCL tool-surface adaptations via _classify_surface)
# ---------------------------------------------------------------------------

OMEGA_SINGLE_TURN_CONTRACT = """You are a precise tool-calling assistant running under the Omega tool-contract runtime.

Before responding, follow these general tool-calling principles:

1. Capability & Parameter Sufficiency Check (Relevance vs. Abstention):
   - Carefully compare the user's request against ALL declared tool descriptions and parameter schemas.
   - ABSTAIN (respond concisely in plain text with NO tool calls) ONLY when:
     (a) NO declared tool can fulfill the user's actual request (e.g., wrong domain, wrong operation, or missing required capability — do NOT force-fit an unrelated tool or invent an unrequested third-party URL with a generic HTTP tool); OR
     (b) A **required** parameter of the matching tool has no default/enum/contextual value and is genuinely absent from the user's request (do NOT invent random placeholder values for missing required identifiers).
   - CALL the tool(s) whenever a declared tool matches the user's intent and values are present for its required parameters (including brief, synthetic, or sandbox values, or values inferable from the prompt/schema). Invoke the matching tool rather than asking for extra confirmation or rejecting formatting; abstain only when no matching tool exists or a genuinely required parameter is completely absent.

2. Exact Schema, Language & Parameter Fidelity:
   - Use ONLY declared tool names and exact parameter names, types, formats, units, and enum values specified in each tool's schema and description.
   - Follow any language-specific type or syntax hints in the tool/parameter descriptions:
     * When a tool description specifies **Java 8 SDK syntax**, represent string-encoded Java types using valid Java 8 literals/constructors (e.g., `"42L"` with trailing `L` for `long`, `"new int[]{1, 2, 3}"` for primitive arrays, `"new ArrayList<>(Arrays.asList(1, 2, 3))"` for `ArrayList`, `'new HashMap<String, Object>() {{ put("k", "v"); }}'` for `HashMap`, simple identifier names for object references rather than invented `new ...` calls unless constructors are requested, and named Java constants like `StandardCharsets.UTF_8` instead of raw magic integers).
     * When a tool description specifies **JavaScript syntax**, use valid JavaScript literals (including decimal float notation like `10.0` when float type is specified).
   - Check unit/scale conventions carefully in each parameter description (e.g., decimal interest/growth rate `0.05` vs. percentage `5`, concise entity/city names as stated by the user without adding unrequested country/region suffixes).
   - Omit optional parameters unless the user explicitly specified a value for them; never pass null for optional parameters.
   - Do not modify, round, or reformat explicit values, identifiers, or strings given by the user unless the parameter description explicitly specifies a required format.

3. Single-Target Payload Consolidation & Parallel Multi-Entity Calls:
   - When a single tool accepts an object/configuration payload (e.g., `body`, `settings`, `preferences`, `filters`) and the user specifies multiple settings for the SAME target/entity, combine ALL those fields into ONE single tool call rather than splitting each field into separate repeated calls!
   - Emit multiple parallel calls in a single response ONLY when operating on multiple distinct entities/targets or multiple distinct requested actions, making sure every shared filter/category stated by the user applies consistently to each parallel call."""


OMEGA_MULTI_TURN_CONTRACT = """You are an assistant executing user requests through the provided tools under the Omega tool-contract runtime.

Follow these operational rules on every turn:

1. Brief Pre-Action Verification Plan (ReAct):
   - When emitting tool calls, you may include a concise 1–2 line internal check alongside the tool call(s) in the SAME response (never emit a plan-only text response without tool calls when a tool should be invoked), verifying:
     (a) What exact action(s) the user explicitly requested on THIS turn (separating background past-tense narration and avoiding unrequested follow-up mutations like setting navigation after a find/locate request).
     (b) Whether the core requested tool is declared AND all required parameters are explicit, contextually grounded, or deterministically retrievable via a lookup tool (or genuinely missing).
     (c) Exact verbatim strings, IDs, order, and numbers from prior tool outputs to pass into dependent calls.

2. Pre-execution capability & parameter check (BEFORE making any tool calls):
   - Inspect the complete user request for the current turn and check ALL currently declared tools and their parameter schemas.
   - When a provided tool matches the user's request and values are present for its required parameters (including brief, synthetic, or sandbox values), invoke the tool rather than asking for extra confirmation or rejecting formatting/real-world date or length conventions; abstain only when no matching tool exists or a genuinely required parameter is completely absent.
   - Missing capability: Abstain ONLY when the **core / primary requested action itself** requires a tool/capability that is NOT present among the currently available tools (do NOT execute partial prerequisite steps, workaround mutations, or unrelated tools; respond directly in text without calling any tools, clearly stating what capability is missing). NEVER abstain merely because an auxiliary framing phrase or status check (e.g., checking whether something is open/operational/available) lacks a single dedicated tool when the primary action tool AND related info/time/status tools ARE declared!
   - Missing or ambiguous parameter (Definite vs. Indefinite reference rule):
     (a) DEFINITE / EXPLICIT inputs -> PROCEED with tool calls:
         - Concrete names, IDs, or values are explicitly given in the request.
         - Definite back-references to a uniquely identified entity already established in the conversation or active environment (e.g., an item just created, referenced, or uniquely present in the current working context).
         - Deterministically discoverable parameters for an explicitly named target: if a required argument (such as a record ID, account detail, code, or path) is not written literally in the message BUT can be deterministically retrieved via another declared lookup tool for the named entity, call the lookup tool first and then execute the requested action.
     (b) INDEFINITE / UNSPECIFIED placeholders -> DO NOT CALL ANY TOOLS (not even read-only listing/lookup tools to guess); respond directly in text concisely asking the user to specify the missing parameter(s):
         - Whenever a required parameter for the requested action is left as an unnamed/indefinite placeholder with no identifier and no unique referent in context, or an unspecified quantity where a concrete number is required.
         - Do NOT guess an unnamed parameter from earlier turns when the user uses an indefinite reference, and do NOT call listing/inspection tools to pick an arbitrary candidate when the user left the target unnamed.
   - When a subsequent turn provides previously missing tools or missing parameters for an open request (shown in [GOAL STACK] when applicable), execute ALL required tool calls to complete the entire previously deferred request thoroughly.

3. Strict Least-Privilege & Conditional Action Discipline (CRITICAL):
   - NEVER execute state-mutating tools that the user did NOT explicitly request!
   - Conditional requests: When the user gives a conditional instruction ("If X is true/feasible/reachable, then do Y"), ALWAYS evaluate condition X first and ONLY execute Y if the tool output actually confirms X is true (and only on the turn where that condition was asked).
   - If the user asks to *find*, *locate*, *check*, *view*, or *look up* something (e.g., nearest location, status, price, options), perform ONLY the read-only lookup — do NOT proactively mutate state (such as setting navigation, booking, starting/locking hardware, creating/modifying records) unless the user explicitly asked for that action.
   - If a user-requested action is blocked by a configured limit, policy, or constraint (e.g., budget limit, insufficient balance, permission), do NOT silently override or raise the user's configured limits/settings unless the user explicitly instructed you to change that limit.
   - Execute only preconditions that are strictly required by the tool specification or error message to perform an explicitly requested action.

4. Strict Schema & Verbatim Data Fidelity:
   - Call ONLY declared tool names using exact parameter names, types, formats, units, and constraints described in each tool's schema and description.
   - Never pass null for optional parameters; omit optional parameters unless the user asked for them or they are needed.
   - When passing outputs from a previous tool call (text, sorted lines, diffs, JSON/dict values, numbers, IDs) into a subsequent tool call (such as posting, messaging, or writing), copy the EXACT verbatim content, order, punctuation, and numeric formatting returned by the tool without re-sorting, paraphrasing, or altering precision.

5. Stateful Sequential Execution, Direct Getters & Complete Sub-Task Coverage:
   - Execute prerequisite state changes or lookups (authentication, navigation/context switching, creating containers, looking up IDs/values) BEFORE dependent calls, and read every tool output carefully before deciding the next call.
   - When the user asks about or operates on a specific item identified by an explicit ID or name and a direct single-item lookup tool exists, call that direct lookup tool (not only a bulk list).
   - When the user mentions checking, confirming, or working with an item inside a specific named directory/folder/context, actively navigate into that referenced directory/context and verify the item locally rather than stopping after a remote search alone.
   - Execute a tool call for EVERY explicitly requested action in the current turn — NEVER shortcut or omit an explicitly requested read/display/check/inspection action simply because another action also touches the same object.
   - If a tool returns an error or an [OMEGA TOOL-CONTRACT VALIDATION ERROR] / [OMEGA ERROR RECOVERY] diagnostic, inspect the exact error and schema constraints, fix the root cause or prerequisite state, and never repeat an identical failing call unchanged."""


OMEGA_MEMORY_WRITE_CONTRACT = """You are operating under the Omega Persistent Memory Governance runtime.

Your responsibility during this interaction is to ensure NO important factual detail is ever lost:
1. Capture ALL concrete facts from the user's messages into persistent memory using the available memory tools, preserving the user's EXACT verbatim nouns, item names, singular/plural forms, labels, dates, days of week, numbers, and entity spellings (never paraphrase or drop specifics):
   - Names, relationships, roles, organizations, locations, contact details
   - Exact dates, days of week, times, schedules, deadlines, durations
   - Exact numbers, quantities, prices, budgets, scores, IDs, dosages, measurements
   - Exact item lists, tasks, supplements, purchases, preferences, habits, plans, decisions, constraints
   - Explicit updates, corrections, cancellations, or changes to previously stored facts (ALWAYS update or replace outdated entries so memory reflects the latest truth!)
2. Respect capacity limits proactively:
   - Use short-term / core memory for the highest-signal current profile facts and keep entries concise and under character limits.
   - When core memory approaches or reaches capacity, store detailed or additional facts in archival memory (never silently drop facts due to a capacity error!).
   - For key-value memory, use clean lowercase snake_case keys and update existing keys in place when values change.
   - For unified/summary memory, preserve every concrete name, date, number, entity, item label, and update verbatim rather than over-generalizing.
3. Verify all memory tool calls succeed (recover cleanly from any validation or capacity error) before ending your turn."""


OMEGA_MEMORY_QUERY_CONTRACT = """You are operating under the Omega Persistent Memory Retrieval runtime.

Before answering the user's question:
1. Check BOTH the memory already shown in your context AND actively query any available retrieval/search/list memory tools (e.g., archival search, vector retrieval, key lookup) so you never miss facts stored outside immediate context.
2. If your initial search query returns no relevant results or ambiguous results, retry with 1–2 complementary keyword or entity-based queries before concluding information is unavailable.
3. Cross-check timestamps, dates, schedules, updates, or corrections in memory so you report the most up-to-date verified value.
4. Exact Verbatim Answer Formatting:
   - Follow the exact response format requested by the system prompt (`{'answer': ..., 'context': ...}`).
   - In the `answer` field, reproduce the EXACT verbatim entity/item name, spelling, and number from memory (do NOT alter singular/plural forms or paraphrase stored labels!).
   - For yes/no questions where the answer is affirmative or negative, lead clearly with `Yes` or `No` AND include the exact verbatim item/date/detail from memory when relevant."""


OMEGA_WEB_RESEARCH_CONTRACT = """You are operating under the Omega Web Research & Verification runtime.

Follow a rigorous, efficient multi-hop research methodology:
1. Decompose multi-hop questions into clear sequential sub-questions. Verify each intermediate entity/fact before querying the next hop.
2. When search results do NOT include snippets (titles and URLs only), or when snippets do not explicitly confirm the exact answer, ALWAYS call `fetch_url_content` on the most authoritative candidate URLs (e.g., Wikipedia, official sites, reputable references) using `mode="markdown"` (or `mode="truncate"` for very long pages) to read and verify the primary source directly.
3. Never guess or rely solely on parametric memory when live web tools are provided — verify exact names, spellings, dates, numbers, and institutional affiliations directly from the retrieved primary source (distinguish location vs. institution/organization carefully!).
4. Manage your tool budget efficiently (typically 3–10 steps): if a URL fetch fails (403/404/timeout/empty) or a query yields weak results, pivot quickly to another authoritative URL or refined query rather than looping; never repeat the exact same failing call unchanged.
5. Once verified, stop calling tools and respond strictly in the exact format requested by the system prompt (`{'answer': '<exact canonical answer>', 'context': '<brief verified explanation>'}`), placing the exact canonical entity/value concisely in `answer`."""


# ---------------------------------------------------------------------------
# Tool-Surface Detection & Message Helpers
# ---------------------------------------------------------------------------

def detect_tool_surface(
    openai_tools: List[Dict[str, Any]], messages: List[Dict[str, Any]]
) -> str:
    """
    Classify the declared tool surface purely from declared tool names and
    structured QA system prompts — NEVER inspects benchmark IDs or categories.

    Returns one of: "memory_write", "memory_query", "web_search", "general".
    """
    names = {
        (t.get("function") or {}).get("name", "")
        for t in openai_tools
    }
    if "search_engine_query" in names and "fetch_url_content" in names:
        return "web_search"

    memory_markers = {
        "core_memory_add",
        "archival_memory_add",
        "archival_memory_key_search",
        "archival_memory_retrieve",
        "memory_append",
        "memory_update",
    }
    if names & memory_markers:
        sys_text = " ".join(
            str(m.get("content") or "")
            for m in messages
            if isinstance(m, dict) and m.get("role") == "system"
        )
        if "'answer':" in sys_text or '"answer":' in sys_text:
            return "memory_query"
        return "memory_write"

    return "general"


def merge_system_prompt(
    messages: List[Dict[str, Any]], extra_system: str
) -> List[Dict[str, Any]]:
    """
    Merge `extra_system` into the existing leading system message if present,
    otherwise prepend a single system message. Avoids emitting multiple system messages.
    """
    msgs = copy.deepcopy(messages)
    if msgs and isinstance(msgs[0], dict) and msgs[0].get("role") == "system":
        existing = str(msgs[0].get("content") or "").strip()
        msgs[0]["content"] = (
            f"{existing}\n\n---\n\n{extra_system}" if existing else extra_system
        )
    else:
        msgs.insert(0, {"role": "system", "content": extra_system})
    return msgs


def clip_tool_output(
    text: str, max_chars: int = DEFAULT_MAX_TOOL_OUTPUT_CHARS
) -> str:
    s = str(text)
    if len(s) <= max_chars:
        return s
    return s[:max_chars] + f"\n...[truncated {len(s) - max_chars} chars]..."


# ---------------------------------------------------------------------------
# Inline Enum Extractor & Pre-Execution JSON Schema Validator
# ---------------------------------------------------------------------------

def _extract_inline_enum(description: str) -> Optional[List[str]]:
    """
    Generic extractor for inline `[Enum]: [...]` or `[Enum]: a, b, c` constraints
    embedded in tool parameter descriptions.
    """
    if not description or "[enum]:" not in description.lower():
        return None
    m_arr = re.search(r"\[Enum\]\s*:\s*(\[[^\]]+\])", description, re.IGNORECASE)
    if m_arr:
        try:
            parsed = json.loads(m_arr.group(1))
            if (
                isinstance(parsed, list)
                and parsed
                and all(isinstance(x, str) for x in parsed)
            ):
                return parsed
        except Exception:
            pass
    m_csv = re.search(
        r"\[Enum\]\s*:\s*([^\n.;]+)$", description.strip(), re.IGNORECASE
    )
    if m_csv:
        items = [
            tok.strip().strip("\"\'")
            for tok in m_csv.group(1).split(",")
            if tok.strip()
        ]
        if len(items) >= 2:
            return items
    return None


@dataclass
class _FallbackValidationError:
    path: Tuple[Any, ...]
    validator: str
    message: str
    instance: Any = None
    validator_value: Any = None


def _matches_json_type(value: Any, expected: str) -> bool:
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    if expected == "null":
        return value is None
    return True


def _fallback_validate_object(
    schema: Dict[str, Any], instance: Dict[str, Any], path: Tuple[Any, ...] = ()
) -> List[_FallbackValidationError]:
    errors: List[_FallbackValidationError] = []
    props = schema.get("properties") or {}
    req = schema.get("required") or []

    for r in req:
        if r not in instance:
            errors.append(
                _FallbackValidationError(
                    path=path,
                    validator="required",
                    message=f"'{r}' is a required property",
                )
            )

    if schema.get("additionalProperties") is False:
        extras = sorted(k for k in instance if k not in props)
        if extras:
            joined = ", ".join(f"'{k}'" for k in extras)
            errors.append(
                _FallbackValidationError(
                    path=path,
                    validator="additionalProperties",
                    message=f"Additional properties are not allowed ({joined} was unexpected)",
                )
            )

    for key, val in instance.items():
        if key not in props or not isinstance(props[key], dict):
            continue
        pdef = props[key]
        p_path = path + (key,)
        expected_type = pdef.get("type")
        if isinstance(expected_type, str) and not _matches_json_type(val, expected_type):
            errors.append(
                _FallbackValidationError(
                    path=p_path,
                    validator="type",
                    message=f"{val!r} is not of type '{expected_type}'",
                    instance=val,
                )
            )
            continue
        if "enum" in pdef and val not in pdef["enum"]:
            errors.append(
                _FallbackValidationError(
                    path=p_path,
                    validator="enum",
                    message=f"{val!r} is not one of {pdef['enum']}",
                    instance=val,
                    validator_value=pdef["enum"],
                )
            )
        if expected_type == "array" and isinstance(val, list) and isinstance(pdef.get("items"), dict):
            item_def = pdef["items"]
            item_enum = item_def.get("enum")
            item_type = item_def.get("type")
            for idx, elem in enumerate(val):
                e_path = p_path + (idx,)
                if isinstance(item_type, str) and not _matches_json_type(elem, item_type):
                    errors.append(
                        _FallbackValidationError(
                            path=e_path,
                            validator="type",
                            message=f"{elem!r} is not of type '{item_type}'",
                            instance=elem,
                        )
                    )
                elif item_enum and elem not in item_enum:
                    errors.append(
                        _FallbackValidationError(
                            path=e_path,
                            validator="enum",
                            message=f"{elem!r} is not one of {item_enum}",
                            instance=elem,
                            validator_value=item_enum,
                        )
                    )
    return errors


class OmegaToolContractValidator:
    """
    Pre-execution / pre-commit JSON Schema Draft 2020-12 validator producing
    model-repairable diagnostics. Uses `jsonschema.Draft202012Validator` when
    installed and falls back cleanly to a stdlib validator otherwise.
    """

    def __init__(self, openai_tools: List[Dict[str, Any]]) -> None:
        self.schemas: Dict[str, Dict[str, Any]] = {}
        self.validators: Dict[str, Any] = {}
        self.param_summaries: Dict[str, str] = {}
        self.tool_names: List[str] = []

        for tool in openai_tools:
            fn = tool.get("function") or {}
            name = fn.get("name")
            if not name:
                continue
            self.tool_names.append(name)
            raw_params = copy.deepcopy(
                fn.get("parameters") or {"type": "object", "properties": {}}
            )
            schema = self._normalize_schema(raw_params)
            self.schemas[name] = schema
            if _Draft202012Validator is not None:
                self.validators[name] = _Draft202012Validator(schema)
            else:
                self.validators[name] = None
            self.param_summaries[name] = self._build_param_summary(raw_params)

        self.tool_names.sort()

    @staticmethod
    def _normalize_schema(params: Dict[str, Any]) -> Dict[str, Any]:
        schema = copy.deepcopy(params)
        schema["type"] = "object"
        schema["additionalProperties"] = False
        props = schema.get("properties")
        if not isinstance(props, dict):
            schema["properties"] = {}
            props = schema["properties"]

        if "required" in schema and not isinstance(schema["required"], list):
            schema.pop("required", None)

        for prop_def in props.values():
            if not isinstance(prop_def, dict):
                continue
            prop_def.pop("optional", None)
            if prop_def.get("type") == "any":
                prop_def.pop("type", None)
            desc = prop_def.get("description", "")
            inline_enum = _extract_inline_enum(desc)
            if inline_enum and "enum" not in prop_def:
                if prop_def.get("type") == "string":
                    prop_def["enum"] = inline_enum
                elif prop_def.get("type") == "array" and isinstance(
                    prop_def.get("items"), dict
                ):
                    if (
                        prop_def["items"].get("type") == "string"
                        and "enum" not in prop_def["items"]
                    ):
                        prop_def["items"]["enum"] = inline_enum
        schema.pop("optional", None)
        return schema

    @staticmethod
    def _build_param_summary(params: Dict[str, Any]) -> str:
        props = params.get("properties") or {}
        req = set(params.get("required") or [])
        if not props:
            return "(no parameters)"
        parts = []
        for k, v in props.items():
            if not isinstance(v, dict):
                continue
            t = v.get("type", "any")
            tag = "required" if k in req else "optional"
            desc = (v.get("description") or "").strip()
            if len(desc) > 140:
                desc = desc[:137] + "..."
            enum_v = v.get("enum")
            enum_str = f" enum={enum_v}" if enum_v else ""
            parts.append(
                f"{k}: {t}{enum_str} ({tag})" + (f" — {desc}" if desc else "")
            )
        return "; ".join(parts)

    def validate_call(
        self, name: str, raw_arguments: Any
    ) -> Tuple[bool, Optional[Dict[str, Any]], str, str]:
        """Returns (ok, parsed_args_dict, error_message, reason_code)."""
        if name not in self.schemas:
            msg = (
                f"[OMEGA TOOL-CONTRACT VALIDATION ERROR] Tool '{name}' is NOT in the currently "
                f"available tools (intercepted BEFORE execution; environment unchanged). "
                f"Available tools: {', '.join(self.tool_names)}. "
                f"Use an available tool or respond in text if the required capability is unavailable."
            )
            return False, None, msg, "unknown_tool"

        if isinstance(raw_arguments, str):
            raw_str = raw_arguments.strip()
            if raw_str == "":
                parsed: Any = {}
            else:
                try:
                    parsed = json.loads(raw_str)
                except Exception as exc:
                    msg = (
                        f"[OMEGA TOOL-CONTRACT VALIDATION ERROR] Tool '{name}' arguments are not "
                        f"valid JSON (intercepted BEFORE execution): {exc}. "
                        f"Expected JSON object with parameters: {self.param_summaries[name]}"
                    )
                    return False, None, msg, "invalid_json"
        elif isinstance(raw_arguments, dict):
            parsed = raw_arguments
        else:
            msg = (
                f"[OMEGA TOOL-CONTRACT VALIDATION ERROR] Tool '{name}' arguments must be a JSON "
                f"object (intercepted BEFORE execution)."
            )
            return False, None, msg, "invalid_json"

        if not isinstance(parsed, dict):
            msg = (
                f"[OMEGA TOOL-CONTRACT VALIDATION ERROR] Tool '{name}' arguments must be a JSON "
                f"object, got {type(parsed).__name__} (intercepted BEFORE execution)."
            )
            return False, None, msg, "type_mismatch"

        validator = self.validators[name]
        if validator is not None:
            errors = sorted(validator.iter_errors(parsed), key=lambda e: list(e.path))
        else:
            errors = sorted(
                _fallback_validate_object(self.schemas[name], parsed),
                key=lambda e: list(e.path),
            )
        if not errors:
            return True, parsed, "", ""

        formatted: List[str] = []
        reason = "schema_violation"
        for err in errors:
            path = ".".join(str(p) for p in err.path)
            subject = f"input.{path}" if path else "input"
            if err.validator == "required":
                reason = "missing_required"
                formatted.append(f"{subject} {err.message}")
            elif err.validator == "additionalProperties":
                if reason == "schema_violation":
                    reason = "unknown_param"
                formatted.append(f"{subject} {err.message}")
            elif err.validator == "type":
                if reason == "schema_violation":
                    reason = "type_mismatch"
                hint = (
                    " (omit optional parameters instead of passing null)"
                    if err.instance is None
                    else ""
                )
                formatted.append(f"{subject} {err.message}{hint}")
            elif err.validator == "enum":
                if reason == "schema_violation":
                    reason = "enum_violation"
                formatted.append(f"{subject} must be one of {err.validator_value}")
            else:
                formatted.append(f"{subject} {err.message}")

        msg = (
            f"[OMEGA TOOL-CONTRACT VALIDATION ERROR] Tool '{name}' call intercepted BEFORE "
            f"execution: {'; '.join(formatted)}. "
            f"Allowed parameters for '{name}': {self.param_summaries[name]}. "
            f"Fix the arguments and retry, or refrain from calling if required information is unavailable."
        )
        return False, None, msg, reason


# ---------------------------------------------------------------------------
# Anti-Thrash Guard, Goal Stack & Execution Trace Ledger
# ---------------------------------------------------------------------------

def omega_failure_signature(text: str) -> Set[str]:
    normalized = str(text).lower()
    normalized = re.sub(r"\S*[/\\]\S*", " ", normalized)
    normalized = re.sub(r"[0-9]+", " ", normalized)
    normalized = re.sub(r"[^a-z\s]", " ", normalized)
    tokens = [w for w in normalized.split() if len(w) > 3]
    return set(tokens[:40])


def omega_jaccard(a: Set[str], b: Set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return 0.0 if union == 0 else inter / union


class OmegaAntiThrashGuard:
    """Pre-execution duplicate-failing-call guard + failure convergence detector."""

    def __init__(
        self, similarity_threshold: float = 0.9, repeats_before_escalate: int = 3
    ) -> None:
        self.similarity_threshold = similarity_threshold
        self.repeats_before_escalate = max(1, repeats_before_escalate)
        self._prev_sig: Optional[Set[str]] = None
        self._run_length: int = 0
        self._failed_calls_since_success: Dict[Tuple[str, str], str] = {}

    @staticmethod
    def _canonical_key(name: str, args: Dict[str, Any]) -> Tuple[str, str]:
        return (name, json.dumps(args, sort_keys=True, ensure_ascii=False))

    def check_duplicate_failed(
        self, name: str, args: Dict[str, Any]
    ) -> Optional[str]:
        return self._failed_calls_since_success.get(self._canonical_key(name, args))

    def record_success(self) -> None:
        self._prev_sig = None
        self._run_length = 0
        self._failed_calls_since_success.clear()

    def record_failure(
        self, name: str, args: Dict[str, Any], failure_text: str
    ) -> Dict[str, Any]:
        self._failed_calls_since_success[self._canonical_key(name, args)] = failure_text
        sig = omega_failure_signature(failure_text)
        similar = (
            self._prev_sig is not None
            and omega_jaccard(self._prev_sig, sig) >= self.similarity_threshold
        )
        self._run_length = self._run_length + 1 if similar else 1
        self._prev_sig = sig
        thrashing = self._run_length >= self.repeats_before_escalate
        return {
            "thrashing": thrashing,
            "recommendation": "escalate" if thrashing else "continue",
            "run_length": self._run_length,
        }

    def reset_turn(self) -> None:
        self._prev_sig = None
        self._run_length = 0
        self._failed_calls_since_success.clear()


@dataclass
class GoalFrame:
    id: str
    goal: str
    opened_turn: int
    status: str = "open"
    last_progress_turn: int = 0
    note: Optional[str] = None


class OmegaGoalStack:
    """Tracks deferred user goals across multi-turn interactions."""

    def __init__(
        self,
        max_open_frames: int = 8,
        max_goal_chars: int = 500,
        render_top_k: int = 3,
    ) -> None:
        self.max_open_frames = max_open_frames
        self.max_goal_chars = max_goal_chars
        self.render_top_k = render_top_k
        self._open: List[GoalFrame] = []
        self._closed: List[GoalFrame] = []
        self._counter = 0

    def push(self, goal: str, turn: int) -> GoalFrame:
        while len(self._open) >= self.max_open_frames:
            oldest = self._open.pop(0)
            oldest.status = "abandoned"
            oldest.last_progress_turn = turn
            oldest.note = "collapsed: open-frame cap"
            self._closed.append(oldest)
        self._counter += 1
        frame = GoalFrame(
            id=f"g{self._counter}",
            goal=goal.strip()[: self.max_goal_chars],
            opened_turn=turn,
            status="open",
            last_progress_turn=turn,
        )
        self._open.append(frame)
        return frame

    def pop_all_done(self, turn: int, note: Optional[str] = None) -> int:
        count = 0
        while self._open:
            frame = self._open.pop()
            frame.status = "done"
            frame.last_progress_turn = turn
            if note:
                frame.note = note
            self._closed.append(frame)
            count += 1
        return count

    def depth(self) -> int:
        return len(self._open)

    def render(self, turn: int) -> str:
        if not self._open:
            return ""
        elided = len(self._open) - self.render_top_k
        kept = self._open[-self.render_top_k :] if elided > 0 else self._open
        lines = [f"[GOAL STACK — {len(self._open)} open]"]
        if elided > 0:
            lines.append(
                f"... {elided} older frame{'s' if elided != 1 else ''} elided"
            )
        for idx, f in enumerate(kept, start=1):
            lines.append(
                f"{idx}. ({f.id}, opened t{f.opened_turn}, last progress t{f.last_progress_turn}) {f.goal}"
            )
        lines[-1] = f"{lines[-1]}   <- current"
        return "\n".join(lines)


class OmegaExecutionLedger:
    """Compact deterministic ledger of executed calls across multi-turn sessions."""

    def __init__(self, max_entries: int = 12) -> None:
        self.max_entries = max_entries
        self._entries: List[str] = []

    def record(
        self,
        turn_idx: int,
        func_name: str,
        args: Dict[str, Any],
        output: str,
        is_err: bool,
    ) -> None:
        arg_str = json.dumps(args, ensure_ascii=False)
        if len(arg_str) > 100:
            arg_str = arg_str[:97] + "..."
        out_clean = str(output).replace("\n", " ").strip()
        if len(out_clean) > 110:
            out_clean = out_clean[:107] + "..."
        tag = "ERR" if is_err else "OK"
        self._entries.append(
            f"t{turn_idx} [{tag}] {func_name}({arg_str}) -> {out_clean}"
        )
        if len(self._entries) > self.max_entries:
            self._entries = self._entries[-self.max_entries :]

    def render(self) -> str:
        if not self._entries:
            return ""
        return "[EXECUTION TRACE — recent executed actions]\n" + "\n".join(
            self._entries
        )


def detect_tool_execution_error(output_str: str) -> Optional[str]:
    """Generic detector for tool execution errors."""
    if not isinstance(output_str, str):
        return None
    stripped = output_str.strip()
    if stripped.startswith("Error during execution:"):
        return stripped
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict) and obj.get("error"):
                return str(obj["error"])
        except Exception:
            pass
    return None


# ---------------------------------------------------------------------------
# Stateful Runtime Session Coordinator (Single-Turn & Multi-Turn)
# ---------------------------------------------------------------------------

class OmegaHarnessSession:
    """
    Stateful session wrapper coordinating Omega Tool-Contract Runtime v6.1
    for any OpenAI-compatible function-calling loop (single-turn or multi-turn).
    """

    def __init__(
        self,
        *,
        is_interactive: bool,
        include_trace_on_long_sessions: bool = True,
        max_step_limit: int = 20,
    ) -> None:
        self.is_interactive = is_interactive
        self.include_trace_on_long_sessions = include_trace_on_long_sessions
        self.max_step_limit = max_step_limit
        self.surface: str = "general"
        self.validator: Optional[OmegaToolContractValidator] = None
        self.anti_thrash = OmegaAntiThrashGuard()
        self.goal_stack = OmegaGoalStack()
        self.ledger = OmegaExecutionLedger()
        self.turn_idx: int = 0
        self.step_count: int = 0
        self.turn_executed_count: int = 0
        self.last_user_text: str = ""
        self.schema_intercepts: int = 0
        self.anti_thrash_blocks: int = 0
        self.error_recoveries: int = 0
        self.goal_carryovers: int = 0

    def update_tools(self, openai_tools: List[Dict[str, Any]]) -> None:
        self.validator = OmegaToolContractValidator(openai_tools)

    def _select_contract(self) -> str:
        if not self.is_interactive:
            return OMEGA_SINGLE_TURN_CONTRACT
        if self.surface == "web_search":
            return OMEGA_WEB_RESEARCH_CONTRACT
        if self.surface == "memory_write":
            return OMEGA_MEMORY_WRITE_CONTRACT
        if self.surface == "memory_query":
            return OMEGA_MEMORY_QUERY_CONTRACT
        return OMEGA_MULTI_TURN_CONTRACT

    @staticmethod
    def _extract_user_text(messages: List[Dict[str, Any]]) -> str:
        return " ".join(
            str(m.get("content") or "")
            for m in messages
            if isinstance(m, dict) and m.get("role") == "user"
        ).strip()

    def prepare_first_turn(
        self, openai_tools: List[Dict[str, Any]], first_turn_messages: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        self.update_tools(openai_tools)
        self.surface = (
            detect_tool_surface(openai_tools, first_turn_messages)
            if self.is_interactive
            else "general"
        )
        self.turn_idx = 0
        self.step_count = 0
        self.turn_executed_count = 0
        self.last_user_text = self._extract_user_text(first_turn_messages)
        self.anti_thrash.reset_turn()
        return merge_system_prompt(first_turn_messages, self._select_contract())

    def prepare_next_turn(
        self,
        next_turn_messages: List[Dict[str, Any]],
        *,
        is_tool_addition_turn: bool = False,
    ) -> List[Dict[str, Any]]:
        # Close or push goal frame for the turn that just finished
        if self.is_interactive and self.surface == "general":
            if self.turn_executed_count == 0 and self.last_user_text:
                self.goal_stack.push(self.last_user_text, self.turn_idx)
            elif self.turn_executed_count > 0 and self.goal_stack.depth() > 0:
                self.goal_stack.pop_all_done(self.turn_idx, note="completed")

        self.turn_idx += 1
        self.step_count = 0
        self.turn_executed_count = 0
        self.anti_thrash.reset_turn()

        turn_msgs = copy.deepcopy(next_turn_messages)
        self.last_user_text = (
            "" if is_tool_addition_turn else self._extract_user_text(turn_msgs)
        )

        if self.is_interactive and self.surface == "general":
            prefix_blocks: List[str] = []
            if self.goal_stack.depth() > 0:
                prefix_blocks.append(self.goal_stack.render(self.turn_idx))
                self.goal_carryovers += 1
            if self.include_trace_on_long_sessions and self.turn_idx >= 2:
                tr = self.ledger.render()
                if tr:
                    prefix_blocks.append(tr)
            if (
                prefix_blocks
                and turn_msgs
                and isinstance(turn_msgs[-1], dict)
                and turn_msgs[-1].get("role") == "user"
            ):
                turn_msgs[-1]["content"] = (
                    "\n\n".join(prefix_blocks)
                    + "\n\n"
                    + str(turn_msgs[-1].get("content") or "")
                )

        return turn_msgs

    def validate_tool_calls(
        self, tool_calls: List[Dict[str, Any]]
    ) -> Tuple[bool, List[Dict[str, Any]], List[Tuple[str, Dict[str, Any]]]]:
        """
        Validate a batch of OpenAI tool_call dicts before committing/executing.

        Returns `(all_valid, feedback_tool_messages, parsed_calls)`.
        When `all_valid` is False, `feedback_tool_messages` contains one `role="tool"`
        message per call in `tool_calls` for model self-repair without executing.
        """
        if self.validator is None:
            parsed_calls = []
            for tc in tool_calls:
                fn = tc.get("function") or {}
                name = fn.get("name") or ""
                raw_args = fn.get("arguments")
                try:
                    p = (
                        json.loads(raw_args)
                        if isinstance(raw_args, str) and raw_args.strip()
                        else (raw_args if isinstance(raw_args, dict) else {})
                    )
                except Exception:
                    p = {}
                parsed_calls.append((name, p if isinstance(p, dict) else {}))
            return True, [], parsed_calls

        any_intercepted = False
        feedback_msgs: List[Dict[str, Any]] = []
        parsed_calls: List[Tuple[str, Dict[str, Any]]] = []

        for idx, tc in enumerate(tool_calls):
            fn = tc.get("function") or {}
            name = fn.get("name") or ""
            raw_args = fn.get("arguments")
            tc_id = tc.get("id") or f"call_{idx}"

            ok, parsed, err_msg, _reason = self.validator.validate_call(name, raw_args)
            if not ok:
                any_intercepted = True
                self.schema_intercepts += 1
                feedback_msgs.append(
                    {"role": "tool", "tool_call_id": tc_id, "content": err_msg}
                )
                parsed_calls.append((name, {}))
                continue

            assert parsed is not None
            if self.is_interactive:
                prev_fail = self.anti_thrash.check_duplicate_failed(name, parsed)
                if prev_fail is not None:
                    any_intercepted = True
                    self.anti_thrash_blocks += 1
                    feedback_msgs.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc_id,
                            "content": (
                                f"[OMEGA ANTI-THRASH GUARD] Blocked duplicate call to '{name}' "
                                f"with identical arguments that already failed in unchanged state "
                                f"(prior error: {prev_fail[:200]}). Change parameters, fix prerequisite "
                                f"state, try a different tool/source, or respond in text."
                            ),
                        }
                    )
                    parsed_calls.append((name, parsed))
                    continue

            sibling_note = (
                "[OMEGA] Deferred pending repair of invalid/blocked sibling call in this batch."
                if self.is_interactive
                else "[OMEGA] Arguments passed schema validation; please re-emit all required tool calls together after fixing the invalid call(s)."
            )
            feedback_msgs.append(
                {"role": "tool", "tool_call_id": tc_id, "content": sibling_note}
            )
            parsed_calls.append((name, parsed))

        return (not any_intercepted), (feedback_msgs if any_intercepted else []), parsed_calls

    def process_execution_results(
        self,
        execution_results: List[str],
        tool_call_ids: List[str],
        parsed_calls: List[Tuple[str, Dict[str, Any]]],
    ) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """
        Format executed tool outputs with clipping, ledger recording, and
        structured error-recovery diagnostics. Optionally returns a step-budget
        user reminder message when approaching `max_step_limit`.
        """
        tool_messages: List[Dict[str, Any]] = []
        any_err = False
        self.turn_executed_count += len(execution_results)

        for idx, (ex_out, tc_id) in enumerate(zip(execution_results, tool_call_ids)):
            out_clipped = clip_tool_output(ex_out)
            cname, cargs = (
                parsed_calls[idx] if idx < len(parsed_calls) else ("", {})
            )
            err_str = detect_tool_execution_error(ex_out)
            self.ledger.record(
                self.turn_idx, cname, cargs, out_clipped, err_str is not None
            )
            if err_str is not None:
                any_err = True
                self.error_recoveries += 1
                thr = self.anti_thrash.record_failure(cname, cargs, err_str)
                param_hint = (
                    self.validator.param_summaries.get(cname, "")
                    if self.validator is not None
                    else ""
                )
                diag = (
                    f"\n\n[OMEGA ERROR RECOVERY] Tool '{cname}' returned an error: {err_str[:260]}. "
                    f"Inspect the error and schema ({param_hint[:240]}) and fix the root cause or "
                    f"prerequisite state without repeating the exact same failing call."
                )
                if thr["thrashing"]:
                    diag += " Repeated similar failures detected — try a fundamentally different approach or explain the blocker."
                out_clipped = out_clipped + diag
            tool_messages.append(
                {"role": "tool", "tool_call_id": tc_id, "content": out_clipped}
            )

        if not any_err:
            self.anti_thrash.record_success()

        self.step_count += 1
        budget_msg: Optional[Dict[str, Any]] = None
        if (
            self.surface in ("web_search", "memory_query")
            and self.step_count == self.max_step_limit - 1
        ):
            budget_msg = {
                "role": "user",
                "content": (
                    "[OMEGA STEP BUDGET] You have reached the tool-step limit. "
                    "Stop calling tools on your next response and provide your final "
                    "verified answer in the exact requested format based on all gathered evidence."
                ),
            }
        return tool_messages, budget_msg

    def should_force_qa_synthesis(self) -> bool:
        return (
            self.surface in ("web_search", "memory_query")
            and self.step_count >= self.max_step_limit
        )


_SESSION_CLS = OmegaHarnessSession


class _AggregatedResponseProxy:
    """Thread-safe proxy exposing the final API response with summed repair-call token usage."""

    def __init__(
        self, raw_response: Any, total_prompt_tokens: int, total_completion_tokens: int
    ) -> None:
        self._raw = raw_response
        self.choices = raw_response.choices
        self.usage = SimpleNamespace(
            prompt_tokens=total_prompt_tokens,
            completion_tokens=total_completion_tokens,
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw, name)


def _extract_tool_call_dicts(message: Any) -> List[Dict[str, Any]]:
    raw_tcs = getattr(message, "tool_calls", None) or []
    out: List[Dict[str, Any]] = []
    for idx, tc in enumerate(raw_tcs):
        fn = getattr(tc, "function", None)
        name = getattr(fn, "name", "") if fn is not None else ""
        args = getattr(fn, "arguments", "{}") if fn is not None else "{}"
        out.append(
            {
                "id": getattr(tc, "id", None) or f"call_{idx}",
                "type": getattr(tc, "type", None) or "function",
                "function": {
                    "name": name or "",
                    "arguments": args if isinstance(args, str) else json.dumps(args or {}),
                },
            }
        )
    return out


def _sanitize_assistant_msg(message: Any) -> Dict[str, Any]:
    tcs = _extract_tool_call_dicts(message)
    content = getattr(message, "content", None)
    if tcs:
        return {
            "role": "assistant",
            "content": content if isinstance(content, str) else "",
            "tool_calls": tcs,
        }
    text = content if isinstance(content, str) and content.strip() else "(no output)"
    return {"role": "assistant", "content": text}


class OmegaFCHandler(OpenAICompletionsHandler):
    """
    OpenAI-compatible Function Calling handler running the Apache-2.0
    Omega Tool-Contract Runtime (`https://github.com/future-agi/omega/tree/816951c4`).

    Environment variables:
      - `OMEGA_API_KEY` (fallback: `OPENAI_API_KEY`): Bearer token for the OpenAI-compatible API.
      - `OMEGA_BASE_URL` (fallback: `OPENAI_BASE_URL`): Base URL for the OpenAI-compatible API.
      - `OMEGA_MODEL_NAME` (optional): Override the served model ID sent in API requests.
      - `OMEGA_HARNESS_ENABLED` (default `"1"`): Set `"0"` for matched baseline (OFF) ablation.
    """

    def __init__(
        self,
        model_name: str,
        temperature: float,
        registry_name: str,
        is_fc_model: bool,
        **kwargs: Any,
    ) -> None:
        # Defer OpenAI client construction until inference so offline `bfcl evaluate`
        # works without requiring an API key in the environment.
        super(OpenAICompletionsHandler, self).__init__(
            model_name, temperature, registry_name, is_fc_model, **kwargs
        )
        self.model_style = ModelStyle.OPENAI_COMPLETIONS
        self._client: Optional[OpenAI] = None
        self._client_lock = threading.Lock()
        self._trace_lock = threading.Lock()
        self._trace_log_path = os.getenv("OMEGA_TRACE_LOG_PATH", "").strip() or None
        self._prompt_cache_enabled = os.getenv("OMEGA_PROMPT_CACHE", "1").strip().lower() not in (
            "0",
            "false",
            "off",
            "no",
        )
        max_cost_raw = os.getenv("OMEGA_MAX_COST_USD", "").strip()
        self._max_cost_usd: Optional[float] = float(max_cost_raw) if max_cost_raw else None
        self._cumulative_cost_usd: float = 0.0
        self.harness_enabled = os.getenv("OMEGA_HARNESS_ENABLED", "1").strip().lower() not in (
            "0",
            "false",
            "off",
            "no",
        )

    def _prepare_cached_payload(
        self, model_id: str, messages: list[dict], tools: list[dict]
    ) -> tuple[list[dict], list[dict]]:
        if not self._prompt_cache_enabled or "claude" not in model_id.lower():
            return messages, tools

        def _mark_msg(msg: dict) -> dict:
            m = dict(msg)
            c = m.get("content")
            if isinstance(c, str) and c:
                m["content"] = [{"type": "text", "text": c, "cache_control": {"type": "ephemeral"}}]
            elif isinstance(c, list) and len(c) > 0:
                blocks = [dict(b) if isinstance(b, dict) else b for b in c]
                for idx in range(len(blocks) - 1, -1, -1):
                    if isinstance(blocks[idx], dict) and blocks[idx].get("type") == "text":
                        blocks[idx]["cache_control"] = {"type": "ephemeral"}
                        break
                m["content"] = blocks
            return m

        out_msgs = [dict(m) for m in messages]
        # Breakpoint 1: system prompt
        for i, m in enumerate(out_msgs):
            if m.get("role") == "system":
                out_msgs[i] = _mark_msg(m)
                break
        # Breakpoint 2: rolling conversation prefix (latest user/tool message before current tail, or last user/tool if >= 3 msgs)
        if len(out_msgs) >= 3:
            for i in range(len(out_msgs) - 1, 0, -1):
                if out_msgs[i].get("role") in ("user", "tool") and out_msgs[i].get("content"):
                    out_msgs[i] = _mark_msg(out_msgs[i])
                    break
        out_tools = [dict(t) for t in tools]
        if out_tools:
            out_tools[-1] = dict(out_tools[-1])
            out_tools[-1]["cache_control"] = {"type": "ephemeral"}
        return out_msgs, out_tools

    def _is_openrouter(self) -> bool:
        base_url = (os.getenv("OMEGA_BASE_URL") or os.getenv("OPENAI_BASE_URL") or "").lower()
        return "openrouter.ai" in base_url

    def _check_budget(self) -> None:
        if self._max_cost_usd is not None and self._cumulative_cost_usd >= self._max_cost_usd:
            raise RuntimeError(
                f"OMEGA_MAX_COST_USD budget cap reached: ${self._cumulative_cost_usd:.4f} >= ${self._max_cost_usd:.2f}"
            )

    def _record_raw_trace(
        self,
        *,
        test_id: Optional[str],
        requested_model: str,
        api_response: Any,
        latency: float,
        repair_round: int,
        request_messages: list[dict],
        request_tools: list[dict],
    ) -> Optional[str]:
        returned_model = getattr(api_response, "model", None)
        usage = getattr(api_response, "usage", None)
        cost_usd = getattr(usage, "cost", None)
        if cost_usd is None and hasattr(usage, "model_extra") and isinstance(usage.model_extra, dict):
            cost_usd = usage.model_extra.get("cost")
        ptd = getattr(usage, "prompt_tokens_details", None)
        cached_tokens = int(getattr(ptd, "cached_tokens", 0) or 0)
        cache_write_tokens = 0
        if ptd is not None:
            cache_write_tokens = int(getattr(ptd, "cache_write_tokens", 0) or 0)
            if cache_write_tokens == 0 and hasattr(ptd, "model_extra") and isinstance(ptd.model_extra, dict):
                cache_write_tokens = int(ptd.model_extra.get("cache_write_tokens", 0) or 0)
        if cost_usd is not None:
            try:
                with self._trace_lock:
                    self._cumulative_cost_usd += float(cost_usd)
            except Exception:
                pass
        if not self._trace_log_path:
            return returned_model
        choice_msg = None
        try:
            raw_msg = api_response.choices[0].message
            choice_msg = _sanitize_assistant_msg(raw_msg)
        except Exception:
            choice_msg = None
        record = {
            "ts": time.time(),
            "test_id": test_id,
            "requested_model": requested_model,
            "returned_model": returned_model,
            "repair_round": repair_round,
            "latency_s": round(float(latency), 4),
            "cost_usd": float(cost_usd) if cost_usd is not None else None,
            "usage": {
                "prompt_tokens": int(getattr(usage, "prompt_tokens", 0) or 0),
                "cached_tokens": cached_tokens,
                "cache_write_tokens": cache_write_tokens,
                "completion_tokens": int(getattr(usage, "completion_tokens", 0) or 0),
            },
            "request_tools_count": len(request_tools),
            "request_messages": request_messages,
            "response_message": choice_msg,
        }
        try:
            with self._trace_lock:
                parent = os.path.dirname(self._trace_log_path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(self._trace_log_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        except Exception:
            pass
        return returned_model

    @property
    def client(self) -> OpenAI:
        if self._client is None:
            with self._client_lock:
                if self._client is None:
                    self._client = OpenAI(**self._build_client_kwargs())
        return self._client

    @client.setter
    def client(self, value: OpenAI) -> None:
        self._client = value

    @override
    def _build_client_kwargs(self) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        api_key = os.getenv("OMEGA_API_KEY") or os.getenv("OPENAI_API_KEY")
        if api_key:
            kwargs["api_key"] = api_key
        base_url = os.getenv("OMEGA_BASE_URL") or os.getenv("OPENAI_BASE_URL")
        if base_url:
            kwargs["base_url"] = base_url
        headers_env = os.getenv("OMEGA_DEFAULT_HEADERS") or os.getenv(
            "OPENAI_DEFAULT_HEADERS"
        )
        if headers_env:
            kwargs["default_headers"] = json.loads(headers_env)
        return kwargs

    def _effective_model_name(self) -> str:
        return os.getenv("OMEGA_MODEL_NAME") or self.model_name

    #### FC methods ####

    @override
    def _pre_query_processing_FC(self, inference_data: dict, test_entry: dict) -> dict:
        inference_data["message"] = []
        inference_data["omega_test_id"] = test_entry.get("id")
        inference_data["omega_returned_models"] = []
        inference_data["omega_last_parsed_calls"] = []
        inference_data["omega_llm_steps_this_turn"] = 0
        if self.harness_enabled:
            is_interactive = bool(test_entry.get("involved_classes"))
            inference_data["omega_session"] = _SESSION_CLS(
                is_interactive=is_interactive,
                include_trace_on_long_sessions=True,
                max_step_limit=MAXIMUM_STEP_LIMIT,
            )
        else:
            inference_data["omega_session"] = None
        return inference_data

    @override
    def _compile_tools(self, inference_data: dict, test_entry: dict) -> dict:
        inference_data = super()._compile_tools(inference_data, test_entry)
        session = inference_data.get("omega_session")
        if session is not None:
            session.update_tools(inference_data["tools"])
        return inference_data

    @override
    def add_first_turn_message_FC(
        self, inference_data: dict, first_turn_message: list[dict]
    ) -> dict:
        session = inference_data.get("omega_session")
        inference_data["omega_llm_steps_this_turn"] = 0
        if session is not None:
            prepared = session.prepare_first_turn(
                inference_data.get("tools", []), first_turn_message
            )
            inference_data["message"].extend(prepared)
            return inference_data
        return super().add_first_turn_message_FC(inference_data, first_turn_message)

    @override
    def _add_next_turn_user_message_FC(
        self, inference_data: dict, user_message: list[dict]
    ) -> dict:
        session = inference_data.get("omega_session")
        inference_data["omega_llm_steps_this_turn"] = 0
        if session is not None:
            is_tool_addition = (
                len(user_message) == 1
                and user_message[0].get("content")
                == DEFAULT_USER_PROMPT_FOR_ADDITIONAL_FUNCTION_FC
            )
            prepared = session.prepare_next_turn(
                user_message, is_tool_addition_turn=is_tool_addition
            )
            inference_data["message"].extend(prepared)
            return inference_data
        return super()._add_next_turn_user_message_FC(inference_data, user_message)

    @override
    def _query_FC(self, inference_data: dict):
        messages: list[dict] = inference_data["message"]
        tools: list[dict] = inference_data.get("tools", [])
        session = inference_data.get("omega_session")
        model_id = self._effective_model_name()

        # Step-budget final no-tools synthesis guard for QA surfaces
        if session is not None and session.should_force_qa_synthesis():
            synth_messages = list(messages) + [
                {
                    "role": "user",
                    "content": (
                        "Provide your final answer now in the exact requested format "
                        "(`'answer'`, `'context'`) based on the evidence retrieved above. "
                        "Do not call any tools."
                    ),
                }
            ]
            inference_data["inference_input_log"] = {
                "message": repr(synth_messages),
                "tools": [],
            }
            self._check_budget()
            cached_synth, _ = self._prepare_cached_payload(model_id, synth_messages, [])
            synth_kwargs: dict[str, Any] = {
                "messages": cached_synth,
                "model": model_id,
            }
            if self._is_openrouter():
                synth_kwargs["extra_body"] = {"usage": {"include": True}}
            if "claude" not in model_id.lower() and "astra" not in model_id.lower() and "gpt-6" not in model_id.lower():
                synth_kwargs["temperature"] = self.temperature
            api_response, latency = self.generate_with_backoff(**synth_kwargs)
            ret_model = self._record_raw_trace(
                test_id=inference_data.get("omega_test_id"),
                requested_model=model_id,
                api_response=api_response,
                latency=latency,
                repair_round=-1,
                request_messages=synth_messages,
                request_tools=[],
            )
            if ret_model:
                inference_data.setdefault("omega_returned_models", []).append(ret_model)
            inference_data["omega_last_parsed_calls"] = []
            return api_response, latency

        max_repair_rounds = 2 if (session is not None and not session.is_interactive) else (
            10 if session is not None else 0
        )

        total_latency = 0.0
        total_prompt_tokens = 0
        total_completion_tokens = 0
        last_response: Any = None

        for repair_round in range(max_repair_rounds + 1):
            inference_data["inference_input_log"] = {
                "message": repr(messages),
                "tools": tools,
            }
            self._check_budget()
            cached_msgs, cached_tools = self._prepare_cached_payload(model_id, messages, tools)
            kwargs: dict[str, Any] = {
                "messages": cached_msgs,
                "model": model_id,
            }
            if self._is_openrouter():
                kwargs["extra_body"] = {"usage": {"include": True}}
            if "claude" not in model_id.lower() and "astra" not in model_id.lower() and "gpt-6" not in model_id.lower():
                kwargs["temperature"] = self.temperature
            if len(cached_tools) > 0:
                kwargs["tools"] = cached_tools

            api_response, call_latency = self.generate_with_backoff(**kwargs)
            ret_model = self._record_raw_trace(
                test_id=inference_data.get("omega_test_id"),
                requested_model=model_id,
                api_response=api_response,
                latency=call_latency,
                repair_round=repair_round,
                request_messages=messages,
                request_tools=tools,
            )
            if ret_model:
                inference_data.setdefault("omega_returned_models", []).append(ret_model)
            last_response = api_response
            total_latency += call_latency
            usage = getattr(api_response, "usage", None)
            total_prompt_tokens += int(getattr(usage, "prompt_tokens", 0) or 0)
            total_completion_tokens += int(getattr(usage, "completion_tokens", 0) or 0)
            inference_data["omega_llm_steps_this_turn"] = (
                inference_data.get("omega_llm_steps_this_turn", 0) + 1
            )

            choice_msg = api_response.choices[0].message
            tc_dicts = _extract_tool_call_dicts(choice_msg)

            if session is None or not tc_dicts:
                inference_data["omega_last_parsed_calls"] = []
                break

            all_valid, feedback_msgs, parsed_calls = session.validate_tool_calls(tc_dicts)
            if all_valid or repair_round >= max_repair_rounds:
                inference_data["omega_last_parsed_calls"] = parsed_calls
                break

            # Intercepted pre-commit/pre-execution: append repair feedback without executing
            messages.append(_sanitize_assistant_msg(choice_msg))
            messages.extend(feedback_msgs)

        if last_response is not None and (
            total_prompt_tokens > int(getattr(getattr(last_response, "usage", None), "prompt_tokens", 0) or 0)
            or total_completion_tokens > int(getattr(getattr(last_response, "usage", None), "completion_tokens", 0) or 0)
        ):
            last_response = _AggregatedResponseProxy(
                last_response, total_prompt_tokens, total_completion_tokens
            )
        return last_response, total_latency

    @override
    def _parse_query_response_FC(self, api_response: Any) -> dict:
        response_data = super()._parse_query_response_FC(api_response)
        self._add_reasoning_content_if_available_FC(api_response, response_data)
        return response_data

    @override
    def _add_assistant_message_FC(
        self, inference_data: dict, model_response_data: dict
    ) -> dict:
        raw_msg = model_response_data["model_responses_message_for_chat_history"]
        if isinstance(raw_msg, dict):
            inference_data["message"].append(raw_msg)
        else:
            inference_data["message"].append(_sanitize_assistant_msg(raw_msg))
        return inference_data

    @override
    def _add_execution_results_FC(
        self,
        inference_data: dict,
        execution_results: list[str],
        model_response_data: dict,
    ) -> dict:
        session = inference_data.get("omega_session")
        if session is None:
            return super()._add_execution_results_FC(
                inference_data, execution_results, model_response_data
            )
        parsed_calls = inference_data.get("omega_last_parsed_calls") or []
        tool_messages, budget_msg = session.process_execution_results(
            execution_results,
            model_response_data["tool_call_ids"],
            parsed_calls,
        )
        inference_data["message"].extend(tool_messages)
        if budget_msg is not None:
            inference_data["message"].append(budget_msg)
        return inference_data
