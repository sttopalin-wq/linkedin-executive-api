from app.config import Settings

from tests.test_service import KEY, FakeHarvest, client_with, lead, make_settings


def count(h: FakeHarvest, path: str) -> int:
    return sum(1 for p, _ in h.calls if p == path)


def test_default_limit_is_five_and_configurable() -> None:
    assert make_settings().default_limit == 5
    pages = [[lead(i) for i in range(1, 9)]]
    with client_with(FakeHarvest(pages)) as tc:
        r = tc.get("/api/v1/employees", params={"company": "Acme"}, headers=KEY)
        assert r.json()["total_found"] == 5
        r = tc.post("/api/v1/jobs", params={"company": "Acme"}, headers=KEY)
        assert r.status_code == 202
    with client_with(FakeHarvest(pages), make_settings(default_limit=2)) as tc:
        assert tc.get("/api/v1/employees", params={"company": "Acme"}, headers=KEY).json()["total_found"] == 2
    schema_default = [p for p in tc.app.openapi()["paths"]["/api/v1/employees"]["get"]["parameters"] if p["name"] == "limit"][0]
    assert schema_default["schema"]["default"] == 2


def test_find_email_after_plain_search_reuses_company_and_leads() -> None:
    h = FakeHarvest([[lead(i) for i in range(1, 8)]])
    with client_with(h) as tc:
        r1 = tc.get("/api/v1/employees", params={"company": "Acme", "limit": 5, "find_email": False}, headers=KEY)
        assert r1.status_code == 200 and r1.json()["cached"] is False
        assert count(h, "/linkedin/company-search") == 1
        assert count(h, "/linkedin/lead-search") == 1
        assert count(h, "/linkedin/profile") == 0
        assert all(e["contacts"]["email"] is None for e in r1.json()["employees"])

        r2 = tc.get("/api/v1/employees", params={"company": "Acme", "limit": 5, "find_email": True}, headers=KEY)
        assert r2.status_code == 200
        assert all(e["contacts"]["email"] == "a@acme.com" for e in r2.json()["employees"])
        assert count(h, "/linkedin/company-search") == 1  # not repeated
        assert count(h, "/linkedin/lead-search") == 1     # not repeated
        assert count(h, "/linkedin/profile") == 5

        # Third call: everything cached, no paid calls, and cached emails are mixed in for free.
        r3 = tc.get("/api/v1/employees", params={"company": "Acme", "limit": 5}, headers=KEY)
        assert r3.json()["cached"] is True
        assert r3.json()["employees"][0]["contacts"]["email"] == "a@acme.com"
        r4 = tc.get("/api/v1/employees", params={"company": "Acme", "limit": 5, "find_email": True}, headers=KEY)
        assert r4.json()["cached"] is True
        assert (count(h, "/linkedin/company-search"), count(h, "/linkedin/lead-search"), count(h, "/linkedin/profile")) == (1, 1, 5)
        assert {"comp:acme", "leads:acme:rf_cis"} <= set(tc.app.state.redis.data)


def test_find_email_pays_only_for_profiles_not_yet_enriched() -> None:
    h = FakeHarvest([[lead(i) for i in range(1, 6)]])
    with client_with(h) as tc:
        tc.post("/api/v1/employees/enrich",
                json={"linkedin_urls": ["https://www.linkedin.com/in/p1/", "https://linkedin.com/in/P2?x=1"]}, headers=KEY)
        assert count(h, "/linkedin/profile") == 2
        tc.get("/api/v1/employees", params={"company": "Acme", "limit": 5, "find_email": True}, headers=KEY)
        assert count(h, "/linkedin/profile") == 5  # only p3..p5 were paid


def test_force_refresh_bypasses_all_layers() -> None:
    h = FakeHarvest([[lead(1)]])
    with client_with(h) as tc:
        p = {"company": "Acme", "limit": 1, "find_email": True}
        tc.get("/api/v1/employees", params=p, headers=KEY)
        tc.get("/api/v1/employees", params={**p, "force_refresh": True}, headers=KEY)
    assert (count(h, "/linkedin/company-search"), count(h, "/linkedin/lead-search"), count(h, "/linkedin/profile")) == (2, 2, 2)


