import importlib.util
import json
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "econ_bench", Path(__file__).resolve().parents[2] / "scripts" / "econ_bench.py")
bench = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(bench)


def test_codex_usage_sums_turns_and_separates_cached_input():
    lines = [
        json.dumps({"type": "thread.started"}),
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1000, "cached_input_tokens": 600,
                                                        "output_tokens": 50, "reasoning_output_tokens": 10}}),
        "not json",
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 500, "cached_input_tokens": 400,
                                                        "output_tokens": 20}}),
    ]
    parsed = bench.codex_usage(lines)
    assert parsed["turns"] == 2
    assert parsed["usage"] == {"input_units": 500, "cache_read_units": 1000, "cache_write_units": None,
                               "output_units": 70, "reasoning_units": 10}
    assert parsed["list_price_usd"] is None


def test_codex_usage_without_reports_stays_unknown_not_zero():
    parsed = bench.codex_usage([json.dumps({"type": "turn.failed"})])
    assert parsed["turns"] == 0
    assert all(value is None for value in parsed["usage"].values())


def test_claude_usage_maps_fields_and_keeps_missing_ones_unknown():
    parsed = bench.claude_usage({"usage": {"input_tokens": 12, "cache_read_input_tokens": 3000,
                                           "cache_creation_input_tokens": 400, "output_tokens": 90,
                                           "output_tokens_details": {"thinking_tokens": 30}},
                                 "total_cost_usd": 0.42, "num_turns": 7, "is_error": False})
    assert parsed["usage"] == {"input_units": 12, "cache_read_units": 3000, "cache_write_units": 400,
                               "output_units": 90, "reasoning_units": 30}
    assert parsed["list_price_usd"] == 0.42 and parsed["turns"] == 7
    assert bench.claude_usage({})["usage"]["input_units"] is None
    assert bench.claude_usage({"usage": {"input_tokens": True}})["usage"]["input_units"] is None


def test_pytest_counts_reads_the_summary_line():
    assert bench.pytest_counts("..F\n2 passed, 1 failed in 0.3s") == {"passed": 2, "failed": 1, "error": 0}
    assert bench.pytest_counts("E\n1 error in 0.1s") == {"passed": 0, "failed": 0, "error": 1}
    assert bench.pytest_counts("") == {"passed": 0, "failed": 0, "error": 0}


def test_prompt_names_visible_tests_and_forbids_commits():
    prompt = bench.task_prompt({"statement": "Fix X.", "visible_tests": ["tests/a.py", "tests/b.py"]})
    assert "Fix X." in prompt and "python -m pytest tests/a.py tests/b.py -q" in prompt
    assert "Do not commit" in prompt


def test_frozen_tasks_have_hidden_verifiers_and_merges():
    tasks = bench.load_tasks()
    assert tasks
    for task in tasks.values():
        assert len(task["merge"]) == 40 and task["hidden_tests"]
        assert all(path.startswith("tests/") for path in task["hidden_tests"])
