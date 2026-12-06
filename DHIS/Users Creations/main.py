#!/usr/bin/env python3
"""Create DHIS2 users from the KHIS accounts CSV file.

The script is safe to resume: rows whose status is ``created`` or
``already exists`` are skipped, and the CSV is saved after every attempted
creation. Run without ``--execute`` to validate and preview the import.
"""

from __future__ import annotations

import argparse
import csv
import logging
import os
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests
from requests.auth import HTTPBasicAuth


KHIS = "https://hiskenya.dha.go.ke"

KHIS_USERNAME = os.getenv("KHIS_USERNAME", "")
KHIS_PASSWORD = os.getenv("KHIS_PASSWORD", "")

DEFAULT_CSV = Path(__file__).with_name("KHIS-NEW-ACCOUNTS.csv")
REQUIRED_COLUMNS = {
    "FACILITY EMAIL",
    "CONTACT",
    "PERSON",
    "PHONE NUMBER",
    "USER NAME",
    "facility uid",
    "password",
    "status",
}
COMPLETED_STATUSES = {"created", "already exists"}

# Every imported user receives the same DHIS2 roles.
# CBr4MINBMPL is "Facility Online" in the exported KHIS user-role metadata.
USER_ROLE_UIDS = ("CBr4MINBMPL",)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("dhis2-user-import")


@dataclass(frozen=True)
class Config:
    base_url: str
    admin_username: str
    admin_password: str
    timeout: int

    @property
    def users_url(self) -> str:
        return f"{self.base_url.rstrip('/')}/api/users"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Validate or create DHIS2 users listed in a CSV file."
    )
    parser.add_argument(
        "--csv",
        type=Path,
        default=DEFAULT_CSV,
        help=f"input CSV (default: {DEFAULT_CSV.name})",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="create users; without this flag the script performs a dry run",
    )
    parser.add_argument(
        "--retry-completed",
        action="store_true",
        help="also process rows already marked created or already exists",
    )
    return parser.parse_args()


def normalize_base_url(value: str) -> str:
    value = value.strip().rstrip("/")
    if value and not value.startswith(("http://", "https://")):
        value = f"https://{value}"
    print(f"Using DHIS2 base URL: {value}")
    return value


def load_config(require_credentials: bool) -> Config:
    config = Config(
        base_url=normalize_base_url(KHIS),
        admin_username=KHIS_USERNAME.strip(),
        admin_password=KHIS_PASSWORD,
        timeout=int(os.getenv("DHIS2_TIMEOUT", "30")),
    )

    if require_credentials:
        missing = []
        if not config.base_url:
            missing.append("KHIS in main.py")
        if not config.admin_username:
            missing.append("KHIS_USERNAME")
        if not config.admin_password:
            missing.append("KHIS_PASSWORD")
        if missing:
            raise ValueError(
                "Missing required environment variable(s): " + ", ".join(missing)
            )
    return config


