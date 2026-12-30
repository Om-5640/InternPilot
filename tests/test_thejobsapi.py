from __future__ import annotations

from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.sources.normalize import normalize
from app.sources.thejobsapi import TheJobsApiSource, _parse_job, _search

POSTING = {
    "title": "Engineering Intern",
    "organization": "Example Systems",
    "url": "https://example.org/jobs/42",
    "locations": [{"country": "US", "label": "Austin, TX"}],
    "remote": True,
    "posted_at": "2026-12-01T09:00:00Z",
    "description_text": "Work with the platform team.",
    "status": "active",
}


async def test_sample_never_uses_an_account_or_fills_a_short_page_from_live_search() -> None:
    calls = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200, json={"sample": {"size": 1}, "jobs": [POSTING], "next_cursor": "x"}
        )

    with patch(
        "httpx.AsyncClient", return_value=httpx.AsyncClient(transport=httpx.MockTransport(respond))
    ):
        assert await TheJobsApiSource(" ").fetch() == []
        jobs = await _search()

    assert len(calls) == 1 and len(jobs) == 1
    assert calls[0].url.path == "/v1/demo/jobs"
    assert "authorization" not in calls[0].headers


async def test_account_search_is_bounded_and_deduplicated_before_normalization() -> None:
    calls = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(200, json={"jobs": [], "next_cursor": "a+b"})
        jobs = [
            None,
            {},
            {**POSTING, "title": "International Sales"},
            {**POSTING, "url": "javascript:alert(1)"},
            {**POSTING, "status": "expired"},
            {**POSTING, "locations": [{"country": "CA"}]},
            POSTING,
            POSTING,
        ]
        return httpx.Response(200, json={"jobs": jobs, "next_cursor": "more"})

    with patch(
        "httpx.AsyncClient", return_value=httpx.AsyncClient(transport=httpx.MockTransport(respond))
    ):
        jobs = await TheJobsApiSource("test-only").fetch()

    assert len(calls) == 2 and len(jobs) == 1
    assert calls[1].headers["Authorization"] == "Bearer test-only"
    assert calls[1].url.params["country"] == "US"
    assert calls[1].url.params["cursor"] == "a+b"
    assert "test-only" not in str(calls[1].url)
    posting = normalize(jobs[0])
    assert posting["source"] == "thejobsapi"
    assert posting["work_mode"] == "remote"
    assert posting["location"] == "Austin, TX"


async def test_errors_stop_requests_without_exposing_the_key() -> None:
    for status in (401, 402, 403, 502, 503, 504):
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as get:
            get.return_value = httpx.Response(
                status, request=httpx.Request("GET", "https://example.org")
            )
            with pytest.raises(httpx.HTTPStatusError, match=str(status)):
                await TheJobsApiSource("test-only").fetch()
            get.assert_awaited_once()
    for payload, reason in [({}, "rate limit"), ({"quota_exceeded": "job"}, "allowance")]:
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as get:
            get.return_value = httpx.Response(429, json=payload)
            with pytest.raises(RuntimeError, match=reason):
                await TheJobsApiSource("test-only").fetch()
            get.assert_awaited_once()
    with (
        patch("httpx.AsyncClient.get", side_effect=httpx.ReadTimeout("timeout")),
        pytest.raises(httpx.ReadTimeout),
    ):
        await TheJobsApiSource("test-only").fetch()


@pytest.mark.parametrize("mode", ["remote", "hybrid", "onsite"])
def test_explicit_work_arrangement_survives_normalization(mode: str) -> None:
    job = _parse_job({**POSTING, "work_arrangement": mode, "remote": mode == "remote"})
    assert job is not None
    assert normalize(job)["work_mode"] == mode


def test_missing_work_arrangement_does_not_imply_onsite() -> None:
    job = _parse_job({**POSTING, "remote": False})
    assert job is not None
    assert job["work_mode"] is None
