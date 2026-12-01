"""Gemini-guided categorical encoding recommendations for the benchmark."""
from __future__ import annotations

import json
import os
from typing import Dict, List
import hashlib

ALLOWED = {"one_hot", "label", "frequency", "hashing"}


def _parse_json(text: str) -> dict:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text[3:]
    if text.endswith("```"):
        text = text[:-3].strip()
    value = json.loads(text)
    if not isinstance(value, dict) or not isinstance(value.get("decisions"), list):
        raise ValueError("Gemini response must be a JSON object with a decisions array")
    return value


def gemini_recommendations(profiles: List[dict], model_name: str | None = None) -> tuple[Dict[str, str], dict]:
    """Ask Gemini for encoding choices. No target column or labels are included."""
    from langchain_google_genai import ChatGoogleGenerativeAI

    api_key = os.getenv("GEMINI_API_KEY") or os.getenv("gemini_api_key")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is required for the Gemini experimental arm")

    model_name = model_name or os.getenv("GEMINI_MODEL", "gemini-3.8-flash")
    llm = ChatGoogleGenerativeAI(model=model_name, api_key=api_key, thinking_level="low")
    prompt = (
        "You are a tabular data preprocessing expert. Choose exactly one encoding strategy "
        "for each supplied categorical feature. Return JSON only: "
        '{"decisions":[{"column":"exact column name","strategy":"one_hot|label|frequency|hashing","reason":"brief reason"}]}. '
        "Use one_hot for nominal low-cardinality features; label when an ordered feature or compact integer encoding is suitable "
        "from profile/name; frequency for high-cardinality features; hashing only when dimensionality "
        "would otherwise be excessive. Do not infer target relationships. Do not invent columns. "
        "Profiles (target excluded): " + json.dumps(profiles, ensure_ascii=False)
    )
    response = llm.invoke(prompt)
    if isinstance(response.content, str):
        raw = response.content
    elif isinstance(response.content, list):
        raw = "\n".join(
            str(part.get("text", "")) for part in response.content if isinstance(part, dict) and part.get("text")
        )
    else:
        raw = str(response.content)
    parsed = _parse_json(raw)
    expected = {p["column"] for p in profiles}
    decisions: Dict[str, str] = {}
    audit = []
    for item in parsed["decisions"]:
        if not isinstance(item, dict):
            continue
        col, strategy = item.get("column"), item.get("strategy")
        if isinstance(col, str) and isinstance(strategy, str) and col in expected and strategy in ALLOWED and col not in decisions:
            decisions[col] = strategy
            audit.append({"column": col, "strategy": strategy, "reason": str(item.get("reason", ""))})
    if set(decisions) != expected:
        missing = sorted(expected - set(decisions))
        raise ValueError(f"Gemini response missing valid decisions for: {missing}")
    meta = {
        "requested_model": model_name,
        "prompt": prompt,
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "response_metadata": getattr(response, "response_metadata", {}),
        "usage_metadata": getattr(response, "usage_metadata", {}),
        "decisions": audit,
        "raw_response": raw,
    }
    return decisions, meta
