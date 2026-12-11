"""Tests for the Sherlock web API in ``web/app.py``.

The engine is replaced with a fake, so these tests never touch the network.
"""

from __future__ import annotations

import csv
import io
import threading
import time

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from web import app as web_app

SITES = ("GitHub", "Reddit")


class FakeResult:
    """Small stand-in for ``sherlock_project.result.QueryResult``."""

    def __init__(self, site_name: str, status: str, url_user: str = "", context: str = ""):
        self.site_name = site_name
        self.status = status
        self.site_url_user = url_user
        self.context = context
        self.query_time = 0.25


class FakeResponse:
    """Small stand-in for a ``requests`` response."""

    def __init__(self, payload, status_code: int = 200):
        self.payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self.payload


def fake_engine(plan: dict[str, tuple[str, int]] | None = None, delay: float = 0.0):
    """Build a fake engine that reports a fixed status for each site."""

    plan = plan or {"GitHub": ("Claimed", 200), "Reddit": ("Available", 404)}

    def engine(username, site_data, query_notify, proxy, timeout):
        results: dict[str, dict[str, object]] = {}
        for name in site_data:
            status, http_status = plan.get(name, ("Available", 404))
            url_user = (
                f"https://{name.lower()}.example/{username}"
                if status == "Claimed"
                else ""
            )
            query_notify.update(FakeResult(name, status, url_user=url_user))
            results[name] = {
                "status": status,
                "http_status": http_status,
                "url_user": url_user,
                "url_main": f"https://{name.lower()}.example",
            }
            if delay:
                time.sleep(delay)
        return results

    return engine


def endless_engine(username, site_data, query_notify, proxy, timeout):
    """Report results forever until the job is cancelled."""
    names = list(site_data)
    while True:
        for name in names:
            url_user = f"https://{name.lower()}.example/{username}"
            query_notify.update(FakeResult(name, "Claimed", url_user=url_user))
        time.sleep(0.02)


def failing_engine(before_failure: int = 0):
    """Report some rows, then raise like a broken engine."""

    def engine(username, site_data, query_notify, proxy, timeout):
        for name in list(site_data)[:before_failure]:
            url_user = f"https://{name.lower()}.example/{username}"
            query_notify.update(FakeResult(name, "Claimed", url_user=url_user))
        raise RuntimeError("engine exploded")

    return engine


@pytest.fixture()
def client():
    return TestClient(web_app.app)


@pytest.fixture(autouse=True)
def clean_jobs(monkeypatch):
    # Keep the shared test client well above the production limits, and turn on
    # the optional server features so the main tests can use them.
    monkeypatch.setattr(web_app.settings, "allow_proxy", True)
    monkeypatch.setattr(web_app.settings, "allow_live_manifest", True)
    monkeypatch.setattr(web_app.settings, "rate_limit_searches", 1000)
    monkeypatch.setattr(web_app.settings, "rate_window_seconds", 600)
    monkeypatch.setattr(web_app.settings, "max_pending_jobs", 100)
    monkeypatch.setattr(web_app.settings, "max_jobs_per_ip", 100)
    web_app.reset_rate_limits()
    web_app.reset_email_cache()
    with web_app.jobs_lock:
        web_app.jobs.clear()
    yield
    with web_app.jobs_lock:
        active = list(web_app.jobs.values())
    for job in active:
        job.cancel_event.set()
    deadline = time.time() + 5
    while time.time() < deadline:
        with web_app.jobs_lock:
            if all(job.state in web_app.TERMINAL_STATES for job in web_app.jobs.values()):
                break
        time.sleep(0.02)
    with web_app.jobs_lock:
        web_app.jobs.clear()


def wait_for(client: TestClient, job_id: str, states=("done",), timeout: float = 5.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        response = client.get(f"/api/jobs/{job_id}")
        assert response.status_code == 200, response.text
        last = response.json()
        if last["state"] in states:
            return last
        time.sleep(0.02)
    raise AssertionError(f"Job {job_id} did not reach {states}. Last snapshot: {last}")


def start_search(client: TestClient, **overrides):
    payload = {"usernames": ["alice"], "sites": list(SITES), "timeout": 5}
    payload.update(overrides)
    response = client.post("/api/search", json=payload)
    assert response.status_code == 202, response.text
    return response.json()


@pytest.fixture()
def finished_job(client, monkeypatch):
    monkeypatch.setattr(web_app, "run_sherlock", fake_engine())
    data = start_search(client, usernames=["alice"])
    wait_for(client, data["id"])
    return data["id"]


# ---------------------------------------------------------------------------
# Request validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides, fragment",
    [
        ({}, "at least one username"),
        ({"usernames": []}, "at least one username"),
        ({"usernames": ["   ", ",", ";"]}, "at least one username"),
        (
            {"usernames": [f"user{index}" for index in range(web_app.settings.max_usernames + 1)]},
            "Too many usernames",
        ),
        (
            {"usernames": ["x" * (web_app.MAX_USERNAME_LENGTH + 1)]},
            "too long",
        ),
        ({"usernames": ["bad\u0000name"]}, "control characters"),
        ({"usernames": ["alice"], "sites": ["NotARealSite"]}, "Unknown site"),
        ({"usernames": ["alice"], "proxy": "ftp://proxy.example:8080"}, "Proxy must start"),
    ],
)
def test_search_validation_errors(client, overrides, fragment):
    response = client.post("/api/search", json=overrides)
    assert response.status_code == 400, response.text
    assert fragment in response.json()["detail"]


@pytest.mark.parametrize(
    "body",
    [
        "not json",
        '{"usernames": "alice"}',
        '{"usernames": ["alice"], "timeout": "soon"}',
        '{"usernames": ["alice"], "include_nsfw": "maybe"}',
    ],
)
def test_search_rejects_bad_body(client, body):
    response = client.post(
        "/api/search", content=body, headers={"content-type": "application/json"}
    )
    assert response.status_code == 422, response.text


