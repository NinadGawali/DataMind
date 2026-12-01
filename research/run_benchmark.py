"""Leakage-conscious, reproducible benchmark for DataMind's encoding agents."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import time
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

import numpy as np
import pandas as pd
import sklearn
from sklearn.datasets import load_breast_cancer
from sklearn.compose import ColumnTransformer
from sklearn.preprocessing import OneHotEncoder, StandardScaler, LabelEncoder
from sklearn.impute import SimpleImputer
from sklearn.pipeline import Pipeline
from sklearn.model_selection import train_test_split
from sklearn.metrics import accuracy_score, precision_score, recall_score, f1_score, roc_auc_score, balanced_accuracy_score
from sklearn.linear_model import LogisticRegression
from sklearn.tree import DecisionTreeClassifier
from sklearn.ensemble import RandomForestClassifier

from research.agent import gemini_recommendations
from agents.feature_engineering_agent import FeatureEngineeringAgent
from sklearn.base import BaseEstimator, TransformerMixin, clone
from scipy.stats import t, wilcoxon

try:
    from xgboost import XGBClassifier
except ImportError:
    XGBClassifier = None


def load_dataset(name: str) -> tuple[pd.DataFrame, str]:
    if name == "breast_cancer":
        bunch = load_breast_cancer(as_frame=True)
        df = bunch.frame.copy()
        return df, "target"
    if name == "adult":
        from sklearn.datasets import fetch_openml
        bunch = fetch_openml(data_id=1590, as_frame=True, parser="auto")
        df = bunch.frame.copy().replace("?", np.nan)
        target = "class" if "class" in df.columns else str(bunch.target.name)
        return df, target
    if name == "titanic":
        from sklearn.datasets import fetch_openml
        bunch = fetch_openml(data_id=40945, as_frame=True, parser="auto")
        df = bunch.frame.copy().replace("?", np.nan)
        target = "survived" if "survived" in df.columns else str(bunch.target.name)
        excluded = [col for col in ["boat", "body"] if col in df.columns]
        df = df.drop(columns=excluded)
        return df, target
    raise ValueError(f"Unknown dataset: {name}")


class FrequencyEncoder(BaseEstimator, TransformerMixin):
    """Train-fitted frequency encoder; unseen categories map to zero."""
    def fit(self, x, y=None):
        values = pd.Series(np.asarray(x).ravel()).astype("string").fillna("Missing")
        self.mapping_ = values.value_counts(normalize=True).to_dict()
        return self

    def transform(self, x):
        values = pd.Series(np.asarray(x).ravel()).astype("string").fillna("__MISSING__")
        return values.map(self.mapping_).fillna(0.0).to_numpy(dtype=float).reshape(-1, 1)


class FactorizeEncoder(BaseEstimator, TransformerMixin):
    """Leakage-safe train-fitted equivalent of DataMind string factorization."""
    def fit(self, x, y=None):
        values = pd.Series(np.asarray(x).ravel()).astype("string").fillna("Missing")
        categories = sorted(values.unique().tolist())
        self.mapping_ = {value: index for index, value in enumerate(categories)}
        return self

    def transform(self, x):
        values = pd.Series(np.asarray(x).ravel()).astype("string").fillna("Missing")
        encoded = values.map(self.mapping_).fillna(-1).to_numpy(dtype=int)
        return encoded.reshape(-1, 1)

class HashEncoder(BaseEstimator, TransformerMixin):
    """Stable MD5 bucket encoder matching the project existing strategy."""
    def fit(self, x, y=None):
        return self

    def transform(self, x):
        import hashlib
        values = pd.Series(np.asarray(x).ravel()).astype("string").fillna("__MISSING__")
        hashed = [int(hashlib.md5(value.encode("utf-8")).hexdigest(), 16) % 16 for value in values]
        return np.asarray(hashed, dtype=float).reshape(-1, 1)

def make_preprocessor(X_train: pd.DataFrame, choices: dict | None = None) -> ColumnTransformer:
    requested = [c for c in (choices or {}).keys() if c in X_train.columns]
    categorical = list(dict.fromkeys(
        requested + [c for c in X_train.select_dtypes(include=["object", "category", "bool"]).columns.tolist()
                     if c not in requested]
    ))
    numeric = [c for c in X_train.select_dtypes(include=["number"]).columns.tolist() if c not in categorical]
    transformers = []
    if numeric:
        num = Pipeline([("imputer", SimpleImputer(strategy="median")), ("scale", StandardScaler())])
        transformers.append(("numeric", num, numeric))
    for col in categorical:
        strategy = (choices or {}).get(col, "one_hot")
        if strategy == "one_hot":
            enc = OneHotEncoder(handle_unknown="ignore")
            pipe = Pipeline([("imputer", SimpleImputer(strategy="most_frequent")), ("encode", enc)])
        elif strategy == "label":
            pipe = Pipeline([("encode", FactorizeEncoder())])
        elif strategy == "frequency":
            # Fitted on training rows only; unknown test categories map to zero.
            pipe = Pipeline([("encode", FrequencyEncoder())])
        elif strategy == "hashing":
            pipe = Pipeline([("encode", HashEncoder())])
        else:
            raise ValueError(f"Unsupported encoding: {strategy}")
        transformers.append((f"cat_{col}", pipe, [col]))
    return ColumnTransformer(transformers, remainder="drop")


def models():
    result = {
        "logistic_regression": LogisticRegression(max_iter=2000, random_state=42),
        "decision_tree": DecisionTreeClassifier(random_state=42),
        "random_forest": RandomForestClassifier(n_estimators=200, random_state=42, n_jobs=-1),
    }
    if XGBClassifier is not None:
        result["xgboost"] = XGBClassifier(n_estimators=200, max_depth=4, learning_rate=0.05,
                                           subsample=0.9, colsample_bytree=0.9, random_state=42,
                                           eval_metric="logloss", n_jobs=-1)
    return result


def evaluate(df: pd.DataFrame, target: str, dataset: str, seed: int, arm: str,
             choices: dict | None, model_name: str, estimator) -> dict:
    X = df.drop(columns=[target])
    y = df[target]
    # The same row indices are used for all arms for a given dataset/seed.
    X_train, X_test, y_train, y_test = train_test_split(
        X, y, test_size=0.2, random_state=seed, stratify=y
    )
    if model_name == "xgboost":
        target_encoder = LabelEncoder()
        y_train = target_encoder.fit_transform(y_train.astype(str))
        y_test = target_encoder.transform(y_test.astype(str))
    pre = make_preprocessor(X_train, choices)
    pipe = Pipeline([("preprocess", pre), ("model", clone(estimator))])
    start = time.perf_counter()
    pipe.fit(X_train, y_train)
    train_seconds = time.perf_counter() - start
    pred = pipe.predict(X_test)
    try:
        proba = pipe.predict_proba(X_test)
        auc = roc_auc_score(y_test, proba[:, 1]) if proba.shape[1] == 2 else roc_auc_score(y_test, proba, multi_class="ovr", average="weighted")
    except Exception:
        auc = float("nan")
    return {
        "dataset": dataset, "seed": seed, "arm": arm, "model": model_name,
        "accuracy": accuracy_score(y_test, pred),
        "precision_weighted": precision_score(y_test, pred, average="weighted", zero_division=0),
        "recall_weighted": recall_score(y_test, pred, average="weighted", zero_division=0),
        "f1_weighted": f1_score(y_test, pred, average="weighted", zero_division=0),
        "precision_macro": precision_score(y_test, pred, average="macro", zero_division=0),
        "recall_macro": recall_score(y_test, pred, average="macro", zero_division=0),
        "f1_macro": f1_score(y_test, pred, average="macro", zero_division=0),
        "balanced_accuracy": balanced_accuracy_score(y_test, pred),
        "roc_auc_ovr": auc, "training_seconds": train_seconds,
        "feature_count_after_preprocessing": int(pipe.named_steps["preprocess"].transform(X_train.iloc[:1]).shape[1]),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--datasets", default="adult,titanic,breast_cancer")
    parser.add_argument("--seeds", default="13,17,29,42,57,73,89,101,131,202")
    parser.add_argument("--output-dir", default="research/results")
    parser.add_argument("--skip-gemini", action="store_true")
    args = parser.parse_args()
    out = Path(args.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    seeds = [int(x) for x in args.seeds.split(",")]
    rows, audits = [], []
    dataset_meta = {}
    feature_agent = FeatureEngineeringAgent()
    for name in args.datasets.split(","):
        df, target = load_dataset(name)
        if df[target].isna().any():
            df = df.loc[df[target].notna()].copy()
        dataset_hash = hashlib.sha256(pd.util.hash_pandas_object(df, index=True).values.tobytes()).hexdigest()
        dataset_meta[name] = {
            "rows": len(df), "columns": len(df.columns), "target": target,
            "dataframe_sha256": dataset_hash,
            "excluded_post_outcome_features": ["boat", "body"] if name == "titanic" else []
        }
        for seed in seeds:
            X_train, _, _, _ = train_test_split(df.drop(columns=[target]), df[target], test_size=0.2,
                                                  random_state=seed, stratify=df[target])
            candidate_cols = feature_agent._candidate_columns(X_train)
            profiles = [feature_agent._column_profile(X_train, col) for col in candidate_cols]
            heuristic = {p["column"]: feature_agent._recommend_strategy(p) for p in profiles}
            arms = [("baseline_standard", None)]
            if profiles:
                arms.append(("datamind_heuristic", heuristic))
            if not args.skip_gemini and profiles:
                start = time.perf_counter()
                try:
                    decisions, audit = gemini_recommendations(profiles)
                    latency = time.perf_counter() - start
                    audits.append({"dataset": name, "seed": seed, "status": "success",
                                   "latency_seconds": latency, **audit})
                    arms.append(("gemini_guided", decisions))
                except Exception as exc:
                    audits.append({"dataset": name, "seed": seed, "status": "failed",
                                   "error": str(exc), "latency_seconds": time.perf_counter() - start})
            elif not profiles:
                audits.append({"dataset": name, "seed": seed, "status": "not_applicable",
                               "reason": "No candidate feature columns in training split."})
            elif args.skip_gemini:
                audits.append({"dataset": name, "seed": seed, "status": "skipped",
                               "reason": "Gemini arm disabled by --skip-gemini."})
            for arm, choices in arms:
                for model_name, estimator in models().items():
                    try:
                        rows.append(evaluate(df, target, name, seed, arm, choices, model_name, estimator))
                    except Exception as exc:
                        rows.append({"dataset": name, "seed": seed, "arm": arm, "model": model_name, "error": str(exc)})
    metrics = pd.DataFrame(rows)
    metrics.to_csv(out / "metrics.csv", index=False)
    valid = metrics[metrics.get("accuracy").notna()] if "accuracy" in metrics else pd.DataFrame()
    if not valid.empty:
        summary = valid.groupby(["dataset", "arm", "model"]).agg(
            accuracy_mean=("accuracy", "mean"), accuracy_std=("accuracy", "std"),
            f1_mean=("f1_weighted", "mean"), f1_std=("f1_weighted", "std"),
            f1_macro_mean=("f1_macro", "mean"), f1_macro_std=("f1_macro", "std"),
            balanced_accuracy_mean=("balanced_accuracy", "mean"),
            auc_mean=("roc_auc_ovr", "mean"), auc_std=("roc_auc_ovr", "std"),
            training_seconds_mean=("training_seconds", "mean")
        ).reset_index()
        summary.to_csv(out / "summary.csv", index=False)
        # Paired statistical comparison over matched seeds (same split for each arm).
        comparisons = []
        for dataset_name in sorted(valid["dataset"].unique()):
            for model_name in sorted(valid["model"].unique()):
                subset = valid[(valid["dataset"] == dataset_name) & (valid["model"] == model_name)]
                wide = subset.pivot(index="seed", columns="arm", values="f1_weighted")
                for reference in ["baseline_standard", "datamind_heuristic"]:
                    if "gemini_guided" not in wide.columns or reference not in wide.columns:
                        continue
                    paired = wide[["gemini_guided", reference]].dropna()
                    diffs = (paired["gemini_guided"] - paired[reference]).to_numpy(dtype=float)
                    if len(diffs) == 0:
                        continue
                    mean_delta = float(np.mean(diffs))
                    if len(diffs) > 1:
                        sem = float(np.std(diffs, ddof=1) / np.sqrt(len(diffs)))
                        margin = float(t.ppf(0.975, df=len(diffs) - 1) * sem)
                        ci_low, ci_high = mean_delta - margin, mean_delta + margin
                    else:
                        ci_low, ci_high = float("nan"), float("nan")
                    try:
                        p_value = float(wilcoxon(diffs, alternative="two-sided", method="auto").pvalue)
                    except ValueError:
                        p_value = 1.0
                    comparisons.append({
                        "dataset": dataset_name, "model": model_name,
                        "comparison": f"gemini_guided_vs_{reference}", "n_pairs": len(diffs),
                        "mean_f1_delta": mean_delta, "ci95_low": ci_low,
                        "ci95_high": ci_high, "wilcoxon_p_value": p_value
                    })
        comparison_frame = pd.DataFrame(comparisons)
        if not comparison_frame.empty:
            # Holm step-down correction across the reported paired tests.
            order = comparison_frame["wilcoxon_p_value"].sort_values().index.tolist()
            adjusted = {}
            total = len(order)
            running_max = 0.0
            for rank, idx in enumerate(order):
                candidate = min(1.0, (total - rank) * float(comparison_frame.loc[idx, "wilcoxon_p_value"]))
                running_max = max(running_max, candidate)
                adjusted[idx] = running_max
            comparison_frame["wilcoxon_p_holm"] = pd.Series(adjusted)
        comparison_frame.to_csv(out / "paired_comparisons.csv", index=False)
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        for dataset_name, data in summary.groupby("dataset"):
            pivot = data.pivot(index="model", columns="arm", values="f1_mean")
            ax = pivot.plot(kind="bar", figsize=(10, 5))
            ax.set_title(f"Weighted F1 comparison - {dataset_name}")
            ax.set_ylabel("Weighted F1 (mean across seeds)")
            ax.set_xlabel("Classifier")
            ax.set_ylim(0, 1)
            plt.tight_layout()
            plt.savefig(out / f"{dataset_name}_f1_comparison.png", dpi=180)
            plt.close()
    (out / "agent_decisions.jsonl").write_text("".join(json.dumps(x, default=str) + "\n" for x in audits))
    try:
        lg_version = version("langchain-google-genai")
    except Exception:
        lg_version = "not-installed"
    package_versions = {}
    for package in ["numpy", "pandas", "scipy", "scikit-learn", "xgboost", "matplotlib", "google-genai", "pydantic-settings", "langchain-google-genai"]:
        try:
            package_versions[package] = version(package)
        except PackageNotFoundError:
            continue
    metadata = {
        "python": platform.python_version(), "platform": platform.platform(),
        "pandas": pd.__version__, "numpy": np.__version__, "scikit_learn": sklearn.__version__,
        "langchain_google_genai": lg_version, "gemini_model": os.getenv("GEMINI_MODEL", "gemini-3.8-flash"),
        "package_versions": package_versions,
        "github_sha": os.getenv("GITHUB_SHA", "not-provided"),
        "seeds": seeds, "test_size": 0.2, "stratified": True, "datasets": dataset_meta,
        "protocol": "train-only preprocessing; identical stratified splits by dataset/seed; target excluded from LLM profiles",
        "model_selection": "fixed hyperparameters; no test-set tuning",
        "dataset_sources": {"adult": "OpenML data_id=1590", "titanic": "OpenML data_id=40945", "breast_cancer": "scikit-learn load_breast_cancer"},
        "agent_status_counts": {status: sum(1 for item in audits if item.get("status") == status)
                                for status in sorted({item.get("status", "unknown") for item in audits})},
    }
    (out / "run_metadata.json").write_text(json.dumps(metadata, indent=2))
    if not valid.empty:
        best = summary.sort_values("f1_mean", ascending=False).groupby("dataset").head(1)
        lines = ["# Automatically generated benchmark results", "",
                 "This report is generated only from successful recorded experimental runs.", "",
                 "## Best mean F1 by dataset", "",
                 best.to_string(index=False), "",
                 "## Reproducibility", "",
                 f"- Seeds: {seeds}", "- Test fraction: 0.20 (stratified)", "- Metric aggregation: mean and standard deviation across seeds.",
                 "- Raw observations: metrics.csv", "- Agent audit: agent_decisions.jsonl", "- Paired tests and confidence intervals: paired_comparisons.csv", "- Plots: *_f1_comparison.png", ""]
        (out / "results.md").write_text("\n".join(lines))
    else:
        (out / "results.md").write_text("# No successful model runs recorded. Inspect metrics.csv for errors.\n")


if __name__ == "__main__":
    main()
