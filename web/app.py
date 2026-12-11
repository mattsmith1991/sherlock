"""Sherlock web interface.

A small FastAPI layer around the original Sherlock engine. Every search runs
in a worker thread, and the browser polls for freshly discovered results. The
engine itself is untouched, so the web app keeps the same detection logic as
the command line tool.
"""

from __future__ import annotations

import copy
import csv
import io
import json
import os
import re
import threading
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import requests
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from sherlock_project import __version__
from sherlock_project.notify import QueryNotify
from sherlock_project.sherlock import (
    check_for_parameter,
    multiple_usernames,
)
from sherlock_project.sherlock import sherlock as run_sherlock

BASE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = BASE_DIR.parent
LOCAL_MANIFEST = PROJECT_DIR / "sherlock_project" / "resources" / "data.json"
LIVE_MANIFEST = "https://data.sherlockproject.xyz"
STATIC_DIR = BASE_DIR / "static"


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = os.environ.get(name)
    try:
        value = int(raw) if raw is not None else default
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


@dataclass
class Settings:
    """Runtime settings, loaded from environment variables."""

    host: str = "0.0.0.0"
    port: int = 3000
    max_concurrent_jobs: int = 2
    max_pending_jobs: int = 8
    max_jobs_per_ip: int = 3
    rate_limit_searches: int = 20
    rate_window_seconds: int = 600
    job_ttl_seconds: int = 3600
    max_timeout: int = 300
    max_usernames: int = 10
    allow_proxy: bool = False
    allow_live_manifest: bool = True
    allow_email_lookup: bool = True

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            host=os.environ.get("HOST", "0.0.0.0"),
            port=_env_int("PORT", 3000, 1, 65535),
            max_concurrent_jobs=_env_int("SHERLOCK_WEB_MAX_JOBS", 2, 1, 16),
            max_pending_jobs=_env_int("SHERLOCK_WEB_MAX_PENDING", 8, 1, 128),
            max_jobs_per_ip=_env_int("SHERLOCK_WEB_JOBS_PER_IP", 3, 1, 32),
            rate_limit_searches=_env_int("SHERLOCK_WEB_RATE_LIMIT", 20, 1, 1000),
            rate_window_seconds=_env_int("SHERLOCK_WEB_RATE_WINDOW", 600, 10, 86400),
            job_ttl_seconds=_env_int("SHERLOCK_WEB_JOB_TTL", 3600, 60, 86400),
            max_timeout=_env_int("SHERLOCK_WEB_MAX_TIMEOUT", 300, 1, 600),
            max_usernames=_env_int("SHERLOCK_WEB_MAX_USERNAMES", 10, 1, 50),
            allow_proxy=_env_bool("SHERLOCK_WEB_ALLOW_PROXY", False),
            allow_live_manifest=_env_bool("SHERLOCK_WEB_ALLOW_LIVE", True),
            allow_email_lookup=_env_bool("SHERLOCK_WEB_ALLOW_EMAIL_LOOKUP", True),
        )


settings = Settings.from_env()

MAX_USERNAME_LENGTH = 64
LIVE_CACHE_SECONDS = 10 * 60
TERMINAL_STATES = {"done", "cancelled", "error"}
STATUS_RANK = {"Claimed": 0, "Unknown": 1, "WAF": 2, "Illegal": 3, "Available": 4}
FORMULA_STARTS = ("=", "+", "-", "@")
EMAIL_LOOKUP_SITES = ("GitHub", "GitLab")
EMAIL_LOOKUP_TIMEOUT = 8.0
EMAIL_CACHE_SECONDS = 5 * 60
EMAIL_LOCK_STRIPES = 32
EMAIL_SOURCE_GITHUB_PROFILE = "GitHub profile"
EMAIL_SOURCE_GITHUB_COMMITS = "GitHub commits"
EMAIL_SOURCE_GITLAB_PROFILE = "GitLab profile"
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

app = FastAPI(
    title="Sherlock Web",
    description="Find usernames across social networks.",
    version=__version__,
    docs_url=None,
    redoc_url=None,
)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.middleware("http")
async def security_headers(request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'self'",
    )
    response.headers.setdefault(
        "Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()"
    )
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


# ---------------------------------------------------------------------------
# Site manifests
# ---------------------------------------------------------------------------

_manifest_lock = threading.Lock()
_local_manifest: dict[str, dict[str, Any]] | None = None
_live_manifest: tuple[float, dict[str, dict[str, Any]]] | None = None


def _clean_manifest(data: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(data, dict):
        raise TypeError("Site list must be a JSON object.")
    data.pop("$schema", None)
    return {name: info for name, info in data.items() if isinstance(info, dict)}


def load_local_manifest() -> dict[str, dict[str, Any]]:
    global _local_manifest
    with _manifest_lock:
        if _local_manifest is None:
            try:
                with LOCAL_MANIFEST.open(encoding="utf-8") as handle:
                    _local_manifest = _clean_manifest(json.load(handle))
            except Exception as exc:  # pragma: no cover - broken install
                raise HTTPException(
                    status_code=500, detail=f"Could not read the bundled site list: {exc}"
                ) from exc
        return _local_manifest


def load_live_manifest(force: bool = False) -> dict[str, dict[str, Any]]:
    global _live_manifest
    now = time.time()
    with _manifest_lock:
        if (
            not force
            and _live_manifest is not None
            and now - _live_manifest[0] < LIVE_CACHE_SECONDS
        ):
            return _live_manifest[1]
    try:
        response = requests.get(
            LIVE_MANIFEST,
            timeout=20,
            headers={"User-Agent": "Sherlock-Web"},
        )
        response.raise_for_status()
        data = _clean_manifest(response.json())
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Could not load the live site list: {exc}",
        ) from exc
    with _manifest_lock:
        _live_manifest = (now, data)
    return data


