import os

from bfcl_eval.model_handler.api_inference.openai_completion import (
    OpenAICompletionsHandler,
)


class MiniMaxHandler(OpenAICompletionsHandler):
    def _build_client_kwargs(self):
        return {
            "base_url": os.getenv("MINIMAX_BASE_URL", "https://api.minimax.io/v1"),
            "api_key": os.getenv("MINIMAX_API_KEY"),
        }
