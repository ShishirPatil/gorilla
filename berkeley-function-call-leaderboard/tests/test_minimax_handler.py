"""Unit tests for MiniMax handler and model configuration."""

import os
import sys
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# Because the full BFCL dependency chain is heavy (tree-sitter, etc.),
# we test the MiniMax handler at the *source-level* to avoid import issues
# in CI environments that do not have the full set of deps installed.
# ---------------------------------------------------------------------------


# ── Test 1: Handler file parses without errors ──────────────────────────────
def test_minimax_handler_syntax():
    """minimax.py must be valid Python."""
    import ast

    handler_path = os.path.join(
        os.path.dirname(__file__),
        "..",
        "bfcl_eval",
        "model_handler",
        "api_inference",
        "minimax.py",
    )
    with open(handler_path) as f:
        source = f.read()
    tree = ast.parse(source)
    # Verify the class is defined
    class_names = [
        node.name for node in ast.walk(tree) if isinstance(node, ast.ClassDef)
    ]
    assert "MiniMaxHandler" in class_names


# ── Test 2: Handler extends the correct base class ──────────────────────────
def test_minimax_handler_inherits_openai_completions():
    """MiniMaxHandler must inherit from OpenAICompletionsHandler."""
    import ast

    handler_path = os.path.join(
        os.path.dirname(__file__),
        "..",
        "bfcl_eval",
        "model_handler",
        "api_inference",
        "minimax.py",
    )
    with open(handler_path) as f:
        tree = ast.parse(f.read())
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "MiniMaxHandler":
            base_names = []
            for base in node.bases:
                if isinstance(base, ast.Name):
                    base_names.append(base.id)
                elif isinstance(base, ast.Attribute):
                    base_names.append(base.attr)
            assert "OpenAICompletionsHandler" in base_names
            break
    else:
        pytest.fail("MiniMaxHandler class not found")


# ── Test 3: Handler sets correct base_url ────────────────────────────────────
def test_minimax_handler_base_url():
    """Handler must set the MiniMax API base URL."""
    handler_path = os.path.join(
        os.path.dirname(__file__),
        "..",
        "bfcl_eval",
        "model_handler",
        "api_inference",
        "minimax.py",
    )
    with open(handler_path) as f:
        source = f.read()
    assert "https://api.minimax.io/v1" in source


# ── Test 4: Handler reads MINIMAX_API_KEY from environment ───────────────────
def test_minimax_handler_reads_api_key_env():
    """Handler must read the MINIMAX_API_KEY environment variable."""
    handler_path = os.path.join(
        os.path.dirname(__file__),
        "..",
        "bfcl_eval",
        "model_handler",
        "api_inference",
        "minimax.py",
    )
    with open(handler_path) as f:
        source = f.read()
    assert "MINIMAX_API_KEY" in source


# ── Test 5: Model config registers FC and Prompt entries ─────────────────────
def test_model_config_has_minimax_entries():
    """model_config.py must contain MiniMax-M3 and MiniMax-M2.7 entries."""
    config_path = os.path.join(
        os.path.dirname(__file__),
        "..",
        "bfcl_eval",
        "constants",
        "model_config.py",
    )
    with open(config_path) as f:
        source = f.read()
    assert '"MiniMax-M4-FC"' in source
    assert '"MiniMax-M4"' in source
    # M3 (new default)
    assert '"MiniMax-M3-FC"' in source
    assert '"MiniMax-M3"' in source
    # M2.7 still supported
    assert '"MiniMax-M2.7-FC"' in source
    assert '"MiniMax-M2.7"' in source
    # Older M2.5 entries removed
    assert '"MiniMax-M2.5-FC"' not in source
    assert '"MiniMax-M2.5":' not in source


# ── Test 6: Model config imports MiniMaxHandler ──────────────────────────────
def test_model_config_imports_minimax_handler():
    """model_config.py must import MiniMaxHandler."""
    config_path = os.path.join(
        os.path.dirname(__file__),
        "..",
        "bfcl_eval",
        "constants",
        "model_config.py",
    )
    with open(config_path) as f:
        source = f.read()
    assert "from bfcl_eval.model_handler.api_inference.minimax import MiniMaxHandler" in source


# ── Test 7: FC entry has is_fc_model=True ────────────────────────────────────
def test_model_config_fc_entry_is_fc():
    """The FC model config entry must have is_fc_model=True."""
    import ast

    config_path = os.path.join(
        os.path.dirname(__file__),
        "..",
        "bfcl_eval",
        "constants",
        "model_config.py",
    )
    with open(config_path) as f:
        source = f.read()
    # Check that the M3 FC entry has is_fc_model=True
    fc_start = source.find('"MiniMax-M3-FC"')
    fc_end = source.find("),", fc_start)
    fc_block = source[fc_start:fc_end]
    assert "is_fc_model=True" in fc_block


