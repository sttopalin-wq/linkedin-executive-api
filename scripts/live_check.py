"""Live smoke test of the search pipeline against HarvestAPI.

Usage (from the repository root):
    python scripts/live_check.py "Яндекс" "Сбер" --limit 5
    python scripts/live_check.py "Яндекс" --limit 3 --find-email --save-raw

Reads HARVEST_API_KEY from .env (or the environment). Redis is not required:
cache reads/writes are stubbed, so every run spends real HarvestAPI requests.
With --save-raw every upstream response is written to debug/ (gitignored)
for inspecting the raw payloads and tuning filters.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Settings requires SERVICE_API_KEY, but this script never serves HTTP.
os.environ.setdefault("SERVICE_API_KEY", "local-smoke-test")

import httpx  # noqa: E402

from app.config import Settings  # noqa: E402
from app.directory import search_employees  # noqa: E402
from app.harvest import HarvestAPIError, HarvestClient  # noqa: E402
from app.schemas import EmployeesResponse  # noqa: E402


class NullRedis:
    """Cache stub: behaves like an empty, healthy Redis without persisting anything."""

    async def get(self, key: str) -> None:
        return None

    async def set(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def delete(self, *args: Any, **kwargs: Any) -> int:
        return 0

    async def ping(self) -> bool:
        return True


class RecordingHarvest:
    """Wraps HarvestClient and records every upstream call with its raw payload."""

    def __init__(self, inner: HarvestClient) -> None:
        self._inner = inner
        self.records: list[dict[str, Any]] = []

    async def get_json(self, path: str, params: dict[str, str]) -> Any:
        started = time.perf_counter()
        try:
            payload = await self._inner.get_json(path, params)
        except HarvestAPIError as exc:
            self.records.append(
                {
                    "path": path,
                    "params": params,
                    "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
                    "error": {"http_status": exc.http_status, "detail": exc.detail},
                }
            )
            raise
        self.records.append(
            {
                "path": path,
                "params": params,
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
                "payload": payload,
            }
        )
        return payload


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9а-яё]+", "_", value.casefold()).strip("_") or "company"


def _write_raw(raw_dir: Path, company: str, records: list[dict[str, Any]], result: dict[str, Any] | None) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    target = raw_dir / f"{stamp}_{_slug(company)}"
    target.mkdir(parents=True, exist_ok=True)
    for index, record in enumerate(records, start=1):
        endpoint = record["path"].rsplit("/", 1)[-1]
        (target / f"{index:02d}_{endpoint}.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    if result is not None:
        (target / "result.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return target


def _print_summary(company: str, response: EmployeesResponse, records: list[dict[str, Any]], elapsed: float) -> None:
    counts: dict[str, int] = {}
    lead_items = 0
    for record in records:
        endpoint = record["path"].rsplit("/", 1)[-1]
        counts[endpoint] = counts.get(endpoint, 0) + 1
        if endpoint == "lead-search" and isinstance(record.get("payload"), dict):
            elements = record["payload"].get("elements")
            if isinstance(elements, list):
                lead_items += len(elements)

    print(f"\n=== {company} ===")
    print(f"company_found : {response.company_found}")
    print(f"total_found   : {response.total_found}  (raw lead-search items seen: {lead_items})")
    print(f"upstream calls: {counts}  total {elapsed:.1f}s")
    for index, employee in enumerate(response.employees, start=1):
        contacts = employee.contacts
        print(f"  {index:>2}. {employee.full_name} | {employee.position} | {employee.location or '-'}")
        print(f"      {employee.linkedin_url}")
        print(
            "      contacts: "
            f"email={contacts.email or '-'} telegram={contacts.telegram or '-'} "
            f"website={contacts.website or '-'}"
        )


async def run(args: argparse.Namespace) -> int:
    try:
        settings = Settings(_env_file=ROOT / ".env")
    except Exception as exc:  # noqa: BLE001 - surface configuration problems plainly
        print(f"Configuration error: {exc}", file=sys.stderr)
        print("Fill HARVEST_API_KEY (and SERVICE_API_KEY) in .env first.", file=sys.stderr)
        return 2
    if not settings.harvest_api_key.get_secret_value().strip():
        print("HARVEST_API_KEY is empty.", file=sys.stderr)
        return 2

    timeout = httpx.Timeout(
        connect=settings.connect_timeout_seconds,
        read=settings.read_timeout_seconds,
        write=settings.write_timeout_seconds,
        pool=settings.pool_timeout_seconds,
    )
    exit_code = 0
    async with httpx.AsyncClient(
        base_url=settings.harvest_base_url.rstrip("/"),
        timeout=timeout,
        follow_redirects=False,
        headers={"Accept": "application/json"},
    ) as http_client:
        client = HarvestClient(http_client, settings)
        for company in args.companies:
            recording = RecordingHarvest(client)
            started = time.perf_counter()
            response: EmployeesResponse | None = None
            error: str | None = None
            try:
                response = await search_employees(
                    company=company,
                    limit=args.limit,
                    find_email=args.find_email,
                    force_refresh=True,
                    redis=NullRedis(),  # type: ignore[arg-type]
                    harvest=recording,  # type: ignore[arg-type]
                    settings=settings,
                )
            except HarvestAPIError as exc:
                error = f"HTTP {exc.http_status}: {exc.detail}"
            elapsed = time.perf_counter() - started

            if error is not None:
                exit_code = 1
                print(f"\n=== {company} ===")
                print(f"FAILED after {elapsed:.1f}s: {error}")
                for record in recording.records:
                    print(f"  [{record['elapsed_ms']} ms] {record['path']} {record['params']}")
                    if "error" in record:
                        print(f"      error: {record['error']}")
            else:
                assert response is not None
                _print_summary(company, response, recording.records, elapsed)

            if args.save_raw:
                target = _write_raw(
                    ROOT / "debug",
                    company,
                    recording.records,
                    response.model_dump(mode="json") if response is not None else None,
                )
                print(f"  raw: {target}")
    return exit_code


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass

    parser = argparse.ArgumentParser(description="Live HarvestAPI smoke test for the search pipeline.")
    parser.add_argument("companies", nargs="+", help="Company names to look up, e.g. \"Яндекс\" \"Сбер\"")
    parser.add_argument("--limit", type=int, default=5, help="Max leaders per company (default 5)")
    parser.add_argument("--find-email", action="store_true", help="Also run paid profile enrichment")
    parser.add_argument("--save-raw", action="store_true", help="Save raw upstream payloads to debug/")
    args = parser.parse_args()
    if not 1 <= args.limit <= 50:
        parser.error("--limit must be between 1 and 50")
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
