import asyncio
import contextlib
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.harvest import HarvestAPIError, HarvestClient
from app.main import create_app
from app.ratelimit import SlidingWindowLimiter

KEY = {"X-API-Key": "svc-key"}


def make_settings(**kw) -> Settings:
    base = dict(service_api_key="svc-key", harvest_api_key="hv-key", retry_base_delay_seconds=0.0,
                retry_max_delay_seconds=0.0, rate_limit_per_minute=0)
    base.update(kw)
    return Settings(**base)


class FakeRedis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, ex=None):
        self.data[key] = value

    async def delete(self, key):
        self.data.pop(key, None)

    async def ping(self):
        return True


def lead(n: int, company="Acme", title="Head of Sales", desc=None):
    return {
        "linkedinUrl": f"https://www.linkedin.com/in/p{n}",
        "firstName": "Ivan", "lastName": f"P{n}",
        "location": [{"linkedinText": "Moscow"}],
        "currentPositions": [{"companyName": company, "title": title, "description": desc}],
    }


class FakeHarvest:
    def __init__(self, pages, profile_fail=()):
        self.pages = pages
        self.calls: list[tuple[str, dict]] = []
        self.profile_fail = set(profile_fail)

    async def get_json(self, path, params):
        self.calls.append((path, dict(params)))
        if path == "/linkedin/company-search":
            return {"elements": [{"name": "Acme", "linkedinUrl": "https://www.linkedin.com/company/acme"}]}
        if path == "/linkedin/lead-search":
            idx = int(params["page"]) - 1
            if idx >= len(self.pages):
                return {"elements": [], "pagination": {"hasNextPage": False}}
            return {"elements": self.pages[idx],
                    "pagination": {"hasNextPage": idx + 1 < len(self.pages)}}
        if path == "/linkedin/profile":
            if "query" not in params or "url" in params or "main" in params:
                raise AssertionError(
                    f"profile must be requested by 'query' without 'main' (else findEmail is ignored): {params}"
                )
            if params["query"] in self.profile_fail:
                raise HarvestAPIError(502, "boom")
            return {"element": {
                "firstName": "Anna", "lastName": "Lee", "linkedinUrl": params["query"],
                "currentPosition": [{"position": "CEO", "companyName": "Acme"}],
                "location": {"linkedinText": "Berlin"},
                "emails": [{"email": "old@acme.com", "deliverable": False, "qualityScore": 99},
                           {"email": "a@acme.com", "deliverable": True, "qualityScore": 90}],
                "websites": ["https://acme.com", "https://t.me/acme_ceo"]}}
        raise AssertionError(path)


@contextlib.contextmanager
def client_with(harvest, settings=None):
    app = create_app(settings or make_settings())
    with TestClient(app) as tc:
        app.state.redis = FakeRedis()
        app.state.harvest = harvest
        yield tc


def test_lead_search_uses_documented_params_and_paginates() -> None:
    pages = [[lead(1, title="Software Engineer"), lead(2)], [lead(3)], [lead(4)]]
    h = FakeHarvest(pages)
    with client_with(h) as tc:
        r = tc.get("/api/v1/employees", params={"company": "Acme", "limit": 3}, headers=KEY)
    assert r.status_code == 200
    assert [e["full_name"] for e in r.json()["employees"]] == ["Ivan P2", "Ivan P3", "Ivan P4"]
    lead_calls = [p for path, p in h.calls if path == "/linkedin/lead-search"]
    assert len(lead_calls) == 3
    assert lead_calls[0]["currentCompanies"] == "https://www.linkedin.com/company/acme"
    assert "currentCompany" not in lead_calls[0]
    assert len({p["sessionId"] for p in lead_calls}) == 1


def test_partial_enrichment_keeps_all_people_and_skips_cache() -> None:
    h = FakeHarvest([[lead(1), lead(2)]], profile_fail={"https://www.linkedin.com/in/p2"})
    with client_with(h) as tc:
        r = tc.get("/api/v1/employees", params={"company": "Acme", "find_email": True}, headers=KEY)
        body = r.json()
        assert r.status_code == 200 and body["total_found"] == 2
        assert body["employees"][0]["contacts"]["email"] == "a@acme.com"
        assert body["employees"][1]["contacts"]["email"] is None
        keys = tc.app.state.redis.data
        assert "prof_enrich:https://www.linkedin.com/in/p1" in keys
        assert "prof_enrich:https://www.linkedin.com/in/p2" not in keys  # failures are never cached


def test_all_enrichment_failures_raise() -> None:
    h = FakeHarvest([[lead(1)]], profile_fail={"https://www.linkedin.com/in/p1"})
    with client_with(h) as tc:
        r = tc.get("/api/v1/employees", params={"company": "Acme", "find_email": True}, headers=KEY)
    assert r.status_code == 502


