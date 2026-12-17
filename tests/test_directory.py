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
