"""US internship search. Running this module only previews the keyless sample."""

from __future__ import annotations

import asyncio
import re
from typing import Any

import httpx

from app.sources.base import RawPosting

_BASE = "https://api.thejobsapi.com/v1"


def _parse_job(item: Any) -> RawPosting | None:
    if not isinstance(item, dict) or item.get("status") != "active":
        return None
    title, company = item.get("title"), item.get("organization")
    if not isinstance(title, str) or not isinstance(company, str):
        return None
    if not title.strip() or not company.strip() or max(len(title), len(company)) > 500:
        return None
    if not re.search(r"\bintern(ship)?\b", title, re.IGNORECASE):
        return None
    locations = item.get("locations")
    if not isinstance(locations, list):
        return None
    place = next((p for p in locations if isinstance(p, dict) and p.get("country") == "US"), None)
    if not place:
        return None
    url = item.get("url") or item.get("apply_url")
    if not isinstance(url, str) or len(url) > 2000 or not url.startswith("https://"):
        return None
    work_mode = item.get("work_arrangement")
    if work_mode not in ("remote", "hybrid", "onsite"):
        work_mode = "remote" if item.get("remote") is True else None
    posted_at = item.get("posted_at")
    return {
        "title": title.strip(),
        "company_name": company.strip(),
        "description": str(item.get("description_text") or ""),
        "source": "thejobsapi",
        "source_url": url,
        "location": str(place.get("label") or "United States")[:255],
        "work_mode": work_mode,
        "stipend": None,
        "posted_at": posted_at if isinstance(posted_at, str) else None,
        "requirements": [],
    }


class TheJobsApiSource:
    name = "thejobsapi"

    def __init__(self, api_key: str) -> None:
        self._key = api_key.strip()

    async def fetch(self) -> list[RawPosting]:
        if not self._key:
            return []
        return await _search(self._key)


async def _search(key: str | None = None) -> list[RawPosting]:
    sample = key is None
    endpoint = f"{_BASE}/demo/jobs" if sample else f"{_BASE}/jobs"
    headers = {} if sample else {"Authorization": f"Bearer {key}"}
    params = (
        {"title": "intern"}
        if sample
        else {
            "country": "US",
            "title": "intern OR internship",
            "description": "text",
        }
    )
    pages, page_size = (5, 100) if sample else (2, 20)
    remaining = pages * page_size
    jobs: dict[str, RawPosting] = {}
    async with httpx.AsyncClient(timeout=20.0) as client:
        for _ in range(pages):
            params["limit"] = str(min(remaining, page_size))
            response = await client.get(endpoint, params=params, headers=headers)
            if response.status_code == 429:
                try:
                    problem = response.json()
                except ValueError:
                    problem = {}
                if isinstance(problem, dict) and problem.get("quota_exceeded"):
                    raise RuntimeError("The Jobs API allowance exhausted (HTTP 429)")
                raise RuntimeError("The Jobs API rate limit reached (HTTP 429)")
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
                raise ValueError("Invalid response from The Jobs API")
            info = data.get("sample")
            if sample and "cursor" not in params and isinstance(info, dict):
                size = info.get("size")
                if isinstance(size, int) and size >= 0:
                    remaining = min(remaining, size)
            for item in data["jobs"][:remaining]:
                job = _parse_job(item)
                if job:
                    jobs[job["source_url"]] = job
            remaining -= len(data["jobs"])
            cursor = data.get("next_cursor")
            if remaining <= 0 or not cursor or cursor == params.get("cursor"):
                break
            if not isinstance(cursor, str):
                raise ValueError("Invalid search cursor")
            params["cursor"] = cursor
    return list(jobs.values())


if __name__ == "__main__":
    sample_jobs = asyncio.run(_search())
    print(f"{len(sample_jobs)} US internship matches (preview only)")
    for posting in sample_jobs[:5]:
        print(posting["title"], posting["company_name"], posting["source_url"])