# ── Test 8: Prompt entry has is_fc_model=False ───────────────────────────────
def test_model_config_prompt_entry_is_not_fc():
    """The Prompt model config entry must have is_fc_model=False."""
    config_path = os.path.join(
        os.path.dirname(__file__),
        "..",
        "bfcl_eval",
        "constants",
        "model_config.py",
    )
    with open(config_path) as f:
        source = f.read()
    # Find the M3 Prompt entry (not the FC one)
    prompt_start = source.find('"MiniMax-M3":')
    if prompt_start == -1:
        pytest.fail("MiniMax-M3 prompt entry not found")
    prompt_end = source.find("),", prompt_start)
    prompt_block = source[prompt_start:prompt_end]
    assert "is_fc_model=False" in prompt_block


# ── Test 9: Supported models list includes MiniMax entries ───────────────────
def test_supported_models_includes_minimax():
    """supported_models.py must list MiniMax model IDs."""
    models_path = os.path.join(
        os.path.dirname(__file__),
        "..",
        "bfcl_eval",
        "constants",
        "supported_models.py",
    )
    with open(models_path) as f:
        source = f.read()
    assert '"MiniMax-M4-FC"' in source
    assert '"MiniMax-M4"' in source
    # M3 (new default)
    assert '"MiniMax-M3-FC"' in source
    assert '"MiniMax-M3"' in source
    # M2.7 still supported
    assert '"MiniMax-M2.7-FC"' in source
    assert '"MiniMax-M2.7"' in source
    assert '"MiniMax-M2.7-highspeed-FC"' in source
    assert '"MiniMax-M2.7-highspeed"' in source
    # Older M2.5 entries removed
    assert '"MiniMax-M2.5-FC"' not in source
    assert '"MiniMax-M2.5"' not in source


# ── Test 10: SUPPORTED_MODELS.md documents MiniMax ───────────────────────────
def test_supported_models_md_documents_minimax():
    """SUPPORTED_MODELS.md must have MiniMax rows."""
    md_path = os.path.join(
        os.path.dirname(__file__),
        "..",
        "SUPPORTED_MODELS.md",
    )
    with open(md_path) as f:
        content = f.read()
    assert "MiniMax-M4" in content
    assert "MiniMax-M4-FC" in content
    assert "MiniMax-M3" in content
    assert "MiniMax-M3-FC" in content
    assert "MiniMax-M2.7" in content
    assert "MiniMax-M2.7-FC" in content
    assert "MiniMax-M2.7-highspeed" in content
    assert "MiniMax-M2.7-highspeed-FC" in content
    assert "| MiniMax" in content


# ── Test 11: Model config specifies correct org ─────────────────────────────
def test_model_config_org_is_minimax():
    """Model config org field should be 'MiniMax'."""
    config_path = os.path.join(
        os.path.dirname(__file__),
        "..",
        "bfcl_eval",
        "constants",
        "model_config.py",
    )
    with open(config_path) as f:
        source = f.read()
    fc_start = source.find('"MiniMax-M3-FC"')
    fc_end = source.find("),", fc_start)
    fc_block = source[fc_start:fc_end]
    assert 'org="MiniMax"' in fc_block


# ── Test 12: Model config uses MiniMaxHandler ────────────────────────────────
def test_model_config_uses_minimax_handler():
    """Model config entries must reference MiniMaxHandler."""
    config_path = os.path.join(
        os.path.dirname(__file__),
        "..",
        "bfcl_eval",
        "constants",
        "model_config.py",
    )
    with open(config_path) as f:
        source = f.read()
    fc_start = source.find('"MiniMax-M3-FC"')
    fc_end = source.find("),", fc_start)
    fc_block = source[fc_start:fc_end]
    assert "model_handler=MiniMaxHandler" in fc_block


