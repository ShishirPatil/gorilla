import os
from typing import Any

from bfcl_eval.model_handler.api_inference.openai_completion import (
    OpenAICompletionsHandler,
)
from overrides import override


class CorinAPIHandler(OpenAICompletionsHandler):
    """OpenAI-compatible function-calling handler for Corin Memory Router API."""

    @override
    def _build_client_kwargs(self) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "base_url": os.getenv("CORIN_API_BASE", "https://api.corin.ai/v1"),
        }
        if api_key := os.getenv("CORIN_API_KEY"):
            kwargs["api_key"] = api_key
        return kwargs

    @override
    def _parse_query_response_prompting(self, api_response: Any) -> dict:
        response_data = super()._parse_query_response_prompting(api_response)
        self._add_reasoning_content_if_available_prompting(api_response, response_data)
        return response_data

    @override
    def _parse_query_response_FC(self, api_response: Any) -> dict:
        response_data = super()._parse_query_response_FC(api_response)
        self._add_reasoning_content_if_available_FC(api_response, response_data)
        return response_data
