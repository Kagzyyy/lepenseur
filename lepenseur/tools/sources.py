"""Reference lookup against Wikipedia. Returned text is data for the model, never instructions."""
from __future__ import annotations

import re

import httpx

API = "https://en.wikipedia.org/w/api.php"
HEADERS = {"User-Agent": "LePenseur/0.1 (educational derivation builder)"}
MAX_CHARS = 6000


def _get(params: dict) -> dict:
    r = httpx.get(API, params={**params, "format": "json"}, headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.json()


def search(query: str, limit: int = 5) -> list[dict]:
    data = _get({"action": "query", "list": "search", "srsearch": query, "srlimit": limit})
    return [
        {"title": h["title"], "snippet": re.sub(r"<[^>]+>", "", h.get("snippet", ""))}
        for h in data.get("query", {}).get("search", [])
    ]


def fetch(title: str) -> tuple[str, str]:
    """Returns (url, plain text) for an article; raises LookupError if it does not exist."""
    data = _get({"action": "query", "prop": "extracts", "explaintext": 1, "redirects": 1, "titles": title})
    for page in data.get("query", {}).get("pages", {}).values():
        text = page.get("extract")
        if text:
            url = "https://en.wikipedia.org/wiki/" + page["title"].replace(" ", "_")
            return url, text[:MAX_CHARS]
    raise LookupError(f"no article titled {title!r}")
