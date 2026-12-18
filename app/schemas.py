from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator


class StrictResponseModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Contacts(StrictResponseModel):
    email: str | None
    phone: str | None
    telegram: str | None
    website: str | None


class Employee(StrictResponseModel):
    full_name: str
    position: str
    is_current: bool
    linkedin_url: str
    location: str | None
    contacts: Contacts


class EmployeesResponse(StrictResponseModel):
    company_query: str
    company_found: str
    cached: bool
    total_found: int
    employees: list[Employee]


class ProfileEnrichment(StrictResponseModel):
    """Paid per-profile enrichment result; this is what prof_enrich:* caches."""

    linkedin_url: str
    full_name: str | None
    position: str | None
    company: str | None
    location: str | None
    email: str | None
    telegram: str | None
    website: str | None


class EnrichRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    linkedin_urls: list[HttpUrl] = Field(min_length=1, max_length=20)
    force_refresh: bool = False

    @field_validator("linkedin_urls")
    @classmethod
    def validate_linkedin_profiles(cls, urls: list[HttpUrl]) -> list[HttpUrl]:
        for url in urls:
            host = (url.host or "").lower()
            parts = [p for p in urlparse(str(url)).path.split("/") if p]
            if not (host == "linkedin.com" or host.endswith(".linkedin.com")):
                raise ValueError(f"{url} is not a linkedin.com URL")
            if len(parts) < 2 or parts[0].lower() != "in":
                raise ValueError(f"{url} is not a LinkedIn profile URL (expected linkedin.com/in/<id>)")
        return urls


class EnrichedEmployee(StrictResponseModel):
    full_name: str | None
    position: str | None
    company: str | None
    is_current: bool | None
    linkedin_url: str
    location: str | None
    contacts: Contacts
    from_cache: bool
    error: str | None


class EnrichResponse(StrictResponseModel):
    enriched_count: int
    from_cache_count: int
    failed_count: int
    employees: list[EnrichedEmployee]


class JobCreateResponse(StrictResponseModel):
    job_id: str
    status: str
    status_url: str


class JobStatusResponse(StrictResponseModel):
    job_id: str
    status: str
    result: EmployeesResponse | None
    error: str | None
    http_status: int | None = None
