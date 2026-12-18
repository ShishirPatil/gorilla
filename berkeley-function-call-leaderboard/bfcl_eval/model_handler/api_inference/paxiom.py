import os
from typing import Any

from bfcl_eval.model_handler.api_inference.openai_completion import (
    OpenAICompletionsHandler,
)
from overrides import override


class PaxiomHandler(OpenAICompletionsHandler):
    @override
    def _build_client_kwargs(self) -> dict[str, Any]:
        return {
            "base_url": os.getenv("PAXIOM_BASE_URL", "https://api.paxiom.org/v1"),
            "api_key": os.getenv("PAXIOM_API_KEY"),
        }
