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
import re
import threading
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from sherlock_project import __version__
from sherlock_project.notify import QueryNotify
from sherlock_project.sherlock import (
    check_for_parameter,
    multiple_usernames,
    sherlock as run_sherlock,
)

BASE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = BASE_DIR.parent
LOCAL_MANIFEST = PROJECT_DIR / "sherlock_project" / "resources" / "data.json"
LIVE_MANIFEST = "https://data.sherlockproject.xyz"
STATIC_DIR = BASE_DIR / "static"

MAX_USERNAMES = 10
MAX_USERNAME_LENGTH = 64
MAX_CONCURRENT_JOBS = 2
JOB_TTL_SECONDS = 60 * 60
LIVE_CACHE_SECONDS = 10 * 60
TERMINAL_STATES = {"done", "cancelled", "error"}
STATUS_RANK = {"Claimed": 0, "Unknown": 1, "WAF": 2, "Illegal": 3, "Available": 4}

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
    return response


# ---------------------------------------------------------------------------
# Site manifests
# ---------------------------------------------------------------------------

_manifest_lock = threading.Lock()
_local_manifest: dict[str, dict[str, Any]] | None = None
_live_manifest: tuple[float, dict[str, dict[str, Any]]] | None = None


def _clean_manifest(data: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(data, dict):
        raise ValueError("Site list must be a JSON object.")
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
    if host.startswith("www."):
        host = host[4:]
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


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------

class SearchCancelled(Exception):
    """Raised inside the engine when the user cancels a running search."""


class JobNotifier(QueryNotify):
    def __init__(self, job: "Job", username: str):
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
job_slots = threading.BoundedSemaphore(MAX_CONCURRENT_JOBS)


def prune_jobs() -> None:
    cutoff = time.time() - JOB_TTL_SECONDS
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

        if job.cancel_event.is_set():
            job.finish("cancelled")
        else:
            job.finish("done")
    except SearchCancelled:
        job.finish("cancelled")
    except Exception as exc:  # Keep partial results visible.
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
    if len(expanded) > MAX_USERNAMES:
        raise HTTPException(
            status_code=400,
            detail=f"Too many usernames. The limit is {MAX_USERNAMES}, after {{?}} expansion.",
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
        "maxUsernames": MAX_USERNAMES,
        "liveManifest": LIVE_MANIFEST,
        "formats": ["json", "csv", "xlsx", "txt"],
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
def api_search(payload: SearchRequest):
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

    timeout = max(1.0, min(float(payload.timeout), 300.0))
    proxy = validate_proxy(payload.proxy)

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
    )
    with jobs_lock:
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
            ]
        )
        for row in rows:
            writer.writerow(
                [
                    row["username"],
                    row["site"],
                    row["urlMain"],
                    row["urlUser"],
                    row["status"],
                    row["httpStatus"] if row["httpStatus"] is not None else "",
                    row["queryTime"] if row["queryTime"] is not None else "",
                ]
            )
        return Response(
            content="\ufeff" + buffer.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers=headers,
        )

    return Response(
        content=build_xlsx(rows),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=headers,
    )


def build_xlsx(rows: list[dict[str, Any]]) -> bytes:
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
                row["username"],
                row["site"],
                row["urlMain"],
                row["urlUser"],
                row["status"],
                row["httpStatus"] if row["httpStatus"] is not None else "",
                row["queryTime"] if row["queryTime"] is not None else "",
            ]
        )
        row_index = sheet.max_row
        for column_index in (3, 4):
            cell = sheet.cell(row=row_index, column=column_index)
            if isinstance(cell.value, str) and cell.value.startswith("http"):
                cell.hyperlink = cell.value
                cell.font = link_font

    widths = [18, 22, 32, 46, 12, 12, 16]
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    for column in ("E", "F", "G"):
        for cell in sheet[column][1:]:
            cell.alignment = Alignment(horizontal="left")
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions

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
    import os

    import uvicorn

    uvicorn.run(
        "web.app:app",
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "3000")),
        log_level="info",
    )


if __name__ == "__main__":
    run()
