"""Leakage-conscious, reproducible benchmark for DataMind's encoding agents."""
from __future__ import annotations

import argparse
import json
import os
import platform
import time
from pathlib import Path

import numpy as np
import pandas as pd
import sklearn
from sklearn.datasets import load_breast_cancer
from sklearn.compose import ColumnTransformer
from sklearn.preprocessing import OneHotEncoder, StandardScaler, OrdinalEncoder
from sklearn.impute import SimpleImputer
from sklearn.pipeline import Pipeline
from sklearn.model_selection import train_test_split
from sklearn.metrics import accuracy_score, precision_score, recall_score, f1_score, roc_auc_score
from sklearn.linear_model import LogisticRegression
from sklearn.tree import DecisionTreeClassifier
from sklearn.ensemble import RandomForestClassifier

from research.agent import gemini_recommendations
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
        df = bunch.frame.copy()
        target = "class" if "class" in df.columns else str(bunch.target.name)
        return df, target
    if name == "titanic":
        from sklearn.datasets import fetch_openml
        bunch = fetch_openml(data_id=40945, as_frame=True, parser="auto")
        df = bunch.frame.copy()
        target = "survived" if "survived" in df.columns else str(bunch.target.name)
        return df, target
    raise ValueError(f"Unknown dataset: {name}")


def profile_columns(train: pd.DataFrame, columns: list[str]) -> list[dict]:
    result = []
    for col in columns:
        s = train[col]
        counts = s.astype("string").fillna("__MISSING__").value_counts()
        result.append({
            "column": col,
            "dtype": str(s.dtype),
            "unique_count": int(s.nunique(dropna=True)),
            "unique_ratio": round(float(s.nunique(dropna=True) / max(len(s), 1)), 5),
            "missing_rate": round(float(s.isna().mean()), 5),
            "top_value_share": round(float(counts.iloc[0] / max(len(s), 1)), 5) if len(counts) else 0,
            "sample_values": [str(x)[:60] for x in counts.index[:5]],
        })
    return result


def heuristic_choice(profile: dict) -> str:
    n = profile["unique_count"]
    ratio = profile["unique_ratio"]
    top = profile["top_value_share"] * 100
    name = profile["column"].lower()
    if n <= 2:
        return "one_hot"
    if any(t in name for t in ["rank", "grade", "level", "tier", "size", "priority", "severity"]):
        return "ordinal"
    if n <= 8 and ratio <= 0.08:
        return "one_hot"
    if n <= 25 and top >= 35:
        return "frequency"
    if n > 25:
        return "frequency"
    if profile["dtype"].lower() in {"object", "category", "string"} and n <= 12:
        return "one_hot"
    return "ordinal"


class FrequencyEncoder(BaseEstimator, TransformerMixin):
    """Train-fitted frequency encoder; unseen categories map to zero."""
    def fit(self, x, y=None):
        values = pd.Series(np.asarray(x).ravel()).astype("string").fillna("__MISSING__")
        self.mapping_ = values.value_counts(normalize=True).to_dict()
        return self

    def transform(self, x):
        values = pd.Series(np.asarray(x).ravel()).astype("string").fillna("__MISSING__")
        return values.map(self.mapping_).fillna(0.0).to_numpy(dtype=float).reshape(-1, 1)


class HashEncoder(BaseEstimator, TransformerMixin):
    """Stable MD5 bucket encoder matching the project existing strategy."""
    def fit(self, x, y=None):
        return self

    def transform(self, x):
        import hashlib
        values = pd.Series(np.asarray(x).ravel()).astype("string").fillna("__MISSING__")
        hashed = [int(hashlib.md5(value.encode("utf-8")).hexdigest(), 16) % 32 for value in values]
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
        elif strategy == "ordinal":
            enc = OrdinalEncoder(handle_unknown="use_encoded_value", unknown_value=-1)
            pipe = Pipeline([("imputer", SimpleImputer(strategy="most_frequent")), ("encode", enc)])
        elif strategy == "frequency":
            # Fitted on training rows only; unknown test categories map to zero.
            pipe = Pipeline([("imputer", SimpleImputer(strategy="most_frequent")), ("encode", FrequencyEncoder())])
        elif strategy == "hashing":
            pipe = Pipeline([("imputer", SimpleImputer(strategy="most_frequent")), ("encode", HashEncoder())])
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
        "roc_auc_ovr": auc, "training_seconds": train_seconds,
        "feature_count_after_preprocessing": int(pipe.named_steps["preprocess"].transform(X_train.iloc[:1]).shape[1]),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--datasets", default="adult,titanic,breast_cancer")
    parser.add_argument("--seeds", default="17,42,73,101,202")
    parser.add_argument("--output-dir", default="research/results")
    parser.add_argument("--skip-gemini", action="store_true")
    args = parser.parse_args()
    out = Path(args.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    seeds = [int(x) for x in args.seeds.split(",")]
    rows, audits = [], []
    dataset_meta = {}
    for name in args.datasets.split(","):
        df, target = load_dataset(name)
        if df[target].isna().any():
            df = df.loc[df[target].notna()].copy()
        dataset_meta[name] = {"rows": len(df), "columns": len(df.columns), "target": target}
        for seed in seeds:
            X_train, _, _, _ = train_test_split(df.drop(columns=[target]), df[target], test_size=0.2,
                                                  random_state=seed, stratify=df[target])
            categorical_cols = X_train.select_dtypes(include=["object", "category", "bool"]).columns.tolist()
            low_cardinality_numeric = [
                col for col in X_train.select_dtypes(include=["number"]).columns.tolist()
                if 1 < int(X_train[col].nunique(dropna=True)) <= 12
            ]
            candidate_cols = categorical_cols + [col for col in low_cardinality_numeric if col not in categorical_cols]
            profiles = profile_columns(X_train, candidate_cols)
            heuristic = {p["column"]: heuristic_choice(p) for p in profiles}
            arms = [("baseline_onehot", None)]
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
                for reference in ["baseline_onehot", "datamind_heuristic"]:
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
        pd.DataFrame(comparisons).to_csv(out / "paired_comparisons.csv", index=False)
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
        import langchain_google_genai
        lg_version = getattr(langchain_google_genai, "__version__", "unknown")
    except Exception:
        lg_version = "not-installed"
    metadata = {
        "python": platform.python_version(), "platform": platform.platform(),
        "pandas": pd.__version__, "numpy": np.__version__, "scikit_learn": sklearn.__version__,
        "langchain_google_genai": lg_version, "gemini_model": os.getenv("GEMINI_MODEL", "gemini-3.8-flash"),
        "seeds": seeds, "test_size": 0.2, "stratified": True, "datasets": dataset_meta,
        "protocol": "train-only preprocessing; identical stratified splits by dataset/seed; target excluded from LLM profiles",
        "model_selection": "fixed hyperparameters; no test-set tuning",
        "dataset_sources": {"adult": "OpenML data_id=1590", "titanic": "OpenML data_id=40945", "breast_cancer": "scikit-learn load_breast_cancer"},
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
