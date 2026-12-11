import csv

from bfcl_eval.constants.model_config import MODEL_CONFIG_MAPPING
from bfcl_eval.eval_checker.eval_runner import runner
from bfcl_eval.eval_checker.eval_runner_helper import save_eval_results


def test_leaderboard_skips_scores_for_unregistered_models(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("WANDB_BFCL_PROJECT", raising=False)
    result_dir = tmp_path / "result"
    result_dir.mkdir()
    score_dir = tmp_path / "score"
    registered_model = "google/gemma-3-1b-it"
    stale_model_dir = "old-org_unregistered-model"
    for model_dir in (registered_model.replace("/", "_"), stale_model_dir):
        save_eval_results([], 1, [{}], "simple_python", model_dir, score_dir)

    runner([registered_model.replace("/", "_")], ["simple_python"], result_dir, score_dir)

    assert stale_model_dir in capsys.readouterr().out
    with (score_dir / "data_overall.csv").open() as csv_file:
        assert [row["Model"] for row in csv.DictReader(csv_file)] == [
            MODEL_CONFIG_MAPPING[registered_model].display_name
        ]
    with (score_dir / "data_non_live.csv").open() as csv_file:
        assert next(csv.DictReader(csv_file))["Python Simple AST"] == "100.00%"
