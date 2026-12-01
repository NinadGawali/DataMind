# DataMind reproducible research benchmark

This benchmark evaluates tabular classification pipelines with identical stratified train/test splits.

## Experimental arms
- Baselines: Logistic Regression, Decision Tree, Random Forest, and (when installed) XGBoost with train-only fitted median/mode imputation and one-hot encoding.
- Heuristic agent: the repository's deterministic profile-based encoding rules from `FeatureEngineeringAgent._recommend_strategy`.
- Gemini agent: Gemini selects an encoding strategy per categorical column from a bounded JSON schema; transformation is implemented by the benchmark, not arbitrary generated Python.

All arms use the same train/test split, feature preprocessing fitted on training data, model hyperparameters, and seeds. The target is excluded from agent prompts. Test labels are never sent to Gemini.

## Datasets
OpenML datasets are loaded via scikit-learn's OpenML interface by dataset ID. Defaults:
- Adult Census Income (OpenML data_id=1590)
- Titanic survival (OpenML data_id=40945)
- Breast Cancer Wisconsin (scikit-learn built-in numeric-only control)

Set `GEMINI_API_KEY` and `GEMINI_MODEL` to run Gemini arms. Current default is configurable; record the actual returned model identifier and package versions in output metadata.

## Run
```bash
pip install -r requirements.txt
export GEMINI_API_KEY='...'
export GEMINI_MODEL='gemini-3.8-flash'
python -m research.run_benchmark --seeds 17,42,73,101,202 --datasets adult,titanic,breast_cancer --output-dir research/results
```

To test non-LLM arms only:
```bash
python -m research.run_benchmark --skip-gemini --output-dir research/results
```

The runner writes:
- `metrics.csv`: one row per dataset/seed/arm/model
- `summary.csv`: mean and standard deviation by dataset/arm/model
- `agent_decisions.jsonl`: raw per-column agent recommendations and metadata
- `run_metadata.json`: package versions, seeds, split configuration and model ID
- `results.md`: auto-generated factual summary (only from recorded runs)

## Interpretation
The benchmark's Gemini arm evaluates LLM-guided categorical encoding with deterministic preprocessing. It does not claim Gemini trains the predictive classifier. Do not treat LLM latency as model-training time: both are measured separately. A failed or skipped Gemini call is recorded as failure and is not silently replaced by heuristic decisions.
