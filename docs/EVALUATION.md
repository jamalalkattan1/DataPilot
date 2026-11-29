# Evaluation

DataPilot is measured with **result correctness**: the rows of the generated query must equal the rows of a reference
query written by a person and checked independently. Looking similar to the reference SQL does not count. The project
reports the numbers it measured, including where it falls short.

## Results with the default model (`qwen2.5-coder:7b`, local)

**Large schema:** one 100-table banking benchmark database, 256 questions (241 answerable, 15 that should be declined), one
official run, frozen harness. The benchmark database is not included in this repository.

| Metric | Result |
|---|---|
| SQL result correctness | **160 / 241 = 66.4 %** (Wilson 95 % CI 60.2–72.1) |
| SQL execution success | 232 / 241 = 96.3 % |
| Required tables retrieved | 226 / 241 = 93.8 % |
| Retrieval recall (all needed items) | 546 / 578 = 94.5 % |
| Question intent understood | 193 / 256 = 75.4 % |
| Table meaning understood | 79 / 100 = 79.0 % |
| Column meaning understood | 616 / 628 = 98.1 % |
| Relationship recall / precision | 93.0 % / 85.7 % |

**Unseen smaller databases:** five synthetic databases built for evaluation and not used for tuning (an operations
database, plus construction, car rental, fitness and cinema), 98 answerable questions.

| Metric | Result |
|---|---|
| SQL result correctness | **85 / 98 = 86.7 %** (the operations database alone: 23 / 34 = 67.6 %) |
| SQL execution success | 96 / 98 = 98.0 % |
| Required tables retrieved | 97 / 98 = 99.0 % |
| Unanswerable questions declined | 21 / 21 |

**Reading these numbers:**
- About two in three answers on a large, complex schema are exactly right with a 7B model on a laptop. That is why DataPilot
  always shows the SQL and the rows.
- Most remaining errors are the model choosing a related but wrong table or column, not retrieval failures: the needed
  tables were retrieved in more than 93 % of cases.
- Larger local models are expected to do better. The project has not measured them.
- Results vary by a few answers between runs because model generation is not fully deterministic.

## Running the benchmarks yourself

All benchmark data in this repository is **synthetic and generated on demand**. Generated databases and results are
written under `evaluation/` and ignored by Git.

| Harness | What it measures | Model needed |
|---|---|---|
| `evaluation/banking/run_banking_eval.py` | understanding, relationships, retrieval and reference-SQL validation on a generated banking database (several naming styles) | no |
| `evaluation/universal/build_sets.py` → `run_set.py dev` | the same scorer on generated databases from many industries | no |
| `evaluation/live_llm/run_live_eval.py` | the full pipeline: question → SQL → execution → result comparison | **yes** (local Ollama) |
| `evaluation/holdout/build_holdout.py` → `run_holdout.py` | a frozen family of three synthetic banking databases, run once | yes |
| `evaluation/acceptance_report.py` | per-database metrics with confidence intervals from one result file | no |

Examples:

```bash
python evaluation/banking/run_banking_eval.py --style abbrev --seed 11 --split dev --out evaluation/banking/results/dev
python evaluation/live_llm/run_live_eval.py --suites banking-abbrev --max-questions 10
python evaluation/live_llm/run_live_eval.py --oracle      # harness self-test with reference SQL (not a model result)
```

Rules the harness enforces, and that contributions should keep:

- **Holdouts are single-use.** A run writes a *burned* marker. Re-running needs `--allow-rerun`, and such numbers must not
  be used for tuning.
- **Never tune on evaluation questions.** Fixes must be general and justified by error classes, not by individual
  questions.
- **Report counts, not only percentages,** with confidence intervals where the sample is small.
- The benchmarks were written by the same team as the engine, so they are **not an independent third-party benchmark**.