def test_username_normalization(client, monkeypatch):
    monkeypatch.setattr(web_app, "run_sherlock", fake_engine())
    data = start_search(client, usernames=["alice, bob; alice"], sites=["GitHub"])
    assert data["usernames"] == ["alice", "bob"]
    assert data["total"] == 2


def test_wildcard_username_expansion(client, monkeypatch):
    monkeypatch.setattr(web_app, "run_sherlock", fake_engine())
    data = start_search(client, usernames=["test{?}test"], sites=["GitHub"])
    assert data["usernames"] == ["test_test", "test-test", "test.test"]


def test_site_names_are_case_insensitive(client, monkeypatch):
    monkeypatch.setattr(web_app, "run_sherlock", fake_engine())
    data = start_search(client, sites=["github"])
    assert data["sites"] == 1
    with web_app.jobs_lock:
        job = web_app.jobs[data["id"]]
    assert job.site_names == ["GitHub"]


def test_timeout_is_clamped_and_proxy_is_kept(client, monkeypatch):
    calls: list[dict[str, object]] = []

    def recording_engine(username, site_data, query_notify, proxy, timeout):
        calls.append({"username": username, "proxy": proxy, "timeout": timeout})
        return fake_engine()(username, site_data, query_notify, proxy, timeout)

    monkeypatch.setattr(web_app, "run_sherlock", recording_engine)

    low = start_search(client, timeout=-5, proxy="socks5://127.0.0.1:9050")
    wait_for(client, low["id"])
    high = start_search(client, timeout=9999)
    wait_for(client, high["id"])

    assert calls[0]["timeout"] == 1.0
    assert calls[0]["proxy"] == "socks5://127.0.0.1:9050"
    assert calls[1]["timeout"] == 300.0


def test_proxy_option_can_be_disabled(client, monkeypatch):
    monkeypatch.setattr(web_app.settings, "allow_proxy", False)

    response = client.post(
        "/api/search",
        json={
            "usernames": ["alice"],
            "sites": ["GitHub"],
            "proxy": "socks5://127.0.0.1:9050",
        },
    )

    assert response.status_code == 400, response.text
    assert "turned off" in response.json()["detail"]


def test_unknown_job_returns_404(client):
    assert client.get("/api/jobs/nope").status_code == 404
    assert client.post("/api/jobs/nope/cancel").status_code == 404
    assert client.get("/api/jobs/nope/export/json").status_code == 404


def test_manifest_endpoints(client):
    meta = client.get("/api/meta").json()
    assert meta["formats"] == ["json", "csv", "xlsx", "txt"]
    assert meta["maxUsernames"] == web_app.settings.max_usernames

    sites = client.get("/api/sites?source=local").json()
    assert sites["count"] == len(web_app.load_local_manifest())
    assert sites["source"] == "local"

    site = client.get("/api/site?name=github").json()
    assert site["name"] == "GitHub"
    assert site["isNSFW"] is False

    assert client.get("/api/site?name=NotARealSite").status_code == 404
    assert client.get("/api/sites?source=bogus").status_code == 422


def test_live_manifest_source(client, monkeypatch):
    monkeypatch.setattr(
        web_app, "load_live_manifest", lambda *args, **kwargs: web_app.load_local_manifest()
    )
    response = client.get("/api/sites?source=live")
    assert response.status_code == 200
    assert response.json()["source"] == "live"


def test_live_manifest_can_be_disabled(client, monkeypatch):
    monkeypatch.setattr(web_app.settings, "allow_live_manifest", False)

    response = client.post(
        "/api/search",
        json={"usernames": ["alice"], "sites": ["GitHub"], "live_manifest": True},
    )

    assert response.status_code == 400, response.text
    assert "turned off" in response.json()["detail"]


def test_meta_reports_server_features(client, monkeypatch):
    monkeypatch.setattr(web_app.settings, "allow_proxy", False)
    monkeypatch.setattr(web_app.settings, "allow_live_manifest", False)
    monkeypatch.setattr(web_app.settings, "allow_email_lookup", False)

    meta = client.get("/api/meta").json()

    assert meta["features"] == {
        "proxy": False,
        "liveManifest": False,
        "publicEmails": False,
    }
    assert meta["maxUsernames"] == web_app.settings.max_usernames
    assert meta["maxTimeout"] == web_app.settings.max_timeout


