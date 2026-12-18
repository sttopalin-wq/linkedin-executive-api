import pytest
from pydantic import ValidationError

from app.company import company_variants, position_company_matches
from app.directory import extract_email, extract_telegram, is_leadership_title
from app.schemas import Contacts


def test_company_variant_includes_dictionary_brand_translation() -> None:
    assert company_variants("Яндекс") == ["Яндекс", "Yandex"]
    assert company_variants("Тинькофф") == ["Тинькофф", "T-Bank"]
    assert company_variants("  Sber  ") == ["Sber"]


def test_company_position_matches_by_linkedin_url() -> None:
    assert position_company_matches(
        company_name="Different localized name",
        company_url="https://www.linkedin.com/company/yandex/",
        target_company_url="https://www.linkedin.com/company/yandex",
        query_variants=["Яндекс", "Yandex"],
        found_company_name="Yandex",
    )


def test_company_position_matches_by_transliterated_name() -> None:
    assert position_company_matches(
        company_name="Yandex Cloud",
        company_url=None,
        target_company_url=None,
        query_variants=["Яндекс", "Yandex"],
        found_company_name="Yandex",
    )


def test_leadership_title_and_exclusions() -> None:
    assert is_leadership_title("Head of Product")
    assert is_leadership_title("Заместитель директора")
    assert not is_leadership_title("Assistant to the CEO")
    assert not is_leadership_title("Junior Product Manager")
    assert not is_leadership_title("Software Engineer")


def test_extracts_email_and_telegram_without_treating_email_as_handle() -> None:
    text = "Contact ivan.ivanov@example.com, Telegram @ivan_prod or https://t.me/teamlead"
    assert extract_email(text) == "ivan.ivanov@example.com"
    assert extract_telegram(text) == "@teamlead"
    assert extract_telegram("Write to user@example.com") is None


def test_contacts_contract_requires_all_keys_and_keeps_missing_values_null() -> None:
    contacts = Contacts(email=None, phone=None, telegram=None, website=None)
    assert contacts.model_dump() == {
        "email": None,
        "phone": None,
        "telegram": None,
        "website": None,
    }
    with pytest.raises(ValidationError):
        Contacts(email=None, phone=None, telegram=None)  # type: ignore[call-arg]


def test_company_match_rejects_unrelated_longer_names() -> None:
    assert not position_company_matches(
        company_name="Sberbank Insurance Holdings",
        company_url=None,
        target_company_url=None,
        query_variants=["Sber"],
        found_company_name="Sber",
    )


def test_csv_export_escapes_formulas() -> None:
    from app.main import employees_to_csv
    from app.schemas import Employee, EmployeesResponse

    resp = EmployeesResponse(
        company_query="x", company_found="x", cached=False, total_found=1,
        employees=[Employee(full_name="=cmd()", position="CEO", is_current=True,
                            linkedin_url="https://linkedin.com/in/a", location=None,
                            contacts=Contacts(email=None, phone=None, telegram=None, website=None))],
    )
    out = employees_to_csv(resp)
    assert "'=cmd()" in out and out.startswith("\ufeffful")


class _StubHarvest:
    def __init__(self, responses: dict[str, list[dict]]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    async def get_json(self, path, params):
        assert path == "/linkedin/company-search"
        self.calls.append(params["search"])
        return {"elements": self.responses.get(params["search"], [])}


def test_company_match_does_not_let_weak_original_variant_shadow_transliteration() -> None:
    import asyncio

    from app.directory import _company_match

    harvest = _StubHarvest(
        {
            "Сбер": [
                {"name": "Сбербанк Лизинг", "linkedinUrl": "https://www.linkedin.com/company/sber-leasing"}
            ],
            "Sber": [{"name": "Sber", "linkedinUrl": "https://www.linkedin.com/company/sber"}],
        }
    )
    name, url = asyncio.run(_company_match("Сбер", ["Сбер", "Sber"], harvest))
    assert (name, url) == ("Sber", "https://www.linkedin.com/company/sber")
    assert harvest.calls == ["Сбер", "Sber"]


def test_location_accepts_object_and_list_shapes() -> None:
    from app.directory import _location_text

    assert _location_text({"linkedinText": "Spain"}) == "Spain"
    assert _location_text([{"linkedinText": "Moscow, Russia"}]) == "Moscow, Russia"
    assert _location_text({"linkedinText": "  "}) is None
    assert _location_text(None) is None


def test_employee_cache_key_separates_geography_and_email_modes() -> None:
    from app.directory import employee_cache_key

    assert employee_cache_key("  Acme  ", 10, True, True) == (
        "emp:acme:10:true:rf_cis_only=true"
    )
    assert employee_cache_key("Acme", 10, True, False) == (
        "emp:acme:10:true:rf_cis_only=false"
    )


def test_company_match_exits_early_on_exact_hit() -> None:
    import asyncio

    from app.directory import _company_match

    harvest = _StubHarvest(
        {"Яндекс": [{"name": "Яндекс", "linkedinUrl": "https://www.linkedin.com/company/yandex"}]}
    )
    name, url = asyncio.run(_company_match("Яндекс", ["Яндекс", "Yandex"], harvest))
    assert (name, url) == ("Яндекс", "https://www.linkedin.com/company/yandex")
    assert harvest.calls == ["Яндекс"]


def test_email_selection_prefers_deliverable_then_trusted_then_quality() -> None:
    from app.directory import _email_from_profile

    live_risky = {"email": "agorn@avito.ru", "catchAllDomain": True, "validEmailServer": True,
                  "free": False, "status": "risky", "qualityScore": 60}
    assert _email_from_profile([live_risky]) == "agorn@avito.ru"

    trusted = {"email": "ok@acme.com", "validEmailServer": True, "status": "valid", "qualityScore": 70}
    assert _email_from_profile([live_risky, trusted]) == "ok@acme.com"

    deliverable_low = {"email": "low@acme.com", "deliverable": True, "qualityScore": 50}
    deliverable_high = {"email": "high@acme.com", "deliverable": True, "qualityScore": 90}
    assert _email_from_profile([deliverable_low, trusted, deliverable_high]) == "high@acme.com"

    assert _email_from_profile([]) is None
    assert _email_from_profile(None) is None
    assert _email_from_profile([{"email": "  "}, {"status": "valid"}]) is None


def test_rf_cis_location_filter() -> None:
    from app.location import is_rf_cis_location

    for allowed in (
        "Moscow, Moscow City, Russia",
        "Moscow Metropolitan Area",
        "Russia",
        "Saint Petersburg, Russia",
        "Almaty, Kazakhstan",
        "Minsk, Belarus",
        "Tashkent, Uzbekistan",
        "Санкт-Петербург, Россия",
        None,
        "",
    ):
        assert is_rf_cis_location(allowed), allowed
    for rejected in (
        "Spain",
        "Türkiye",
        "Dubai, United Arab Emirates",
        "Belgrade, Serbia",
        "London Area, United Kingdom",
        "Prague, Czechia",
        "Berlin, Germany",
    ):
        assert not is_rf_cis_location(rejected), rejected
