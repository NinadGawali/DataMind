# DataMind reproducible research benchmark

This benchmark evaluates tabular classification pipelines with identical stratified train/test splits.

## Experimental arms
- Standard baseline: Logistic Regression, Decision Tree, Random Forest, and XGBoost with train-only median/mode imputation, scaling of numeric features, and one-hot encoding of categorical features.
- Heuristic agent: the repository's deterministic profile-based encoding rules from `FeatureEngineeringAgent._recommend_strategy`.
- Gemini agent: Gemini selects an encoding strategy per candidate feature column from a bounded JSON schema; transformation is implemented by the benchmark, not arbitrary generated Python. Candidate selection and the deterministic baseline call DataMind's actual FeatureEngineeringAgent methods.

All arms use the same train/test split, feature preprocessing fitted on training data, model hyperparameters, and seeds. The target is excluded from agent prompts. Test labels are never sent to Gemini. For Titanic, `boat` and `body` are excluded because the source dataset includes these outcome-adjacent fields, which can leak survival information.

## Datasets
OpenML datasets are loaded via scikit-learn's OpenML interface by dataset ID. Defaults:
- Adult Census Income (OpenML data_id=1590)
- Titanic survival (OpenML data_id=40945; post-outcome `boat` and `body` fields excluded)
- Breast Cancer Wisconsin (scikit-learn built-in numeric-only control)

Set `GEMINI_API_KEY` and `GEMINI_MODEL` to run Gemini arms. Current default is configurable; record the actual returned model identifier and package versions in output metadata.

## Run
```bash
pip install -r research/requirements.txt
export GEMINI_API_KEY='...'
export GEMINI_MODEL='gemini-3.8-flash'
python -m research.run_benchmark --seeds 13,17,29,42,57,73,89,101,131,202 --datasets adult,titanic,breast_cancer --output-dir research/results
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

## Run on GitHub Actions

1. Add a repository Actions secret named `GEMINI_API_KEY` (never commit the key).
2. Merge the benchmark branch into `main` so the manual workflow is available on the default branch.
3. Open **Actions → DataMind research benchmark → Run workflow**.
4. Keep the default datasets and seeds for the first complete run, then download the `datamind-research-results` artifact.

The run produces paired 95% t-confidence intervals and Wilcoxon signed-rank p-values in `paired_comparisons.csv`. With five fixed seeds these are exploratory rather than definitive inferential claims; report the number of paired seeds and avoid overstating significance. The benchmark measures the model training pipeline and Gemini recommendation latency separately.


The default ten-seed design supports a more informative paired comparison than a five-seed pilot. It is still a repeated holdout design, not k-fold cross-validation; the fixed random seeds are part of the experiment protocol and are recorded in metadata.
