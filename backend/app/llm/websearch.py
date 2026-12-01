"""Web search behind Ollama Cloud's `/api/web_search` endpoint.

The wire shape was checked on 2026-11-30: `{"query", "max_results"}` in, and
`{"results": [{"title", "url", "content"}]}` out, with the same bearer key the
chat model uses. `content` is the page's text and can run to tens of kilobytes.
"""

from __future__ import annotations

import httpx

from app.llm.base import (
    InvalidRequestError,
    ProviderError,
    ProviderTimeoutError,
    RateLimitError,
    TransientProviderError,
    WebResult,
)

PROVIDER = "web_search"
# A page is cut here before passages are chosen from it.
MAX_PAGE_CHARS = 40_000


class OllamaWebSearchProvider:
    def __init__(self, client: httpx.Client, *, url: str, api_key: str | None,
                 timeout_seconds: float):
        self.client = client
        self.url = url
        self.headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self.timeout = timeout_seconds

    def search(self, query: str, *, limit: int) -> list[WebResult]:
        try:
            response = self.client.post(self.url, json={"query": query, "max_results": limit},
                                        headers=self.headers, timeout=self.timeout)
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError("web search timed out", provider=PROVIDER) from exc
        except httpx.HTTPError as exc:
            raise TransientProviderError("web search unreachable", provider=PROVIDER) from exc
        if response.status_code == 429:
            raise RateLimitError("web search is rate-limited", provider=PROVIDER)
        if response.status_code >= 500:
            raise TransientProviderError(f"web search HTTP {response.status_code}",
                                         provider=PROVIDER)
        if response.status_code != 200:
            raise InvalidRequestError(f"web search HTTP {response.status_code}", provider=PROVIDER)
        try:
            found = []
            for item in response.json()["results"][:limit]:
                url, content = str(item["url"]), str(item.get("content") or "")
                if url.startswith(("https://", "http://")) and content.strip():
                    found.append(WebResult(str(item.get("title") or url)[:300], url[:2000],
                                           content[:MAX_PAGE_CHARS]))
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ProviderError("web search returned an unreadable answer",
                                provider=PROVIDER) from exc
        return found