def test_public_email_lookup_reads_only_public_fields(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    calls = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        if url.startswith("https://api.github.com/users/"):
            return FakeResponse(
                {
                    "email": "alice@example.com",
                    "updated_at": "2026-11-01T20:12:14Z",
                }
            )
        return FakeResponse(
            [
                {
                    "username": "Alice",
                    "public_email": "alice@work.example",
                    "updated_at": "2026-09-05T10:00:00Z",
                }
            ]
        )

    monkeypatch.setattr(web_app.requests, "get", fake_get)

    emails = web_app.lookup_public_emails(
        "alice", ["GitHub", "GitLab", "Reddit"], timeout=5
    )

    assert emails == {
        "GitHub": {
            "email": "alice@example.com",
            "source": "GitHub profile",
            "url": "https://github.com/alice",
            "date": "2026-11-01",
        },
        "GitLab": {
            "email": "alice@work.example",
            "source": "GitLab profile",
            "url": "https://gitlab.com/alice",
            "date": "2026-09-05",
        },
    }
    assert [call[0] for call in calls] == [
        "https://api.github.com/users/alice",
        "https://gitlab.com/api/v4/users",
    ]
    assert calls[0][1]["headers"]["User-Agent"] == "Sherlock-Web"
    assert calls[1][1]["params"] == {"username": "alice"}


def test_public_email_lookup_falls_back_to_public_commits(monkeypatch):
    calls = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        if url.startswith("https://api.github.com/users/"):
            return FakeResponse({"email": None})
        return FakeResponse(
            {
                "items": [
                    {
                        "html_url": "https://github.com/example/repo/commit/first",
                        "commit": {
                            "author": {
                                "email": "alice@example.com",
                                "date": "2026-12-03T09:00:00Z",
                            }
                        },
                    },
                    {
                        "html_url": "https://github.com/example/repo/commit/second",
                        "commit": {
                            "author": {
                                "email": "alice@example.com",
                                "date": "2026-12-03T18:00:00Z",
                            }
                        },
                    },
                    {
                        "html_url": "https://github.com/example/repo/commit/old",
                        "commit": {"author": {"email": "old@example.com"}},
                    },
                    {
                        "commit": {
                            "author": {"email": "123+alice@users.noreply.github.com"}
                        }
                    },
                ]
            }
        )

    monkeypatch.setattr(web_app.requests, "get", fake_get)

    emails = web_app.lookup_public_emails("alice", ["GitHub"])

    assert emails == {
        "GitHub": {
            "email": "alice@example.com",
            "source": "GitHub commits",
            "url": "https://github.com/example/repo/commit/second",
            "date": "2026-12-03",
            "repository": "example/repo",
            "commitCount": 2,
        }
    }
    assert calls[1][0] == "https://api.github.com/search/commits"
    assert calls[1][1]["params"] == {"q": "author:alice", "per_page": 20}


def test_public_email_lookup_ignores_private_addresses(monkeypatch):
    monkeypatch.setattr(
        web_app.requests,
        "get",
        lambda url, **kwargs: FakeResponse(
            {"email": None}
            if url.startswith("https://api.github.com/users/")
            else {
                "items": [
                    {
                        "commit": {
                            "author": {"email": "123+alice@users.noreply.github.com"}
                        }
                    }
                ]
            }
            if url.startswith("https://api.github.com/")
            else [{"username": "alice", "public_email": ""}]
        ),
    )

    assert web_app.lookup_public_emails("alice", ["GitHub", "GitLab"]) == {}


def test_public_email_lookup_caches_empty_results(monkeypatch):
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        if url.startswith("https://api.github.com/users/"):
            return FakeResponse({"email": None})
        if url.startswith("https://api.github.com/"):
            return FakeResponse({"items": []})
        return FakeResponse([{"username": "alice", "public_email": ""}])

    monkeypatch.setattr(web_app.requests, "get", fake_get)

    first = web_app.lookup_public_emails("alice", ["GitHub", "GitLab"])
    second = web_app.lookup_public_emails("alice", ["GitHub", "GitLab"])

    assert first == {}
    assert second == {}
    assert len(calls) == 3


def test_public_email_lookup_caches_missing_profile(monkeypatch):
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        if url.startswith("https://api.github.com/users/"):
            return FakeResponse({}, status_code=404)
        return FakeResponse({"items": []})

    monkeypatch.setattr(web_app.requests, "get", fake_get)

    assert web_app.lookup_public_emails("alice", ["GitHub"]) == {}
    assert web_app.lookup_public_emails("alice", ["GitHub"]) == {}
    assert len(calls) == 2


def test_public_email_cache_keeps_source_date(monkeypatch):
    calls = 0

    def fake_get(url, **kwargs):
        nonlocal calls
        calls += 1
        return FakeResponse(
            {
                "email": "alice@example.com",
                "html_url": "https://github.com/alice",
                "updated_at": "2026-11-01T20:12:14Z",
            }
        )

    monkeypatch.setattr(web_app.requests, "get", fake_get)

    expected = {
        "GitHub": {
            "email": "alice@example.com",
            "source": "GitHub profile",
            "url": "https://github.com/alice",
            "date": "2026-11-01",
        }
    }
    assert web_app.lookup_public_emails("alice", ["GitHub"]) == expected
    assert web_app.lookup_public_emails("alice", ["GitHub"]) == expected
    assert calls == 1


def test_public_email_lookup_does_not_cache_failures(monkeypatch):
    profile_calls = 0

    def fake_get(url, **kwargs):
        nonlocal profile_calls
        if url.startswith("https://api.github.com/users/"):
            profile_calls += 1
            if profile_calls == 1:
                raise RuntimeError("temporary failure")
            return FakeResponse({"email": "alice@example.com"})
        return FakeResponse({"items": []})

    monkeypatch.setattr(web_app.requests, "get", fake_get)

    assert web_app.lookup_public_emails("alice", ["GitHub"]) == {}
    assert web_app.lookup_public_emails("alice", ["GitHub"]) == {
        "GitHub": {
            "email": "alice@example.com",
            "source": "GitHub profile",
            "url": "https://github.com/alice",
        }
    }
    assert profile_calls == 2


def test_public_email_lookup_coalesces_concurrent_calls(monkeypatch):
    calls = 0
    results = []
    barrier = threading.Barrier(3)

    def fake_get(url, **kwargs):
        nonlocal calls
        calls += 1
        time.sleep(0.05)
        return FakeResponse({"email": "alice@example.com"})

    def worker():
        barrier.wait()
        results.append(web_app.lookup_public_emails("alice", ["GitHub"]))

    monkeypatch.setattr(web_app.requests, "get", fake_get)
    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(timeout=5)

    assert calls == 1
    assert results == [
        {
            "GitHub": {
                "email": "alice@example.com",
                "source": "GitHub profile",
                "url": "https://github.com/alice",
            }
        },
        {
            "GitHub": {
                "email": "alice@example.com",
                "source": "GitHub profile",
                "url": "https://github.com/alice",
            }
        },
    ]


def test_public_email_cache_expires(monkeypatch):
    calls = 0

    def fake_get(url, **kwargs):
        nonlocal calls
        calls += 1
        return FakeResponse({"email": "alice@example.com"})

    monkeypatch.setattr(web_app, "EMAIL_CACHE_SECONDS", 0.01)
    monkeypatch.setattr(web_app.requests, "get", fake_get)

    web_app.lookup_public_emails("alice", ["GitHub"])
    time.sleep(0.05)
    web_app.lookup_public_emails("alice", ["GitHub"])

    assert calls == 2


def test_public_email_lookup_proxy_omits_token_and_cache(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "secret")
    calls = []

    def fake_get(url, **kwargs):
        calls.append(kwargs)
        return FakeResponse({"email": "alice@example.com"})

    monkeypatch.setattr(web_app.requests, "get", fake_get)

    first = web_app.lookup_public_emails(
        "alice", ["GitHub"], proxy="socks5://127.0.0.1:1080"
    )
    second = web_app.lookup_public_emails(
        "alice", ["GitHub"], proxy="socks5://127.0.0.1:1080"
    )

    expected = {
        "GitHub": {
            "email": "alice@example.com",
            "source": "GitHub profile",
            "url": "https://github.com/alice",
        }
    }
    assert first == expected
    assert second == expected
    assert len(calls) == 2
    assert all("Authorization" not in call["headers"] for call in calls)


def test_public_source_url_rejects_non_http_values():
    assert web_app._public_source_url("javascript:alert(1)") == ""
    assert web_app._public_source_url("not a url") == ""
    assert (
        web_app._public_source_url("https://github.com/alice")
        == "https://github.com/alice"
    )


def test_public_email_lookup_can_be_disabled(client, monkeypatch):
    monkeypatch.setattr(web_app.settings, "allow_email_lookup", False)

    response = client.post(
        "/api/search",
        json={"usernames": ["alice"], "sites": ["GitHub"], "find_emails": True},
    )

    assert response.status_code == 400, response.text
    assert "email lookup is turned off" in response.json()["detail"]


def test_api_responses_are_not_cached(client):
    response = client.get("/api/meta")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"


# ---------------------------------------------------------------------------
# Search job lifecycle
# ---------------------------------------------------------------------------


def test_search_job_lifecycle(client, monkeypatch):
    monkeypatch.setattr(web_app, "run_sherlock", fake_engine())

    data = start_search(client, usernames=["alice", "bob"])
    assert data["sites"] == 2
    assert data["total"] == 4
    job_id = data["id"]

    done = wait_for(client, job_id)
    assert done["state"] == "done"
    assert done["completed"] == 4
    assert done["cursor"] == 4
    assert done["total"] == 4
    assert done["error"] is None
    assert done["current"] in {"alice", "bob"}
    assert len(done["results"]) == 4
    assert done["stats"] == {
        "claimed": 2,
        "available": 2,
        "unknown": 0,
        "illegal": 0,
        "waf": 0,
        "checked": 4,
    }

    for row in done["results"]:
        assert row["username"] in {"alice", "bob"}
        assert row["site"] in SITES
        assert row["status"] in {"Claimed", "Available"}
        assert row["httpStatus"] in {200, 404}
        if row["status"] == "Claimed":
            assert row["urlUser"].startswith("https://")
        else:
            assert row["urlUser"] == ""

    tail = client.get(f"/api/jobs/{job_id}?cursor=4").json()
    assert tail["results"] == []
    assert tail["cursor"] == 4
    assert tail["stats"]["checked"] == 4

    replay = client.get(f"/api/jobs/{job_id}?cursor=0").json()
    assert len(replay["results"]) == 4

    beyond = client.get(f"/api/jobs/{job_id}?cursor=999").json()
    assert len(beyond["results"]) == 4
    negative = client.get(f"/api/jobs/{job_id}?cursor=-5").json()
    assert len(negative["results"]) == 4


def test_search_finds_public_email_when_enabled(client, monkeypatch):
    monkeypatch.setattr(web_app, "run_sherlock", fake_engine())
    calls = []

    def fake_lookup(username, sites, timeout, proxy):
        calls.append((username, list(sites), timeout, proxy))
        return {
            "GitHub": {
                "email": "alice@example.com",
                "source": "GitHub profile",
                "url": "https://github.com/alice",
                "date": "2026-11-01",
            }
        }

    monkeypatch.setattr(web_app, "lookup_public_emails", fake_lookup)

    data = start_search(client, usernames=["alice"], find_emails=True)
    assert data["findEmails"] is True
    done = wait_for(client, data["id"])

    github = next(row for row in done["results"] if row["site"] == "GitHub")
    reddit = next(row for row in done["results"] if row["site"] == "Reddit")
    assert github["email"] == "alice@example.com"
    assert github["emailSource"] == "GitHub profile"
    assert github["emailSourceUrl"] == "https://github.com/alice"
    assert github["emailSourceDate"] == "2026-11-01"
    assert github["emailSourceRepository"] == ""
    assert github["emailSourceCommitCount"] == 0
    assert reddit["email"] == ""
    assert reddit["emailSource"] == ""
    assert reddit["emailSourceUrl"] == ""
    assert reddit["emailSourceDate"] == ""
    assert reddit["emailSourceRepository"] == ""
    assert reddit["emailSourceCommitCount"] == 0
    assert done["findEmails"] is True
    assert done["emailCount"] == 1
    assert done["emailSummary"] == [
        {
            "username": "alice",
            "emails": [
                {
                    "email": "alice@example.com",
                    "sources": [
                        {
                            "site": "GitHub",
                            "source": "GitHub profile",
                            "url": "https://github.com/alice",
                            "date": "2026-11-01",
                            "repository": "",
                            "commitCount": 0,
                        }
                    ],
                }
            ],
        }
    ]
    assert calls == [("alice", list(SITES), 5.0, None)]

    csv_text = (
        client.get(f"/api/jobs/{data['id']}/export/csv")
        .content.decode("utf-8-sig")
        .replace("\r\n", "\n")
    )
    results_text, summary_text = csv_text.split("\n\n", 1)
    csv_rows = list(csv.DictReader(io.StringIO(results_text)))
    github_csv = next(row for row in csv_rows if row["name"] == "GitHub")
    assert github_csv["public_email"] == "alice@example.com"
    assert github_csv["public_email_source"] == "GitHub profile"
    assert github_csv["public_email_source_url"] == "https://github.com/alice"
    assert github_csv["public_email_source_date"] == "2026-11-01"
    assert github_csv["public_email_repository"] == ""
    summary_rows = list(csv.DictReader(io.StringIO(summary_text)))
    assert summary_rows == [
        {
            "username": "alice",
            "public_email": "alice@example.com",
            "site": "GitHub",
            "public_email_source": "GitHub profile",
            "public_email_source_url": "https://github.com/alice",
            "public_email_source_date": "2026-11-01",
            "public_email_repository": "",
            "public_email_source_commit_count": "0",
        }
    ]

    payload = client.get(f"/api/jobs/{data['id']}/export/json").json()
    assert payload["emailSummary"] == done["emailSummary"]
    github_json = next(row for row in payload["results"] if row["site"] == "GitHub")
    assert github_json["emailSource"] == "GitHub profile"
    assert github_json["emailSourceUrl"] == "https://github.com/alice"
    assert github_json["emailSourceDate"] == "2026-11-01"
    assert github_json["emailSourceRepository"] == ""

    workbook = load_workbook(
        io.BytesIO(client.get(f"/api/jobs/{data['id']}/export/xlsx").content)
    )
    sheet = workbook["sherlock"]
    assert sheet.cell(row=1, column=8).value == "public_email"
    github_xlsx = next(
        index
        for index in range(2, sheet.max_row + 1)
        if sheet.cell(row=index, column=2).value == "GitHub"
    )
    assert sheet.cell(row=github_xlsx, column=8).value == "alice@example.com"
    assert sheet.cell(row=github_xlsx, column=9).value == "GitHub profile"
    assert sheet.cell(row=github_xlsx, column=11).value == "2026-11-01"
    assert sheet.cell(row=github_xlsx, column=12).value in (None, "")
    source_cell = sheet.cell(row=github_xlsx, column=10)
    assert source_cell.value == "https://github.com/alice"
    assert source_cell.hyperlink.target == "https://github.com/alice"

    email_sheet = workbook["emails"]
    assert [cell.value for cell in email_sheet[1]] == [
        "username",
        "public_email",
        "site",
        "public_email_source",
        "public_email_source_url",
        "public_email_source_date",
        "public_email_repository",
        "public_email_source_commit_count",
    ]
    assert email_sheet.cell(row=2, column=1).value == "alice"
    assert email_sheet.cell(row=2, column=2).value == "alice@example.com"
    assert email_sheet.cell(row=2, column=4).value == "GitHub profile"
    assert email_sheet.cell(row=2, column=6).value == "2026-11-01"
    assert email_sheet.cell(row=2, column=7).value in (None, "")
    assert email_sheet.cell(row=2, column=8).value in (0, None, "")
    email_link = email_sheet.cell(row=2, column=5)
    assert email_link.value == "https://github.com/alice"
    assert email_link.hyperlink.target == "https://github.com/alice"

    txt_lines = client.get(f"/api/jobs/{data['id']}/export/txt").text.splitlines()
    assert "Public emails:" in txt_lines
    assert (
        "alice | GitHub | alice@example.com | GitHub profile | "
        "https://github.com/alice | 2026-11-01"
    ) in txt_lines
    assert txt_lines[-1] == "Total Websites Username Detected On : 1"


def test_email_summary_groups_one_address_with_multiple_sources(client, monkeypatch):
    monkeypatch.setattr(
        web_app,
        "run_sherlock",
        fake_engine({"GitHub": ("Claimed", 200), "GitLab": ("Available", 404)}),
    )
    shared_email = "alice@example.com"

    def fake_lookup(*args, **kwargs):
        return {
            "GitHub": {
                "email": shared_email,
                "source": "GitHub commits",
                "url": "https://github.com/example/repo/commit/first",
                "date": "2026-12-03",
                "repository": "example/repo",
                "commitCount": 3,
            },
            "GitLab": {
                "email": shared_email,
                "source": "GitLab profile",
                "url": "https://gitlab.com/alice",
                "date": "2026-10-01",
            },
        }

    monkeypatch.setattr(web_app, "lookup_public_emails", fake_lookup)
    data = start_search(
        client, usernames=["alice"], sites=["GitHub", "GitLab"], find_emails=True
    )
    done = wait_for(client, data["id"])

    assert done["emailSummary"] == [
        {
            "username": "alice",
            "emails": [
                {
                    "email": shared_email,
                    "sources": [
                        {
                            "site": "GitHub",
                            "source": "GitHub commits",
                            "url": "https://github.com/example/repo/commit/first",
                            "date": "2026-12-03",
                            "repository": "example/repo",
                            "commitCount": 3,
                        },
                        {
                            "site": "GitLab",
                            "source": "GitLab profile",
                            "url": "https://gitlab.com/alice",
                            "date": "2026-10-01",
                            "repository": "",
                            "commitCount": 0,
                        },
                    ],
                }
            ],
        }
    ]

    text = (
        client.get(f"/api/jobs/{data['id']}/export/csv")
        .content.decode("utf-8-sig")
        .replace("\r\n", "\n")
    )
    _results_text, summary_text = text.split("\n\n", 1)
    summary_rows = list(csv.DictReader(io.StringIO(summary_text)))
    assert [row["public_email"] for row in summary_rows] == [shared_email, shared_email]
    assert [row["site"] for row in summary_rows] == ["GitHub", "GitLab"]
    assert [row["public_email_source_url"] for row in summary_rows] == [
        "https://github.com/example/repo/commit/first",
        "https://gitlab.com/alice",
    ]
    assert [row["public_email_source_date"] for row in summary_rows] == [
        "2026-12-03",
        "2026-10-01",
    ]
    assert [row["public_email_repository"] for row in summary_rows] == [
        "example/repo",
        "",
    ]
    assert [row["public_email_source_commit_count"] for row in summary_rows] == [
        "3",
        "0",
    ]

    github = next(row for row in done["results"] if row["site"] == "GitHub")
    assert github["emailSourceDate"] == "2026-12-03"
    assert github["emailSourceRepository"] == "example/repo"
    assert github["emailSourceCommitCount"] == 3

    workbook = load_workbook(
        io.BytesIO(client.get(f"/api/jobs/{data['id']}/export/xlsx").content)
    )
    email_sheet = workbook["emails"]
    assert email_sheet.max_row == 3
    assert [email_sheet.cell(row=row, column=2).value for row in (2, 3)] == [
        shared_email,
        shared_email,
    ]
    assert email_sheet.cell(row=2, column=6).value == "2026-12-03"
    assert email_sheet.cell(row=2, column=7).value == "example/repo"
    assert email_sheet.cell(row=2, column=8).value == 3
    assert email_sheet.cell(row=3, column=8).value in (0, None, "")
    assert email_sheet.cell(row=3, column=5).hyperlink.target == "https://gitlab.com/alice"
    assert email_sheet.cell(row=3, column=6).value == "2026-10-01"


def test_email_summary_groups_by_username(client, monkeypatch):
    monkeypatch.setattr(web_app, "run_sherlock", fake_engine())
    shared_email = "shared@example.com"

    def fake_lookup(username, *args, **kwargs):
        return {
            "GitHub": {
                "email": shared_email,
                "source": "GitHub profile",
                "url": f"https://github.com/{username}",
            }
        }

    monkeypatch.setattr(web_app, "lookup_public_emails", fake_lookup)
    data = start_search(
        client, usernames=["alice", "bob"], sites=["GitHub"], find_emails=True
    )
    done = wait_for(client, data["id"])

    assert [group["username"] for group in done["emailSummary"]] == ["alice", "bob"]
    assert [
        [item["email"] for item in group["emails"]] for group in done["emailSummary"]
    ] == [[shared_email], [shared_email]]
    assert [
        group["emails"][0]["sources"][0]["url"] for group in done["emailSummary"]
    ] == ["https://github.com/alice", "https://github.com/bob"]


def test_export_txt_includes_email_for_unclaimed_row(client, monkeypatch):
    monkeypatch.setattr(web_app, "run_sherlock", fake_engine({"GitHub": ("Unknown", 500)}))
    monkeypatch.setattr(
        web_app,
        "lookup_public_emails",
        lambda *args, **kwargs: {
            "GitHub": {
                "email": "alice@example.com",
                "source": "GitHub profile",
                "url": "https://github.com/alice",
            }
        },
    )

    data = start_search(client, sites=["GitHub"], find_emails=True)
    wait_for(client, data["id"])

    lines = client.get(f"/api/jobs/{data['id']}/export/txt").text.splitlines()
    assert (
        "alice | GitHub | alice@example.com | GitHub profile | "
        "https://github.com/alice"
    ) in lines
    assert lines[-1] == "Total Websites Username Detected On : 0"


def test_search_skips_public_email_lookup_by_default(client, monkeypatch):
    monkeypatch.setattr(web_app, "run_sherlock", fake_engine())
    calls = []
    monkeypatch.setattr(
        web_app,
        "lookup_public_emails",
        lambda *args, **kwargs: calls.append(args) or {},
    )

    data = start_search(client)
    wait_for(client, data["id"])

    assert calls == []


def test_search_uses_local_manifest_by_default(client, monkeypatch):
    monkeypatch.setattr(web_app, "run_sherlock", fake_engine())
    data = start_search(client)
    assert data["source"] == "local"


def test_search_rate_limit_per_address(client, monkeypatch):
    monkeypatch.setattr(web_app.settings, "rate_limit_searches", 2)
    monkeypatch.setattr(web_app.settings, "rate_window_seconds", 60)
    web_app.reset_rate_limits()
    monkeypatch.setattr(web_app, "run_sherlock", fake_engine())

    start_search(client)
    start_search(client)
    response = client.post(
        "/api/search",
        json={"usernames": ["alice"], "sites": list(SITES), "timeout": 5},
    )

    assert response.status_code == 429, response.text
    assert int(response.headers["retry-after"]) >= 1
    assert "Too many searches" in response.json()["detail"]


def test_forwarded_header_does_not_bypass_rate_limit(client, monkeypatch):
    monkeypatch.setattr(web_app.settings, "rate_limit_searches", 1)
    web_app.reset_rate_limits()
    monkeypatch.setattr(web_app, "run_sherlock", fake_engine())
    body = {"usernames": ["alice"], "sites": ["GitHub"], "timeout": 5}

    first = client.post(
        "/api/search", json=body, headers={"x-forwarded-for": "203.0.113.7"}
    )
    again = client.post(
        "/api/search", json=body, headers={"x-forwarded-for": "203.0.113.8"}
    )

    assert first.status_code == 202, first.text
    assert again.status_code == 429, again.text


def test_active_search_limit_per_address(client, monkeypatch):
    monkeypatch.setattr(web_app.settings, "max_jobs_per_ip", 1)
    monkeypatch.setattr(web_app, "run_sherlock", endless_engine)

    first = start_search(client)
    response = client.post(
        "/api/search",
        json={"usernames": ["alice"], "sites": list(SITES), "timeout": 5},
    )

    assert response.status_code == 429, response.text
    assert "active searches" in response.json()["detail"]

    client.post(f"/api/jobs/{first['id']}/cancel")
    wait_for(client, first["id"], states=("cancelled",))


def test_server_busy_when_pending_limit_is_reached(client, monkeypatch):
    monkeypatch.setattr(web_app.settings, "max_pending_jobs", 1)
    monkeypatch.setattr(web_app, "run_sherlock", endless_engine)

    first = start_search(client)
    response = client.post(
        "/api/search",
        json={"usernames": ["alice"], "sites": list(SITES), "timeout": 5},
    )

    assert response.status_code == 429, response.text
    assert "server is busy" in response.json()["detail"]

    client.post(f"/api/jobs/{first['id']}/cancel")
    wait_for(client, first["id"], states=("cancelled",))


# ---------------------------------------------------------------------------
# Cancellation
# ---------------------------------------------------------------------------


def test_cancel_running_search_keeps_partial_results(client, monkeypatch):
    monkeypatch.setattr(web_app, "run_sherlock", endless_engine)

    data = start_search(client, usernames=["alice"])
    job_id = data["id"]

    deadline = time.time() + 5
    partial = None
    while time.time() < deadline:
        partial = client.get(f"/api/jobs/{job_id}").json()
        if partial["completed"] >= 1:
            break
        time.sleep(0.02)
    assert partial is not None and partial["completed"] >= 1

    cancel = client.post(f"/api/jobs/{job_id}/cancel")
    assert cancel.status_code == 200
    assert cancel.json()["cancelling"] is True
    assert cancel.json()["id"] == job_id

    cancelled = wait_for(client, job_id, states=("cancelled",))
    assert cancelled["state"] == "cancelled"
    assert cancelled["completed"] >= 1
    assert len(cancelled["results"]) == cancelled["completed"]
    assert cancelled["stats"]["checked"] == cancelled["completed"]

    again = client.post(f"/api/jobs/{job_id}/cancel")
    assert again.status_code == 200


def test_cancel_finished_job_is_harmless(client, monkeypatch):
    monkeypatch.setattr(web_app, "run_sherlock", fake_engine())
    data = start_search(client)
    wait_for(client, data["id"])

    response = client.post(f"/api/jobs/{data['id']}/cancel")
    assert response.status_code == 200
    assert client.get(f"/api/jobs/{data['id']}").json()["state"] == "done"


# ---------------------------------------------------------------------------
# Engine errors
# ---------------------------------------------------------------------------


def test_engine_error_without_rows_blocks_export(client, monkeypatch):
    monkeypatch.setattr(web_app, "run_sherlock", failing_engine())
    data = start_search(client)
    job_id = data["id"]

    failed = wait_for(client, job_id, states=("error",))
    assert failed["state"] == "error"
    assert failed["results"] == []
    assert failed["completed"] == 0
    assert "RuntimeError: engine exploded" in failed["error"]

    for fmt in ("json", "csv", "xlsx", "txt"):
        response = client.get(f"/api/jobs/{job_id}/export/{fmt}")
        assert response.status_code == 409, (fmt, response.text)
        assert "engine exploded" in response.json()["detail"]


@pytest.mark.parametrize("fmt", ["json", "csv", "xlsx", "txt"])
def test_engine_error_with_rows_still_exports(client, monkeypatch, fmt):
    monkeypatch.setattr(web_app, "run_sherlock", failing_engine(before_failure=1))
    data = start_search(client)
    job_id = data["id"]

    failed = wait_for(client, job_id, states=("error",))
    assert failed["state"] == "error"
    assert failed["completed"] == 1
    assert len(failed["results"]) == 1
    assert failed["results"][0]["site"] == "GitHub"
    assert failed["results"][0]["status"] == "Claimed"
    assert "RuntimeError: engine exploded" in failed["error"]

    response = client.get(f"/api/jobs/{job_id}/export/{fmt}")
    assert response.status_code == 200, response.text
    assert "attachment" in response.headers["content-disposition"]

    if fmt == "json":
        payload = response.json()
        assert payload["state"] == "error"
        assert [row["site"] for row in payload["results"]] == ["GitHub"]
    elif fmt == "csv":
        rows = list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))
        assert [row["name"] for row in rows] == ["GitHub"]
    elif fmt == "xlsx":
        sheet = load_workbook(io.BytesIO(response.content))["sherlock"]
        assert sheet.max_row == 2
        assert sheet.cell(row=2, column=2).value == "GitHub"
    else:
        lines = response.text.strip().splitlines()
        assert lines[0] == "https://github.example/alice"
        assert lines[-1] == "Total Websites Username Detected On : 1"