@pytest.mark.parametrize("is_fc", [True, False])
def test_m4_runtime_uses_minimax_credentials_and_model(monkeypatch, is_fc):
    from bfcl_eval.model_handler.api_inference.minimax import MiniMaxHandler

    monkeypatch.setenv("OPENAI_API_KEY", "unrelated-provider-fixture")
    monkeypatch.setenv("MINIMAX_API_KEY", "test-minimax")
    monkeypatch.setenv("MINIMAX_BASE_URL", "https://api.minimax.cn/v1")
    handler = MiniMaxHandler("MiniMax-M4", 1.0, "MiniMax-M4-FC" if is_fc else "MiniMax-M4", is_fc)
    data = {"message": [{"role": "user", "content": "Hello"}], "tools": [
        {"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}
    ]}
    try:
        assert str(handler.client.base_url).rstrip("/") == "https://api.minimax.cn/v1"
        with patch.object(handler.client.chat.completions, "create") as create:
            (handler._query_FC if is_fc else handler._query_prompting)(data)
        assert create.call_args.kwargs["model"] == "MiniMax-M4"
        assert ("tools" in create.call_args.kwargs) == is_fc
    finally:
        handler.client.close()


# ── Test 14: Model config has pricing info ───────────────────────────────────
@pytest.mark.parametrize("minimax_key", [None, "   "])
def test_m4_requires_its_own_credentials(monkeypatch, minimax_key):
    from bfcl_eval.model_handler.api_inference.minimax import MiniMaxHandler

    monkeypatch.setenv("OPENAI_API_KEY", "unrelated-provider-fixture")
    if minimax_key is None:
        monkeypatch.delenv("MINIMAX_API_KEY", raising=False)
    else:
        monkeypatch.setenv("MINIMAX_API_KEY", minimax_key)

    with pytest.raises(ValueError, match="MINIMAX_API_KEY"):
        MiniMaxHandler("MiniMax-M4", 0.001, "MiniMax-M4-FC", True)


@pytest.mark.parametrize(
    "model,expected", [("MiniMax-M3", (0.30, 1.20)), ("MiniMax-M4", (0.80, 3.10))]
)
def test_model_config_has_standard_pricing(model, expected):
    """Both evaluation modes must use the documented standard input and output rates."""
    import ast
    from pathlib import Path

    config_path = (
        Path(__file__).resolve().parents[1]
        / "bfcl_eval"
        / "constants"
        / "model_config.py"
    )
    module = ast.parse(config_path.read_text())
    registry = next(
        node.value
        for node in module.body
        if isinstance(node, ast.Assign)
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id == "api_inference_model_map"
    )
    configs = {key.value: value for key, value in zip(registry.keys, registry.values)}
    for name in (model, model + "-FC"):
        prices = {
            arg.arg: ast.literal_eval(arg.value)
            for arg in configs[name].keywords
            if arg.arg in ("input_price", "output_price")
        }
        assert (prices["input_price"], prices["output_price"]) == expected


# ── Test 15: M3 entries appear before M2.7 in model config ──────────────────
def test_m3_before_m27_in_model_config():
    """M3 entries must appear before M2.7 entries in model_config.py."""
    config_path = os.path.join(
        os.path.dirname(__file__),
        "..",
        "bfcl_eval",
        "constants",
        "model_config.py",
    )
    with open(config_path) as f:
        source = f.read()
    m3_pos = source.find('"MiniMax-M3-FC"')
    m27_pos = source.find('"MiniMax-M2.7-FC"')
    assert m3_pos != -1, "M3 entry not found"
    assert m27_pos != -1, "M2.7 entry not found"
    assert m3_pos < m27_pos, "M3 should appear before M2.7"


# ── Test 16: M3 entries appear before M2.7 in supported models ──────────────
def test_m3_before_m27_in_supported_models():
    """M3 entries must appear before M2.7 entries in supported_models.py."""
    models_path = os.path.join(
        os.path.dirname(__file__),
        "..",
        "bfcl_eval",
        "constants",
        "supported_models.py",
    )
    with open(models_path) as f:
        source = f.read()
    m3_pos = source.find('"MiniMax-M3-FC"')
    m27_pos = source.find('"MiniMax-M2.7-FC"')
    assert m3_pos != -1, "M3 entry not found"
    assert m27_pos != -1, "M2.7 entry not found"
    assert m3_pos < m27_pos, "M3 should appear before M2.7"


# ── Test 17: M2.7-highspeed entries exist in model config ────────────────────
def test_m27_highspeed_in_model_config():
    """model_config.py must contain M2.7-highspeed entries."""
    config_path = os.path.join(
        os.path.dirname(__file__),
        "..",
        "bfcl_eval",
        "constants",
        "model_config.py",
    )
    with open(config_path) as f:
        source = f.read()
    assert '"MiniMax-M2.7-highspeed-FC"' in source
    assert '"MiniMax-M2.7-highspeed"' in source


# ── Test 18: Older M2.5/M2.1/M2/M1 models are removed ───────────────────────
def test_older_models_removed():
    """model_config.py and supported_models.py must not contain M2.5/M2.1/M2/M1."""
    config_path = os.path.join(
        os.path.dirname(__file__),
        "..",
        "bfcl_eval",
        "constants",
        "model_config.py",
    )
    with open(config_path) as f:
        config_source = f.read()
    models_path = os.path.join(
        os.path.dirname(__file__),
        "..",
        "bfcl_eval",
        "constants",
        "supported_models.py",
    )
    with open(models_path) as f:
        models_source = f.read()
    for legacy in ("MiniMax-M2.5", "MiniMax-M2.1", "MiniMax-M2\"", "MiniMax-M1"):
        assert legacy not in config_source, f"{legacy} should be removed from model_config.py"
        assert legacy not in models_source, f"{legacy} should be removed from supported_models.py"
