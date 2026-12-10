import os

from bfcl_eval.model_handler.api_inference.openai_completion import (
    OpenAICompletionsHandler,
)


class MiniMaxHandler(OpenAICompletionsHandler):
    def _build_client_kwargs(self):
        api_key = os.getenv("MINIMAX_API_KEY", "").strip()
        if not api_key:
            raise ValueError("Set MINIMAX_API_KEY to run a MiniMax evaluation.")

        return {
            "base_url": os.getenv("MINIMAX_BASE_URL", "https://api.minimax.io/v1"),
            "api_key": api_key,
        }