# ---------------------------------------------------------------------------
# Exports
# ---------------------------------------------------------------------------


def test_export_refused_while_running(client, monkeypatch):
    monkeypatch.setattr(web_app, "run_sherlock", endless_engine)
    data = start_search(client)
    job_id = data["id"]

    deadline = time.time() + 5
    while time.time() < deadline:
        if client.get(f"/api/jobs/{job_id}").json()["completed"] >= 1:
            break
        time.sleep(0.02)

    for fmt in ("json", "csv", "xlsx", "txt"):
        response = client.get(f"/api/jobs/{job_id}/export/{fmt}")
        assert response.status_code == 409, (fmt, response.text)

    client.post(f"/api/jobs/{job_id}/cancel")
    wait_for(client, job_id, states=("cancelled",))


def test_export_rejects_unknown_format(client, finished_job):
    response = client.get(f"/api/jobs/{finished_job}/export/pdf")
    assert response.status_code == 404


def test_export_json(client, finished_job):
    response = client.get(f"/api/jobs/{finished_job}/export/json")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert "attachment" in response.headers["content-disposition"]
    assert response.headers["content-disposition"].endswith('.json"')

    payload = response.json()
    assert payload["usernames"] == ["alice"]
    assert payload["emailSummary"] == []
    assert payload["sitesChecked"] == 2
    assert payload["state"] == "done"
    assert payload["stats"]["claimed"] == 1
    assert payload["stats"]["available"] == 1
    assert len(payload["results"]) == 2
    by_site = {row["site"]: row for row in payload["results"]}
    assert by_site["GitHub"]["status"] == "Claimed"
    assert by_site["GitHub"]["httpStatus"] == 200
    assert by_site["Reddit"]["status"] == "Available"


