"""The acceptance report never passes a metric without per-dataset evidence (evaluation/acceptance_report.py)."""
import json

from evaluation import acceptance_report as ar


def _result(tmp_path, a_correct, b_correct, n=20):
    res = {"holdout": "hx", "databases": {}, "nl2sql_by_db": {
        "a": {"answerable": n, "execution_accuracy_pct": 100.0, "result_set_accuracy_pct": 100.0 * a_correct / n},
        "b": {"answerable": n, "execution_accuracy_pct": 100.0, "result_set_accuracy_pct": 100.0 * b_correct / n}}}
    p = tmp_path / "results"
    p.mkdir(exist_ok=True)
    f = p / "hx.json"
    f.write_text(json.dumps(res))
    return str(f)


def test_a_failing_dataset_is_not_hidden_by_the_average(tmp_path):
    _text, st = ar.report(_result(tmp_path, 20, 17), min_n=15)  # 92.5 % overall, but b = 85 %
    assert st[13] == "FAIL" and st[12] == "PASS"


def test_unmeasured_metrics_and_small_samples_never_pass(tmp_path):
    text, st = ar.report(_result(tmp_path, 10, 10, n=10), min_n=15)
    assert st[13] == "INSUFFICIENT SAMPLE"
    assert st[1] == "NOT MEASURED" and "INCOMPLETE" in text


def test_wilson_interval():
    lo, hi = ar.wilson(24, 24)
    assert hi == 100.0 and 85 < lo < 90
