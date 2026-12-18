from pydantic import BaseModel, ConfigDict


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