def test_export_csv(client, finished_job):
    response = client.get(f"/api/jobs/{finished_job}/export/csv")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "attachment" in response.headers["content-disposition"]
    assert response.content.startswith(b"\xef\xbb\xbf")

    text = response.content.decode("utf-8-sig")
    rows = list(csv.DictReader(io.StringIO(text)))
    assert len(rows) == 2
    assert "\n\n" not in text
    assert list(rows[0]) == [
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
    assert {row["name"] for row in rows} == set(SITES)
    github = next(row for row in rows if row["name"] == "GitHub")
    assert github["username"] == "alice"
    assert github["exists"] == "Claimed"
    assert github["http_status"] == "200"
    assert github["response_time_s"] == "0.25"


def test_export_xlsx(client, finished_job):
    response = client.get(f"/api/jobs/{finished_job}/export/xlsx")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert "attachment" in response.headers["content-disposition"]

    workbook = load_workbook(io.BytesIO(response.content))
    assert workbook.sheetnames == ["sherlock"]
    sheet = workbook["sherlock"]
    assert sheet.max_row == 3
    header = [cell.value for cell in sheet[1]]
    assert header == [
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
    names = {sheet.cell(row=index, column=2).value for index in (2, 3)}
    assert names == set(SITES)
    github_row = next(
        index for index in (2, 3) if sheet.cell(row=index, column=2).value == "GitHub"
    )
    link_cell = sheet.cell(row=github_row, column=4)
    assert link_cell.value == "https://github.example/alice"
    assert link_cell.hyperlink.target == "https://github.example/alice"


@pytest.mark.parametrize(
    "username, expected",
    [
        ("=2+2", "'=2+2"),
        ("+2+2", "'+2+2"),
        ("-2+2", "'-2+2"),
        ("@SUM(A1:A2)", "'@SUM(A1:A2)"),
        ("alice", "alice"),
    ],
)
def test_export_csv_sanitizes_formula_usernames(
    client, monkeypatch, username, expected
):
    monkeypatch.setattr(web_app, "run_sherlock", fake_engine())
    data = start_search(client, usernames=[username], sites=["GitHub"])
    wait_for(client, data["id"])

    response = client.get(f"/api/jobs/{data['id']}/export/csv")
    assert response.status_code == 200, response.text
    rows = list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))
    assert [row["username"] for row in rows] == [expected]