def test_csv_and_auth() -> None:
    with client_with(FakeHarvest([[lead(1)]])) as tc:
        assert tc.get("/api/v1/employees", params={"company": "Acme"}).status_code == 401
        r = tc.get("/api/v1/employees", params={"company": "Acme", "format": "csv"}, headers=KEY)
    assert r.headers["content-type"].startswith("text/csv")
    assert "Ivan P1" in r.text


def test_job_lifecycle() -> None:
    with client_with(FakeHarvest([[lead(1)]])) as tc:
        r = tc.post("/api/v1/jobs", params={"company": "Acme"}, headers=KEY)
        assert r.status_code == 202
        job_id = r.json()["job_id"]
        assert r.json()["status_url"] == f"/api/v1/jobs/{job_id}"
        rec = None
        for _ in range(50):
            rec = tc.get(f"/api/v1/jobs/{job_id}", headers=KEY).json()
            if rec["status"] in ("done", "failed"):
                break
            time.sleep(0.05)
        assert rec["status"] == "done" and rec["result"]["total_found"] == 1
        csv_r = tc.get(f"/api/v1/jobs/{job_id}", params={"format": "csv"}, headers=KEY)
        assert "Ivan P1" in csv_r.text
        assert tc.get("/api/v1/jobs/00000000-0000-0000-0000-000000000000", headers=KEY).status_code == 404


def test_openapi_documents_job_and_employee_response_schemas() -> None:
    app = create_app(make_settings())
    openapi = app.openapi()
    create_schema = openapi["components"]["schemas"]["JobCreateResponse"]
    status_schema = openapi["components"]["schemas"]["JobStatusResponse"]
    employee_schema = openapi["components"]["schemas"]["EmployeesResponse"]
    assert set(create_schema["required"]) == {"job_id", "status", "status_url"}
    assert set(status_schema["required"]) == {"job_id", "status", "result", "error"}
    assert "employees" in employee_schema["required"]


def test_rate_limit_and_request_id() -> None:
    with client_with(FakeHarvest([[lead(1)]]), make_settings(rate_limit_per_minute=2)) as tc:
        codes = [tc.get("/api/v1/employees", params={"company": "Acme"}, headers=KEY).status_code for _ in range(3)]
        assert codes == [200, 200, 429]
        r = tc.get("/health", headers={"X-Request-ID": "bad id\nwith newline"})
        assert r.headers["X-Request-ID"] != "bad id\nwith newline"
        assert tc.get("/health", headers={"X-Request-ID": "abc-123"}).headers["X-Request-ID"] == "abc-123"


def test_limiter_window() -> None:
    lim = SlidingWindowLimiter(window_seconds=60)
    assert lim.retry_after("a", 1, now=0) is None
    assert lim.retry_after("a", 1, now=10) == pytest.approx(50)
    assert lim.retry_after("a", 1, now=61) is None


def _harvest_client(handler, retries=2):
    s = make_settings(harvest_max_retries=retries)
    http = httpx.AsyncClient(base_url="https://x.test", transport=httpx.MockTransport(handler))
    return HarvestClient(http, s)


def test_harvest_client_retries_then_succeeds_and_maps_errors() -> None:
    calls = {"n": 0}

    def flaky(request):
        calls["n"] += 1
        assert request.headers["X-API-Key"] == "hv-key"
        return httpx.Response(429 if calls["n"] < 3 else 200, json={"ok": True})

    assert asyncio.run(_harvest_client(flaky).get_json("/p", {})) == {"ok": True}
    assert calls["n"] == 3

    with pytest.raises(HarvestAPIError) as e:
        asyncio.run(_harvest_client(lambda r: httpx.Response(402)).get_json("/p", {}))
    assert e.value.http_status == 402
    with pytest.raises(HarvestAPIError) as e:
        asyncio.run(_harvest_client(lambda r: httpx.Response(500), retries=1).get_json("/p", {}))
    assert e.value.http_status == 502
    with pytest.raises(HarvestAPIError) as e:
        asyncio.run(_harvest_client(lambda r: httpx.Response(200, text="<html>")).get_json("/p", {}))
    assert e.value.http_status == 502


def test_rf_cis_filter_drops_foreign_leads_unless_disabled() -> None:
    spain = lead(1)
    spain["location"] = {"linkedinText": "Spain"}
    moscow = lead(2)
    moscow["location"] = {"linkedinText": "Moscow, Moscow City, Russia"}
    unknown = lead(3)
    unknown["location"] = None
    pages = [[spain, moscow, unknown]]

    with client_with(FakeHarvest(pages)) as tc:
        r = tc.get("/api/v1/employees", params={"company": "Acme"}, headers=KEY)
    assert r.status_code == 200
    assert [e["full_name"] for e in r.json()["employees"]] == ["Ivan P2", "Ivan P3"]

    with client_with(FakeHarvest(pages), make_settings(rf_cis_only=False)) as tc:
        r = tc.get("/api/v1/employees", params={"company": "Acme"}, headers=KEY)
    assert r.json()["total_found"] == 3
