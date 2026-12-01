# Results section template (populate only after running experiments)

## Experimental protocol
Report software versions and model identifier from run_metadata.json. State datasets, row/feature counts, target definition, exact split seeds and 80:20 stratified evaluation protocol.

## Predictive performance
Populate mean ± standard deviation for accuracy, weighted precision, weighted recall, weighted F1 and ROC-AUC from summary.csv. Distinguish all model and preprocessing combinations.

## AI-guided feature engineering
Report the per-seed Gemini decisions from agent_decisions.jsonl, successful response rate, and any model performance change relative to one-hot and DataMind heuristic arms. Do not treat a failed Gemini call as a successful fallback.

## Efficiency
Report training_seconds separately from Gemini recommendation latency_seconds. Include model API identifier and request metadata.

## Limitations
The included benchmark evaluates classification and encoding choices. It does not establish benefits for regression, all data-quality operations, or every dataset family. A model-selected transformation must be fitted on training data only to avoid leakage. State any deviations.