@pytest.mark.parametrize(
    "username, expected",
    [
        ("=2+2", "'=2+2"),
        ("+2+2", "'+2+2"),
        ("-2+2", "'-2+2"),
        ("@SUM(A1:A2)", "'@SUM(A1:A2)"),
        ("alice", "alice"),
    ],
)
def test_export_xlsx_sanitizes_formula_usernames(
    client, monkeypatch, username, expected
):
    monkeypatch.setattr(web_app, "run_sherlock", fake_engine())
    data = start_search(client, usernames=[username], sites=["GitHub"])
    wait_for(client, data["id"])

    response = client.get(f"/api/jobs/{data['id']}/export/xlsx")
    assert response.status_code == 200, response.text
    sheet = load_workbook(io.BytesIO(response.content))["sherlock"]
    cell = sheet.cell(row=2, column=1)
    assert cell.value == expected
    assert cell.data_type == "s"


def test_export_txt(client, finished_job):
    response = client.get(f"/api/jobs/{finished_job}/export/txt")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert "attachment" in response.headers["content-disposition"]

    lines = response.text.strip().splitlines()
    assert lines[0] == "https://github.example/alice"
    assert len(lines) == 2
    assert lines[-1] == "Total Websites Username Detected On : 1"


def test_export_found_only_filter(client, finished_job):
    payload = client.get(
        f"/api/jobs/{finished_job}/export/json?found_only=true"
    ).json()
    assert [row["site"] for row in payload["results"]] == ["GitHub"]

    text = client.get(f"/api/jobs/{finished_job}/export/csv?found_only=true").content
    rows = list(csv.DictReader(io.StringIO(text.decode("utf-8-sig"))))
    assert [row["name"] for row in rows] == ["GitHub"]


def test_export_xlsx_found_only(client, finished_job):
    response = client.get(f"/api/jobs/{finished_job}/export/xlsx?found_only=true")
    workbook = load_workbook(io.BytesIO(response.content))
    sheet = workbook["sherlock"]
    assert sheet.max_row == 2
    assert sheet.cell(row=2, column=2).value == "GitHub"


def test_export_txt_uses_claimed_urls_only(client, finished_job):
    text = client.get(f"/api/jobs/{finished_job}/export/txt").text
    assert "reddit.example" not in text


def test_exports_sort_claimed_first(client, monkeypatch):
    monkeypatch.setattr(web_app, "run_sherlock", fake_engine({"GitHub": ("Available", 404)}))
    data = start_search(client, sites=["GitHub"])
    wait_for(client, data["id"])
    payload = client.get(f"/api/jobs/{data['id']}/export/json").json()
    assert payload["stats"]["claimed"] == 0
    assert payload["results"][0]["status"] == "Available"
