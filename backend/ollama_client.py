from __future__ import annotations

from typing import Any

import requests


def is_likely_embedding_only_model(model_name: str) -> bool:
    """
    Heuristic: embedding models cannot use /api/generate and return 400 if selected
    as router/tool/code/plan/conversation. Ollama tags do not expose capabilities,
    so we filter common naming patterns.
    """
    n = (model_name or "").strip().lower()
    if not n:
        return False
    if "embed" in n:
        return True
    if n.startswith("bge-"):
        return True
    return False


def _ollama_tag_names(base_url: str) -> list[str]:
    url = base_url.rstrip("/") + "/api/tags"
    resp = requests.get(url, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    return [m["name"] for m in data.get("models", []) if m.get("name")]


def ollama_tagged_model_sublists(base_url: str) -> tuple[list[str], list[str]]:
    """Returns (all_names_from_tags, names_suitable_for_text_generation)."""
    all_names = _ollama_tag_names(base_url)
    gen = [n for n in all_names if not is_likely_embedding_only_model(n)]
    return all_names, gen


def list_ollama_models(base_url: str, *, for_text_generation: bool = True) -> list[str]:
    all_names, gen = ollama_tagged_model_sublists(base_url)
    return gen if for_text_generation else all_names


def _ollama_error_from_response(resp: requests.Response) -> str:
    """Build a clear message from a failed Ollama HTTP response (often JSON with an 'error' field)."""
    code = resp.status_code
    url = getattr(resp, "url", "") or ""
    try:
        data = resp.json()
        if isinstance(data, dict) and data.get("error"):
            return f"Ollama HTTP {code}: {data['error']}"
    except Exception:
        pass
    body = (resp.text or "").strip()
    if body:
        snippet = body if len(body) <= 1200 else body[:1200] + "…"
        return f"Ollama HTTP {code} ({url}): {snippet}"
    return f"Ollama HTTP {code} ({url}) with empty response body"


def ollama_generate(
    base_url: str,
    model: str,
    prompt: str,
    *,
    timeout: float = 120.0,
    num_predict: int = 2048,
    temperature: float = 0.7,
) -> dict[str, Any]:
    """
    POST /api/generate (non-streaming).
    Returns dict with keys: response (str), thinking (str | None), raw (full JSON object).
    """
    url = base_url.rstrip("/") + "/api/generate"
    resp = requests.post(
        url,
        json={
            "model": model,
            "prompt": prompt,
            "stream": False,
            "options": {"num_predict": num_predict, "temperature": temperature},
        },
        timeout=timeout,
    )
    if not resp.ok:
        raise RuntimeError(_ollama_error_from_response(resp))
    raw: dict[str, Any] = resp.json()
    thinking = raw.get("thinking") or raw.get("thought")
    if thinking is not None and not isinstance(thinking, str):
        thinking = str(thinking)
    return {
        "response": raw.get("response") or "",
        "thinking": thinking,
        "raw": raw,
    }