def read_csv(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    if not path.is_file():
        raise ValueError(f"CSV file does not exist: {path}")

    with path.open("r", encoding="utf-8-sig", newline="") as csv_file:
        reader = csv.DictReader(csv_file)
        fieldnames = reader.fieldnames or []
        missing = sorted(REQUIRED_COLUMNS.difference(fieldnames))
        if missing:
            raise ValueError("CSV is missing column(s): " + ", ".join(missing))
        return fieldnames, list(reader)


def save_csv(path: Path, fieldnames: list[str], rows: list[dict[str, str]]) -> None:
    """Atomically save import progress without risking a half-written CSV."""
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            newline="",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as csv_file:
            temp_path = Path(csv_file.name)
            writer = csv.DictWriter(csv_file, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)
        temp_path.replace(path)
    finally:
        if temp_path and temp_path.exists():
            temp_path.unlink()


def clean(row: dict[str, str], column: str) -> str:
    return (row.get(column) or "").strip()


def validate_row(row: dict[str, str]) -> list[str]:
    required_values = {
        "first name": clean(row, "CONTACT"),
        "surname": clean(row, "PERSON"),
        "username": clean(row, "USER NAME"),
        "password": clean(row, "password"),
        "facility UID": clean(row, "facility uid"),
    }
    return [name for name, value in required_values.items() if not value]


def build_payload(row: dict[str, str]) -> dict[str, Any]:
    organisation_unit = {"id": clean(row, "facility uid")}
    payload: dict[str, Any] = {
        "username": clean(row, "USER NAME"),
        "firstName": clean(row, "CONTACT"),
        "surname": clean(row, "PERSON"),
        "password": clean(row, "password"),
        "organisationUnits": [organisation_unit],
        "accountExpiry": None,
        "dataViewOrganisationUnits": [organisation_unit],
        "userRoles": [
            {
            "id": "hbc4yep4NsN"
            }
        ],
        "catDimensionConstraints": [],
        "cogsDimensionConstraints": [],
        "teiSearchOrganisationUnits": [],
        "userGroups": [
            {
            "id": "m6x1rKNA7DP"
            }]
    }

    email = clean(row, "FACILITY EMAIL")
    phone = clean(row, "PHONE NUMBER")
    if email:
        payload["email"] = email
    if phone:
        payload["phoneNumber"] = phone
        
    print(f"Payload for {payload['username']}: {payload}")
    return payload


def response_message(response: requests.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text.strip()[:300] or response.reason

    if isinstance(body, dict):
        for key in ("message", "description", "status"):
            if body.get(key):
                return str(body[key])[:300]
    return str(body)[:300]


def username_exists(
    session: requests.Session, config: Config, username: str
) -> bool:
    response = session.get(
        config.users_url,
        params={
            "filter": f"username:eq:{username}",
            "fields": "id,username",
            "paging": "false",
        },
        timeout=config.timeout,
    )
    response.raise_for_status()
    body = response.json()
    return bool(body.get("users", []))


def process_rows(
    path: Path,
    fieldnames: list[str],
    rows: list[dict[str, str]],
    config: Config,
    execute: bool,
    retry_completed: bool,
) -> tuple[int, int, int]:
    created = skipped = failed = 0
    session = requests.Session()
    session.auth = HTTPBasicAuth(config.admin_username, config.admin_password)
    session.headers.update({"Accept": "application/json"})

    for line_number, row in enumerate(rows, start=2):
        username = clean(row, "USER NAME") or f"row {line_number}"
        status = clean(row, "status").lower()

        if status in COMPLETED_STATUSES and not retry_completed:
            log.info("Skipping %s: status is %s", username, status)
            skipped += 1
            continue

        missing = validate_row(row)
        if missing:
            log.error("Cannot process %s: missing %s", username, ", ".join(missing))
            failed += 1
            if execute:
                row["status"] = "not created"
                save_csv(path, fieldnames, rows)
            continue

        if not execute:
            log.info("Would create %s at organisation unit %s", username, clean(row, "facility uid"))
            continue

        try:
            if username_exists(session, config, username):
                row["status"] = "already exists"
                skipped += 1
                log.info("Skipping %s: username already exists in DHIS2", username)
            else:
                print(f"Creating user {username} with payload: {build_payload(row)} URL: {config.users_url}")
                response = session.post(
                    config.users_url,
                    json=build_payload(row),
                    timeout=config.timeout,
                )
                print(f"Response for {username}: {response.status_code} - {response.text}")
                if response.ok:
                    row["status"] = "created"
                    created += 1
                    log.info("Created %s", username)
                else:
                    row["status"] = "not created"
                    failed += 1
                    log.error(
                        "Could not create %s (HTTP %s): %s",
                        username,
                        response.status_code,
                        response_message(response),
                    )
        except (requests.RequestException, ValueError) as exc:
            row["status"] = "not created"
            failed += 1
            log.error("Could not process %s: %s", username, exc)

        save_csv(path, fieldnames, rows)

    return created, skipped, failed


def main() -> int:
    args = parse_args()
    try:
        config = load_config(require_credentials=args.execute)
        fieldnames, rows = read_csv(args.csv)
    except (OSError, ValueError) as exc:
        log.error("%s", exc)
        return 2

    if not args.execute:
        log.info("DRY RUN: no users will be created and the CSV will not be changed")

    created, skipped, failed = process_rows(
        args.csv,
        fieldnames,
        rows,
        config,
        execute=args.execute,
        retry_completed=args.retry_completed,
    )
    action = "Created" if args.execute else "Ready to create"
    ready = created if args.execute else len(rows) - skipped - failed
    log.info("%s: %s | skipped: %s | invalid/failed: %s", action, ready, skipped, failed)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
