import json

import numpy as np
import pandas as pd
import pytest
from sklearn.base import clone

from research.agent import _parse_json
from agents.feature_engineering_agent import FeatureEngineeringAgent
from research.run_benchmark import (
    FrequencyEncoder,
    FactorizeEncoder,
    HashEncoder,
    make_preprocessor,
)


def test_parse_json_from_markdown_fence():
    payload = {"decisions": [{"column": "city", "strategy": "one_hot", "reason": "low cardinality"}]}
    parsed = _parse_json(" ```json\n" + json.dumps(payload) + "\n``` ")
    assert parsed == payload


def test_parse_json_rejects_invalid_shape():
    with pytest.raises(ValueError):
        _parse_json('{"items": []}')


def test_frequency_encoder_uses_training_distribution_and_handles_unknown():
    encoder = FrequencyEncoder()
    train = np.array([["a"], ["a"], ["b"]], dtype=object)
    encoder.fit(train)
    result = encoder.transform(np.array([["a"], ["b"], ["new"]], dtype=object)).ravel()
    assert result.tolist() == pytest.approx([2 / 3, 1 / 3, 0.0])
    assert clone(encoder)


def test_factorize_encoder_matches_sorted_string_factorization_and_unknowns():
    encoder = FactorizeEncoder()
    encoder.fit(np.array([[1], [10], [2], [None]], dtype=object))
    result = encoder.transform(np.array([[1], [10], [2], [None], [99]], dtype=object)).ravel()
    assert result.tolist() == [0, 1, 2, 3, -1]

def test_hash_encoder_is_deterministic():
    encoder = HashEncoder()
    x = np.array([["alpha"], ["beta"], ["alpha"]], dtype=object)
    first = encoder.fit_transform(x).ravel()
    second = encoder.transform(x).ravel()
    assert first.tolist() == second.tolist()
    assert first[0] == first[2]


def test_candidate_selection_matches_feature_agent_rules():
    frame = pd.DataFrame({
        "category": ["a", "b"] * 10,
        "flag": [True, False] * 10,
        "small_code": [1, 2] * 10,
        "continuous": np.linspace(0.1, 2.0, 20),
    })
    agent = FeatureEngineeringAgent()
    assert agent._candidate_columns(frame) == ["category", "flag", "small_code"]

def test_heuristic_uses_repository_rule_for_high_cardinality():
    profile = {
        "column": "postal_code",
        "dtype": "object",
        "unique_count": 100,
        "unique_ratio": 0.5,
        "top_share_percent": 2.0,
    }
    agent = FeatureEngineeringAgent()
    assert agent._recommend_strategy(profile) == "frequency"


def test_preprocessor_handles_mixed_numeric_and_ai_selected_strategies():
    frame = pd.DataFrame({
        "category": ["a", "b", "a", None],
        "region": ["north", "south", "north", "west"],
        "low_card": [0, 1, 2, 1],
        "amount": [1.0, 2.0, 3.0, 4.0],
    })
    choices = {"category": "one_hot", "region": "frequency", "low_card": "label"}
    preprocessor = make_preprocessor(frame, choices)
    transformed = preprocessor.fit_transform(frame)
    assert transformed.shape[0] == len(frame)
    assert transformed.shape[1] >= 4
    dense = transformed.toarray() if hasattr(transformed, 'toarray') else np.asarray(transformed)
    assert np.isfinite(dense.astype(float)).all()