def get_manifest(source: str) -> dict[str, dict[str, Any]]:
    if source == "live":
        return load_live_manifest()
    return load_local_manifest()


def site_summary(name: str, info: dict[str, Any]) -> dict[str, Any]:
    main_url = str(info.get("urlMain") or info.get("url") or "")
    try:
        host = urlsplit(main_url).netloc
    except ValueError:
        host = ""
    host = host.removeprefix("www.")
    error_type = info.get("errorType") or "status_code"
    detections = error_type if isinstance(error_type, list) else [error_type]
    return {
        "name": name,
        "urlMain": main_url,
        "domain": host or main_url,
        "detection": [str(item) for item in detections],
        "nsfw": bool(info.get("isNSFW")),
        "hasRegex": bool(info.get("regexCheck")),
    }


def describe_sites(manifest: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    items = [site_summary(name, info) for name, info in manifest.items()]
    items.sort(key=lambda item: item["name"].casefold())
    return items


_email_cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
_email_cache_lock = threading.Lock()


def reset_email_cache() -> None:
    """Clear the short public email cache."""
    with _email_cache_lock:
        _email_cache.clear()


def _cached_public_email(site: str, username: str) -> dict[str, Any] | None:
    key = (site, username.casefold())
    now = time.time()
    with _email_cache_lock:
        cached = _email_cache.get(key)
        if cached is None:
            return None
        expires, record = cached
        if expires <= now:
            _email_cache.pop(key, None)
            return None
        return dict(record)


def _store_public_email(site: str, username: str, record: dict[str, Any]) -> None:
    key = (site, username.casefold())
    now = time.time()
    with _email_cache_lock:
        stale = [key for key, item in _email_cache.items() if item[0] <= now]
        for stale_key in stale:
            _email_cache.pop(stale_key, None)
        _email_cache[key] = (now + EMAIL_CACHE_SECONDS, dict(record))


def _public_email(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if "noreply" in value.casefold():
        return ""
    return value if EMAIL_PATTERN.fullmatch(value) else ""


def _public_source_url(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    value = value.strip()
    parsed = urlsplit(value)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return value
    return ""


def _public_source_date(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    match = re.match(r"^(\d{4}-\d{2}-\d{2})", value.strip())
    return match.group(1) if match else ""


def _commit_time(value: Any) -> float:
    if not isinstance(value, str):
        return 0.0
    try:
        moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    return moment.timestamp()


_email_locks = tuple(threading.Lock() for _ in range(EMAIL_LOCK_STRIPES))


def _email_key_lock(site: str, username: str) -> threading.Lock:
    key = f"{site}:{username.casefold()}"
    return _email_locks[hash(key) % len(_email_locks)]


def _commit_repository(item: dict[str, Any]) -> str:
    repository = item.get("repository")
    if isinstance(repository, dict):
        full_name = repository.get("full_name")
        if isinstance(full_name, str) and full_name.strip():
            return full_name.strip()
    source_url = _public_source_url(item.get("html_url"))
    if not source_url:
        return ""
    parts = urlsplit(source_url).path.strip("/").split("/")
    if len(parts) >= 4 and parts[2] == "commit":
        return f"{parts[0]}/{parts[1]}"
    return ""


def _github_commit_email(
    username: str,
    headers: dict[str, str],
    proxies: dict[str, str] | None,
    timeout: float,
) -> tuple[dict[str, Any], bool]:
    """Return the most common public author email and its newest commit."""
    if not re.fullmatch(r"[A-Za-z0-9-]+", username):
        return {}, False
    try:
        response = requests.get(
            "https://api.github.com/search/commits",
            params={"q": f"author:{username}", "per_page": 20},
            headers=headers,
            proxies=proxies,
            timeout=timeout,
        )
        if getattr(response, "status_code", 200) == 404:
            return {}, True
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            return {}, False
        matches: dict[str, list[tuple[str, str, str]]] = {}
        for item in payload.get("items") or []:
            if not isinstance(item, dict):
                continue
            commit = item.get("commit")
            if not isinstance(commit, dict):
                continue
            author = commit.get("author")
            if not isinstance(author, dict):
                continue
            email = _public_email(author.get("email"))
            if not email:
                continue
            source_time = author.get("date")
            if not _public_source_date(source_time):
                committer = commit.get("committer")
                if isinstance(committer, dict):
                    source_time = committer.get("date")
            if not isinstance(source_time, str):
                source_time = ""
            matches.setdefault(email, []).append(
                (
                    source_time,
                    _public_source_url(item.get("html_url")),
                    _commit_repository(item),
                )
            )
        if not matches:
            return {}, True
        email = max(matches, key=lambda address: len(matches[address]))
        source_time, source_url, repository = max(
            matches[email], key=lambda match: _commit_time(match[0])
        )
        source_date = _public_source_date(source_time)
        record = {
            "email": email,
            "source": EMAIL_SOURCE_GITHUB_COMMITS,
            "url": source_url,
            "commitCount": len(matches[email]),
        }
        if source_date:
            record["date"] = source_date
        if repository:
            record["repository"] = repository
        return record, True
    except Exception:  # noqa: BLE001 - email lookup is best effort
        return {}, False


def _fetch_public_email(
    site: str,
    username: str,
    timeout: float,
    proxies: dict[str, str] | None,
) -> tuple[dict[str, Any], bool]:
    headers = {"User-Agent": "Sherlock-Web", "Accept": "application/json"}
    if site == "GitHub":
        record: dict[str, Any] = {}
        github_headers = {
            **headers,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        token = None if proxies else os.environ.get("GITHUB_TOKEN")
        if token:
            github_headers["Authorization"] = f"Bearer {token}"
        profile_ok = False
        try:
            response = requests.get(
                f"https://api.github.com/users/{quote(username, safe='')}",
                headers=github_headers,
                proxies=proxies,
                timeout=timeout,
            )
            if getattr(response, "status_code", 200) == 404:
                profile_ok = True
            else:
                response.raise_for_status()
                profile = response.json()
                if isinstance(profile, dict):
                    profile_ok = True
                    email = _public_email(profile.get("email"))
                    if email:
                        record = {
                            "email": email,
                            "source": EMAIL_SOURCE_GITHUB_PROFILE,
                            "url": _public_source_url(profile.get("html_url"))
                            or f"https://github.com/{quote(username, safe='')}",
                        }
                        source_date = _public_source_date(profile.get("updated_at"))
                        if source_date:
                            record["date"] = source_date
        except Exception:  # noqa: BLE001, S110 - email lookup is best effort
            pass
        commit_ok = True
        if not record and not username.casefold().endswith("[bot]"):
            record, commit_ok = _github_commit_email(
                username, github_headers, proxies, timeout
            )
        return record, bool(record) or (profile_ok and commit_ok)

    if site == "GitLab":
        record: dict[str, Any] = {}
        ok = False
        try:
            response = requests.get(
                "https://gitlab.com/api/v4/users",
                params={"username": username},
                headers=headers,
                proxies=proxies,
                timeout=timeout,
            )
            if getattr(response, "status_code", 200) == 404:
                return {}, True
            response.raise_for_status()
            users = response.json()
            if isinstance(users, list):
                ok = True
                for user in users:
                    if not isinstance(user, dict):
                        continue
                    if str(user.get("username", "")).casefold() != username.casefold():
                        continue
                    email = _public_email(user.get("public_email"))
                    if email:
                        record = {
                            "email": email,
                            "source": EMAIL_SOURCE_GITLAB_PROFILE,
                            "url": _public_source_url(user.get("web_url"))
                            or f"https://gitlab.com/{quote(username, safe='')}",
                        }
                        source_date = _public_source_date(user.get("updated_at"))
                        if source_date:
                            record["date"] = source_date
                    break
        except Exception:  # noqa: BLE001, S110 - email lookup is best effort
            pass
        return record, bool(record) or ok

    return {}, False


def lookup_public_emails(
    username: str,
    site_names: list[str],
    timeout: float = 8,
    proxy: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Read email addresses that GitHub and GitLab publish.

    The result maps each site to an email and the public source of that email.
    Both services hide private addresses, so this only returns data the account
    owner has chosen to make public. Failures are ignored: email lookup must not
    stop the main search. Successful results, including empty ones, are cached
    for five minutes. A per-key lock stops two searches from repeating a call.
    """
    wanted = {name for name in site_names if name in EMAIL_LOOKUP_SITES}
    if not wanted:
        return {}

    request_timeout = max(1.0, min(float(timeout), EMAIL_LOOKUP_TIMEOUT))
    proxies = {"http": proxy, "https": proxy} if proxy else None
    cacheable = proxies is None
    results: dict[str, dict[str, Any]] = {}

    for site in EMAIL_LOOKUP_SITES:
        if site not in wanted:
            continue
        with _email_key_lock(site, username):
            cached = _cached_public_email(site, username)
            if cached is not None:
                if cached.get("email"):
                    results[site] = cached
                continue
            record, ok = _fetch_public_email(site, username, request_timeout, proxies)
            if ok and cacheable:
                _store_public_email(site, username, record)
            if record:
                results[site] = record

    return results


def build_email_summary(
    rows: list[dict[str, Any]], usernames: list[str]
) -> list[dict[str, Any]]:
    """Group unique public emails by username with their sources."""
    groups: dict[str, dict[str, Any]] = {}
    entries: dict[tuple[str, str], dict[str, Any]] = {}
    source_keys: set[tuple[str, str, str, str]] = set()

    for row in rows:
        email = str(row.get("email") or "").strip()
        if not email:
            continue
        username = str(row.get("username") or "")
        group = groups.get(username)
        if group is None:
            group = {"username": username, "emails": []}
            groups[username] = group

        entry_key = (username, email.casefold())
        entry = entries.get(entry_key)
        if entry is None:
            entry = {"email": email, "sources": []}
            entries[entry_key] = entry
            group["emails"].append(entry)

        site = str(row.get("site") or "")
        source = str(row.get("emailSource") or "")
        url = str(row.get("emailSourceUrl") or "")
        source_key = (username, site.casefold(), source.casefold(), url)
        if source_key in source_keys:
            continue
        source_keys.add(source_key)
        entry["sources"].append(
            {
                "site": site,
                "source": source,
                "url": url,
                "date": str(row.get("emailSourceDate") or ""),
                "repository": str(row.get("emailSourceRepository") or ""),
                "commitCount": row.get("emailSourceCommitCount", 0),
            }
        )

    order = {name: index for index, name in enumerate(usernames)}
    summary = sorted(
        groups.values(),
        key=lambda group: (
            order.get(group["username"], len(order)),
            group["username"].casefold(),
        ),
    )
    for group in summary:
        group["emails"].sort(key=lambda item: item["email"].casefold())
        for entry in group["emails"]:
            entry["sources"].sort(
                key=lambda source: (
                    source["site"].casefold(),
                    source["source"].casefold(),
                    source["url"],
                )
            )
    return summary


def email_summary_rows(summary: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flatten the summary to one row per source for CSV and XLSX."""
    rows: list[dict[str, Any]] = []
    for group in summary:
        for item in group["emails"]:
            sources = item["sources"] or [{"site": "", "source": "", "url": ""}]
            for source in sources:
                rows.append(
                    {
                        "username": group["username"],
                        "email": item["email"],
                        "site": source["site"],
                        "source": source["source"],
                        "url": source["url"],
                        "date": source.get("date", ""),
                        "repository": source.get("repository", ""),
                        "commitCount": source.get("commitCount", 0),
                    }
                )
    return rows


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------

class SearchCancelled(Exception):
    """Raised inside the engine when the user cancels a running search."""


class JobNotifier(QueryNotify):
    def __init__(self, job: Job, username: str):
        super().__init__()
        self.job = job
        self.username = username

    def start(self, message=None):
        self.job.set_current(self.username)

    def update(self, result):
        if self.job.cancel_event.is_set():
            raise SearchCancelled()
        self.job.add_result(self.username, result)


@dataclass
class Job:
    id: str
    usernames: list[str]
    site_names: list[str]
    site_count: int
    total: int
    timeout: float
    proxy: str | None
    include_nsfw: bool
    source: str
    client_ip: str
    find_emails: bool = False
    state: str = "queued"
    current_username: str | None = None
    error: str | None = None
    results: list[dict[str, Any]] = field(default_factory=list)
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def add_result(self, username: str, result) -> None:
        row = {
            "site": result.site_name,
            "username": username,
            "urlUser": result.site_url_user or "",
            "urlMain": "",
            "email": "",
            "emailSource": "",
            "emailSourceUrl": "",
            "emailSourceDate": "",
            "emailSourceRepository": "",
            "emailSourceCommitCount": 0,
            "status": str(result.status),
            "queryTime": (
                round(result.query_time, 4) if result.query_time is not None else None
            ),
            "context": result.context or "",
            "httpStatus": None,
        }
        with self.lock:
            self.results.append(row)

    def apply_engine_details(self, username: str, engine_results: dict[str, Any]) -> None:
        details = {}
        for site, payload in engine_results.items():
            status = payload.get("status")
            details[site] = {
                "httpStatus": payload.get("http_status"),
                "urlUser": payload.get("url_user") or "",
                "urlMain": payload.get("url_main") or "",
                "status": str(status) if status is not None else None,
            }
        with self.lock:
            for row in self.results:
                if row["username"] != username:
                    continue
                detail = details.get(row["site"])
                if not detail:
                    continue
                row["httpStatus"] = detail["httpStatus"]
                row["urlUser"] = detail["urlUser"] or row["urlUser"]
                row["urlMain"] = detail["urlMain"]

    def apply_public_emails(
        self, username: str, emails: dict[str, dict[str, str]]
    ) -> None:
        if not emails:
            return
        with self.lock:
            for row in self.results:
                if row["username"] != username:
                    continue
                record = emails.get(row["site"])
                if not record or not record.get("email"):
                    continue
                row["email"] = record["email"]
                row["emailSource"] = record.get("source", "")
                row["emailSourceUrl"] = record.get("url", "")
                row["emailSourceDate"] = record.get("date", "")
                row["emailSourceRepository"] = record.get("repository", "")
                row["emailSourceCommitCount"] = int(record.get("commitCount", 0) or 0)

    def set_current(self, username: str) -> None:
        with self.lock:
            self.current_username = username

    def finish(self, state: str, error: str | None = None) -> None:
        with self.lock:
            if self.state not in TERMINAL_STATES:
                self.state = state
            self.error = error
            self.finished_at = time.time()

    def snapshot(self, cursor: int = 0) -> dict[str, Any]:
        with self.lock:
            rows = self.results
            if cursor < 0 or cursor > len(rows):
                cursor = 0
            fresh = copy.deepcopy(rows[cursor:])
            counts = Counter(row["status"] for row in rows)
            email_count = len({row["email"] for row in rows if row.get("email")})
            email_summary = build_email_summary(rows, self.usernames)
            finished = self.finished_at or time.time()
            payload = {
                "id": self.id,
                "state": self.state,
                "usernames": self.usernames,
                "current": self.current_username,
                "siteCount": self.site_count,
                "total": self.total,
                "completed": len(rows),
                "elapsed": round(max(finished - self.started_at, 0), 1),
                "error": self.error,
                "source": self.source,
                "includeNsfw": self.include_nsfw,
                "findEmails": self.find_emails,
                "emailCount": email_count,
                "emailSummary": email_summary,
                "results": fresh,
                "cursor": len(rows),
                "stats": {
                    "claimed": counts.get("Claimed", 0),
                    "available": counts.get("Available", 0),
                    "unknown": counts.get("Unknown", 0),
                    "illegal": counts.get("Illegal", 0),
                    "waf": counts.get("WAF", 0),
                    "checked": len(rows),
                },
            }
        return payload

    def sorted_rows(self) -> list[dict[str, Any]]:
        with self.lock:
            rows = copy.deepcopy(self.results)
        rows.sort(
            key=lambda row: (
                row["username"].casefold(),
                STATUS_RANK.get(row["status"], 9),
                row["site"].casefold(),
            )
        )
        return rows


jobs: dict[str, Job] = {}
jobs_lock = threading.Lock()
job_slots = threading.BoundedSemaphore(settings.max_concurrent_jobs)

_rate_events: dict[str, list[float]] = {}
_rate_lock = threading.Lock()


def reset_rate_limits() -> None:
    """Clear the in-memory search limit counters."""
    with _rate_lock:
        _rate_events.clear()


def check_search_rate(client_ip: str) -> None:
    now = time.time()
    window = max(1, settings.rate_window_seconds)
    limit = max(1, settings.rate_limit_searches)
    with _rate_lock:
        events = [
            stamp for stamp in _rate_events.get(client_ip, []) if now - stamp < window
        ]
        if len(events) >= limit:
            retry_after = max(1, int(window - (now - events[0])) + 1)
            raise HTTPException(
                status_code=429,
                detail=(
                    "Too many searches from this address. "
                    f"Try again in {retry_after} seconds."
                ),
                headers={"Retry-After": str(retry_after)},
            )
        events.append(now)
        _rate_events[client_ip] = events
        if len(_rate_events) > 2048:
            stale = [
                key
                for key, stamps in _rate_events.items()
                if not stamps or now - stamps[-1] >= window
            ]
            for key in stale:
                _rate_events.pop(key, None)


def prune_jobs() -> None:
    cutoff = time.time() - settings.job_ttl_seconds
    with jobs_lock:
        stale = [
            job_id
            for job_id, job in jobs.items()
            if job.state in TERMINAL_STATES
            and (job.finished_at or job.started_at) < cutoff
        ]
        for job_id in stale:
            jobs.pop(job_id, None)


def run_job(job: Job, site_data: dict[str, dict[str, Any]]) -> None:
    acquired = False
    try:
        while not job.cancel_event.is_set():
            if job_slots.acquire(timeout=0.25):
                acquired = True
                break
        if not acquired:
            job.finish("cancelled")
            return

        with job.lock:
            job.state = "running"

        for username in job.usernames:
            if job.cancel_event.is_set():
                break
            job.set_current(username)
            notifier = JobNotifier(job, username)
            engine_results = run_sherlock(
                username=username,
                site_data=copy.deepcopy(site_data),
                query_notify=notifier,
                proxy=job.proxy,
                timeout=job.timeout,
            )
            job.apply_engine_details(username, engine_results)
            if job.find_emails and not job.cancel_event.is_set():
                emails = lookup_public_emails(
                    username,
                    job.site_names,
                    timeout=job.timeout,
                    proxy=job.proxy,
                )
                job.apply_public_emails(username, emails)

        if job.cancel_event.is_set():
            job.finish("cancelled")
        else:
            job.finish("done")
    except SearchCancelled:
        job.finish("cancelled")
    # Keep partial results visible when the engine fails.
    except Exception as exc:  # noqa: BLE001
        job.finish("error", f"{type(exc).__name__}: {exc}")
    finally:
        if acquired:
            job_slots.release()


# ---------------------------------------------------------------------------
# Request models and validation
# ---------------------------------------------------------------------------


class SearchRequest(BaseModel):
    usernames: list[str] = Field(default_factory=list)
    sites: list[str] | None = None
    include_nsfw: bool = False
    timeout: float = 30
    proxy: str | None = None
    live_manifest: bool = False
    find_emails: bool = False


def normalize_usernames(raw: list[str]) -> list[str]:
    tokens: list[str] = []
    for entry in raw:
        for part in re.split(r"[\s,;]+", str(entry)):
            if part.strip():
                tokens.append(part.strip())

    expanded: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        variants = multiple_usernames(token) if check_for_parameter(token) else [token]
        for variant in variants:
            if variant and variant not in seen:
                seen.add(variant)
                expanded.append(variant)

    if not expanded:
        raise HTTPException(status_code=400, detail="Enter at least one username.")
    if len(expanded) > settings.max_usernames:
        raise HTTPException(
            status_code=400,
            detail=(
                "Too many usernames. "
                f"The limit is {settings.max_usernames}, after {{?}} expansion."
            ),
        )
    for name in expanded:
        if len(name) > MAX_USERNAME_LENGTH:
            raise HTTPException(
                status_code=400,
                detail=f"Username '{name[:20]}...' is too long (max {MAX_USERNAME_LENGTH} characters).",
            )
        if any(ord(character) < 32 for character in name):
            raise HTTPException(status_code=400, detail="Usernames cannot contain control characters.")
    return expanded


def select_sites(
    manifest: dict[str, dict[str, Any]],
    requested: list[str] | None,
    include_nsfw: bool,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    if requested:
        lookup = {name.casefold(): name for name in manifest}
        selected: dict[str, dict[str, Any]] = {}
        missing: list[str] = []
        for raw_name in requested:
            name = lookup.get(str(raw_name).strip().casefold())
            if name is None:
                missing.append(str(raw_name))
            else:
                selected[name] = manifest[name]
        return selected, missing

    selected = {
        name: info
        for name, info in manifest.items()
        if include_nsfw or not info.get("isNSFW")
    }
    return selected, []


def validate_proxy(proxy: str | None) -> str | None:
    if proxy is None:
        return None
    proxy = proxy.strip()
    if not proxy:
        return None
    if not re.match(r"^(https?|socks4a?|socks5h?)://", proxy, re.IGNORECASE):
        raise HTTPException(
            status_code=400,
            detail="Proxy must start with http://, https://, socks4:// or socks5://.",
        )
    return proxy


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


@app.get("/api/meta")
def api_meta():
    manifest = load_local_manifest()
    nsfw = sum(1 for info in manifest.values() if info.get("isNSFW"))
    return {
        "name": "Sherlock",
        "version": __version__,
        "sites": len(manifest),
        "nsfw": nsfw,
        "maxUsernames": settings.max_usernames,
        "maxTimeout": settings.max_timeout,
        "liveManifest": LIVE_MANIFEST,
        "formats": ["json", "csv", "xlsx", "txt"],
        "features": {
            "proxy": settings.allow_proxy,
            "liveManifest": settings.allow_live_manifest,
            "publicEmails": settings.allow_email_lookup,
        },
    }


@app.get("/api/sites")
def api_sites(source: str = Query("local", pattern="^(local|live)$")):
    manifest = get_manifest(source)
    items = describe_sites(manifest)
    return {
        "source": source,
        "count": len(items),
        "nsfw": sum(1 for item in items if item["nsfw"]),
        "sites": items,
    }


@app.get("/api/site")
def api_site(name: str, source: str = Query("local", pattern="^(local|live)$")):
    manifest = get_manifest(source)
    lookup = {site.casefold(): site for site in manifest}
    actual = lookup.get(name.strip().casefold())
    if actual is None:
        raise HTTPException(status_code=404, detail=f"Site '{name}' was not found.")
    info = manifest[actual]
    error_type = info.get("errorType") or "status_code"
    return {
        "name": actual,
        "urlMain": info.get("urlMain"),
        "url": info.get("url"),
        "urlProbe": info.get("urlProbe"),
        "errorType": error_type if isinstance(error_type, list) else [error_type],
        "errorMsg": info.get("errorMsg"),
        "errorCode": info.get("errorCode"),
        "regexCheck": info.get("regexCheck"),
        "requestMethod": info.get("request_method"),
        "requestPayload": info.get("request_payload"),
        "usesHeaders": bool(info.get("headers")),
        "isNSFW": bool(info.get("isNSFW")),
        "usernameClaimed": info.get("username_claimed"),
    }


@app.post("/api/search", status_code=202)
def api_search(payload: SearchRequest, request: Request):
    if payload.live_manifest and not settings.allow_live_manifest:
        raise HTTPException(
            status_code=400, detail="The live site list is turned off on this server."
        )
    if payload.find_emails and not settings.allow_email_lookup:
        raise HTTPException(
            status_code=400, detail="Public email lookup is turned off on this server."
        )

    proxy = validate_proxy(payload.proxy)
    if proxy and not settings.allow_proxy:
        raise HTTPException(
            status_code=400, detail="The proxy option is turned off on this server."
        )

    client_ip = request.client.host if request.client else "unknown"
    check_search_rate(client_ip)

    source = "live" if payload.live_manifest else "local"
    manifest = get_manifest(source)
    usernames = normalize_usernames(payload.usernames)

    site_data, missing = select_sites(manifest, payload.sites, payload.include_nsfw)
    if missing:
        preview = ", ".join(missing[:5])
        suffix = "..." if len(missing) > 5 else ""
        raise HTTPException(
            status_code=400,
            detail=f"Unknown site(s): {preview}{suffix}",
        )
    if not site_data:
        raise HTTPException(status_code=400, detail="No sites selected for this search.")

    timeout = max(1.0, min(float(payload.timeout), float(settings.max_timeout)))

    prune_jobs()
    job = Job(
        id=uuid.uuid4().hex,
        usernames=usernames,
        site_names=list(site_data.keys()),
        site_count=len(site_data),
        total=len(usernames) * len(site_data),
        timeout=timeout,
        proxy=proxy,
        include_nsfw=payload.include_nsfw,
        source=source,
        client_ip=client_ip,
        find_emails=payload.find_emails,
    )
    with jobs_lock:
        active = [
            other for other in jobs.values() if other.state not in TERMINAL_STATES
        ]
        if len(active) >= max(1, settings.max_pending_jobs):
            raise HTTPException(
                status_code=429,
                detail="The server is busy. Wait a moment and try again.",
                headers={"Retry-After": "30"},
            )
        per_ip = sum(1 for other in active if other.client_ip == client_ip)
        if per_ip >= max(1, settings.max_jobs_per_ip):
            raise HTTPException(
                status_code=429,
                detail=(
                    "Too many active searches from this address. "
                    "Wait for one to finish."
                ),
                headers={"Retry-After": "30"},
            )
        jobs[job.id] = job

    thread = threading.Thread(
        target=run_job, args=(job, site_data), name=f"sherlock-{job.id[:8]}", daemon=True
    )
    thread.start()

    return {
        "id": job.id,
        "state": job.state,
        "usernames": usernames,
        "sites": len(site_data),
        "total": job.total,
        "source": source,
        "findEmails": job.find_emails,
    }


def get_job(job_id: str) -> Job:
    with jobs_lock:
        job = jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Search not found or expired.")
    return job


@app.get("/api/jobs/{job_id}")
def api_job(job_id: str, cursor: int = 0):
    job = get_job(job_id)
    return job.snapshot(max(0, cursor))


@app.post("/api/jobs/{job_id}/cancel")
def api_cancel(job_id: str):
    job = get_job(job_id)
    job.cancel_event.set()
    return {"id": job.id, "state": job.state, "cancelling": True}


def spreadsheet_safe(value: Any) -> Any:
    """Keep a value from being read as a formula by a spreadsheet app."""
    if isinstance(value, str) and value.startswith(FORMULA_STARTS):
        return "'" + value
    return value


@app.get("/api/jobs/{job_id}/export/{fmt}")
def api_export(job_id: str, fmt: str, found_only: bool = False):
    job = get_job(job_id)
    if fmt not in {"json", "csv", "xlsx", "txt"}:
        raise HTTPException(status_code=404, detail="Unsupported export format.")
    if job.state in {"queued", "running"}:
        raise HTTPException(status_code=409, detail="Wait for the search to finish before exporting.")
    if job.state == "error" and not job.results:
        raise HTTPException(status_code=409, detail=job.error or "The search failed.")

    rows = job.sorted_rows()
    if found_only:
        rows = [row for row in rows if row["status"] == "Claimed"]
    summary = build_email_summary(rows, job.usernames)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", "-".join(job.usernames))[:48].strip("-")
    filename = f"sherlock-{safe_name or 'results'}-{stamp}.{fmt}"
    headers = {"Content-Disposition": f'attachment; filename="{filename}"'}

    if fmt == "json":
        payload = {
            "tool": "Sherlock Web",
            "version": __version__,
            "generatedAt": datetime.now(timezone.utc).isoformat(),
            "usernames": job.usernames,
            "sitesChecked": job.site_count,
            "source": job.source,
            "state": job.state,
            "stats": job.snapshot(0)["stats"],
            "emailSummary": summary,
            "results": rows,
        }
        return Response(
            content=json.dumps(payload, indent=2, ensure_ascii=False),
            media_type="application/json; charset=utf-8",
            headers=headers,
        )

    if fmt == "txt":
        found = [row for row in rows if row["status"] == "Claimed"]
        lines = [row["urlUser"] for row in found if row["urlUser"]]
        emails = [row for row in rows if row.get("email")]
        if emails:
            lines.append("")
            lines.append("Public emails:")
            for row in emails:
                parts = [
                    row["username"],
                    row["site"],
                    row["email"],
                    row.get("emailSource", ""),
                    row.get("emailSourceUrl", ""),
                ]
                if row.get("emailSourceDate"):
                    parts.append(row["emailSourceDate"])
                if row.get("emailSourceRepository"):
                    parts.append(row["emailSourceRepository"])
                commit_count = int(row.get("emailSourceCommitCount") or 0)
                if commit_count:
                    label = "commit" if commit_count == 1 else "commits"
                    parts.append(f"{commit_count} {label}")
                lines.append(" | ".join(parts))
        lines.append(f"Total Websites Username Detected On : {len(found)}")
        return Response(
            content="\n".join(lines) + "\n",
            media_type="text/plain; charset=utf-8",
            headers=headers,
        )

    if fmt == "csv":
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(
            [
                "username",
                "name",
                "url_main",
                "url_user",
                "exists",
                "http_status",
                "response_time_s",
                "public_email",
                "public_email_source",
                "public_email_source_url",
                "public_email_source_date",
                "public_email_repository",
                "public_email_source_commit_count",
            ]
        )
        for row in rows:
            writer.writerow(
                [
                    spreadsheet_safe(row["username"]),
                    row["site"],
                    row["urlMain"],
                    row["urlUser"],
                    row["status"],
                    row["httpStatus"] if row["httpStatus"] is not None else "",
                    row["queryTime"] if row["queryTime"] is not None else "",
                    spreadsheet_safe(row.get("email", "")),
                    spreadsheet_safe(row.get("emailSource", "")),
                    spreadsheet_safe(row.get("emailSourceUrl", "")),
                    spreadsheet_safe(row.get("emailSourceDate", "")),
                    spreadsheet_safe(row.get("emailSourceRepository", "")),
                    row["emailSourceCommitCount"],
                ]
            )
        summary_rows = email_summary_rows(summary)
        if summary_rows:
            writer.writerow([])
            writer.writerow(
                [
                    "username",
                    "public_email",
                    "site",
                    "public_email_source",
                    "public_email_source_url",
                    "public_email_source_date",
                    "public_email_repository",
                    "public_email_source_commit_count",
                ]
            )
            for item in summary_rows:
                writer.writerow(
                    [
                        spreadsheet_safe(item["username"]),
                        spreadsheet_safe(item["email"]),
                        item["site"],
                        spreadsheet_safe(item["source"]),
                        spreadsheet_safe(item["url"]),
                        spreadsheet_safe(item["date"]),
                        spreadsheet_safe(item["repository"]),
                        item["commitCount"],
                    ]
                )
        return Response(
            content="\ufeff" + buffer.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers=headers,
        )

    return Response(
        content=build_xlsx(rows, summary),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=headers,
    )


def build_xlsx(
    rows: list[dict[str, Any]], email_summary: list[dict[str, Any]] | None = None
) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "sherlock"
    columns = [
        "username",
        "name",
        "url_main",
        "url_user",
        "exists",
        "http_status",
        "response_time_s",
        "public_email",
        "public_email_source",
        "public_email_source_url",
        "public_email_source_date",
        "public_email_repository",
        "public_email_source_commit_count",
    ]
    sheet.append(columns)

    header_fill = PatternFill("solid", fgColor="0E7A4B")
    header_font = Font(bold=True, color="FFFFFF")
    for cell in sheet[1]:
        cell.fill = header_fill
        cell.font = header_font

    link_font = Font(color="0563C1", underline="single")
    for row in rows:
        sheet.append(
            [
                spreadsheet_safe(row["username"]),
                row["site"],
                row["urlMain"],
                row["urlUser"],
                row["status"],
                row["httpStatus"] if row["httpStatus"] is not None else "",
                row["queryTime"] if row["queryTime"] is not None else "",
                spreadsheet_safe(row.get("email", "")),
                spreadsheet_safe(row.get("emailSource", "")),
                spreadsheet_safe(row.get("emailSourceUrl", "")),
                spreadsheet_safe(row.get("emailSourceDate", "")),
                spreadsheet_safe(row.get("emailSourceRepository", "")),
                row["emailSourceCommitCount"],
            ]
        )
        row_index = sheet.max_row
        for column_index in (3, 4, 10):
            cell = sheet.cell(row=row_index, column=column_index)
            if isinstance(cell.value, str) and cell.value.startswith("http"):
                cell.hyperlink = cell.value
                cell.font = link_font

    widths = [18, 22, 32, 46, 12, 12, 16, 30, 22, 50, 14, 28, 18]
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    for column in ("E", "F", "G", "H", "I", "J", "K", "L", "M"):
        for cell in sheet[column][1:]:
            cell.alignment = Alignment(horizontal="left")
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions

    summary_rows = email_summary_rows(email_summary or [])
    if summary_rows:
        email_sheet = workbook.create_sheet("emails")
        email_sheet.append(
            [
                "username",
                "public_email",
                "site",
                "public_email_source",
                "public_email_source_url",
                "public_email_source_date",
                "public_email_repository",
                "public_email_source_commit_count",
            ]
        )
        for cell in email_sheet[1]:
            cell.fill = header_fill
            cell.font = header_font
        for item in summary_rows:
            email_sheet.append(
                [
                    spreadsheet_safe(item["username"]),
                    spreadsheet_safe(item["email"]),
                    item["site"],
                    spreadsheet_safe(item["source"]),
                    spreadsheet_safe(item["url"]),
                    spreadsheet_safe(item["date"]),
                    spreadsheet_safe(item["repository"]),
                    item["commitCount"],
                ]
            )
            row_index = email_sheet.max_row
            cell = email_sheet.cell(row=row_index, column=5)
            if isinstance(cell.value, str) and cell.value.startswith("http"):
                cell.hyperlink = cell.value
                cell.font = link_font

        email_widths = [18, 30, 22, 24, 50, 14, 28, 18]
        for index, width in enumerate(email_widths, start=1):
            email_sheet.column_dimensions[get_column_letter(index)].width = width
        for column in ("B", "C", "D", "E", "F", "G", "H"):
            for cell in email_sheet[column][1:]:
                cell.alignment = Alignment(horizontal="left")
        email_sheet.freeze_panes = "A2"
        email_sheet.auto_filter.ref = email_sheet.dimensions

    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


@app.get("/api/health")
def api_health():
    return {"status": "ok", "version": __version__}


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


def run() -> None:
    import uvicorn

    uvicorn.run("web.app:app", host=settings.host, port=settings.port)


if __name__ == "__main__":
    run()