def test_larger_limit_than_cached_refetches_leads_only_when_needed() -> None:
    h = FakeHarvest([[lead(i) for i in range(1, 4)], [lead(i) for i in range(4, 9)]])
    with client_with(h) as tc:
        tc.get("/api/v1/employees", params={"company": "Acme", "limit": 2}, headers=KEY)
        assert count(h, "/linkedin/lead-search") == 1
        tc.get("/api/v1/employees", params={"company": "Acme", "limit": 2}, headers=KEY)
        assert count(h, "/linkedin/lead-search") == 1
        r = tc.get("/api/v1/employees", params={"company": "Acme", "limit": 7}, headers=KEY)
        assert r.json()["total_found"] == 7
        assert count(h, "/linkedin/company-search") == 1


def test_enrich_endpoint_validation() -> None:
    with client_with(FakeHarvest([])) as tc:
        def post(body):
            return tc.post("/api/v1/employees/enrich", json=body, headers=KEY)

        assert post({"linkedin_urls": []}).status_code == 422
        assert post({"linkedin_urls": ["https://example.com/in/x"]}).status_code == 422
        assert post({"linkedin_urls": ["https://evil-linkedin.com/in/x"]}).status_code == 422
        assert post({"linkedin_urls": ["https://www.linkedin.com/company/acme"]}).status_code == 422
        assert post({"linkedin_urls": ["not a url"]}).status_code == 422
        too_many = [f"https://www.linkedin.com/in/u{i}" for i in range(21)]
        assert post({"linkedin_urls": too_many}).status_code == 422
        assert tc.post("/api/v1/employees/enrich", json={"linkedin_urls": ["https://www.linkedin.com/in/a"]}).status_code == 401


def test_enrich_endpoint_cache_partial_failure_and_dedupe() -> None:
    h = FakeHarvest([], profile_fail={"https://www.linkedin.com/in/bad"})
    urls = ["https://www.linkedin.com/in/good", "https://linkedin.com/in/GOOD/", "https://www.linkedin.com/in/bad"]
    with client_with(h) as tc:
        r = tc.post("/api/v1/employees/enrich", json={"linkedin_urls": urls}, headers=KEY)
        body = r.json()
        assert r.status_code == 200
        assert (body["enriched_count"], body["from_cache_count"], body["failed_count"]) == (1, 0, 1)
        good, bad = body["employees"]
        assert good["contacts"] == {"email": "a@acme.com", "phone": None, "telegram": "@acme_ceo", "website": "https://acme.com"}
        assert good["full_name"] == "Anna Lee" and good["position"] == "CEO" and good["company"] == "Acme"
        assert good["location"] == "Berlin" and good["error"] is None
        assert bad["error"] and bad["contacts"]["email"] is None
        assert count(h, "/linkedin/profile") == 2  # duplicate 'good' fetched once
        keys = tc.app.state.redis.data
        assert "prof_enrich:https://www.linkedin.com/in/good" in keys
        assert "prof_enrich:https://www.linkedin.com/in/bad" not in keys

        # Second call: good comes from cache, bad is retried (never cached).
        r2 = tc.post("/api/v1/employees/enrich", json={"linkedin_urls": urls}, headers=KEY).json()
        assert (r2["enriched_count"], r2["from_cache_count"], r2["failed_count"]) == (1, 1, 1)
        assert count(h, "/linkedin/profile") == 3

        # force_refresh re-pays.
        tc.post("/api/v1/employees/enrich", json={"linkedin_urls": urls[:1], "force_refresh": True}, headers=KEY)
        assert count(h, "/linkedin/profile") == 4
        assert isinstance(tc.app.state.settings, Settings)


def test_geo_filter_state_is_part_of_leads_cache_key() -> None:
    foreign = lead(9)
    foreign["location"] = [{"linkedinText": "San Francisco, United States"}]
    pages = [[foreign, lead(1)]]
    with client_with(FakeHarvest(pages)) as tc:
        r = tc.get("/api/v1/employees", params={"company": "Acme", "limit": 5}, headers=KEY)
        assert [e["full_name"] for e in r.json()["employees"]] == ["Ivan P1"]
        assert "leads:acme:rf_cis" in tc.app.state.redis.data
    with client_with(FakeHarvest(pages), make_settings(rf_cis_only=False)) as tc:
        r = tc.get("/api/v1/employees", params={"company": "Acme", "limit": 5}, headers=KEY)
        assert r.json()["total_found"] == 2
        assert "leads:acme" in tc.app.state.redis.data
