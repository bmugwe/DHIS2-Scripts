#!/usr/bin/env python3
"""Create DHIS2 data elements from the Amref targets CSV file.

Each unique data element is POSTed to ``/api/dataElements`` using a thread
pool. Every attempt is logged to the console and to a log file, and a results
CSV records the outcome (created / skipped / failed) with the reason.

Data elements that already exist on the server (matched by name, short name
or code) are skipped, so the script is safe to re-run after a partial import.
Run with ``--dry-run`` to validate the CSV and preview payloads without
posting anything.
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


# ---------------------------------------------------------------------------
# Configuration: fill these in (or set the matching environment variables).
# ---------------------------------------------------------------------------
DHIS2_URL = os.getenv("AMREF_DHIS2_URL", "")  # e.g. "https://play.dhis2.org/2.40.0"
DHIS2_USERNAME = os.getenv("AMREF_DHIS2_USERNAME", "")
DHIS2_PASSWORD = os.getenv("AMREF_DHIS2_PASSWORD", "")

MAX_WORKERS = 10  # number of concurrent POST requests
REQUEST_TIMEOUT = 60  # seconds

HERE = Path(__file__).resolve().parent
DEFAULT_CSV = HERE / "Dhis Amref Dataelement upload Targets.csv"
LOG_DIR = HERE / "logs"

REQUIRED_COLUMNS = {
    "Name",
    "UID",
    "Short name",
    "Code",
    "Description",
    "Form name",
    "Domain type",
    "Value type",
    "Aggregation operator",
    "Category combination UID",
}
RESULT_FIELDS = ["row", "name", "short_name", "code", "status", "uid", "http_status", "reason"]

log = logging.getLogger("dhis2-dataelement-import")


def setup_logging(log_file: Path) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)-8s %(message)s", "%Y-%m-%d %H:%M:%S")
    log.setLevel(logging.INFO)
    for handler in (logging.StreamHandler(sys.stdout), logging.FileHandler(log_file, encoding="utf-8")):
        handler.setFormatter(fmt)
        log.addHandler(handler)


@dataclass
class DataElementRow:
    row: int  # line number in the CSV (header is line 1)
    payload: dict[str, Any]

    @property
    def name(self) -> str:
        return self.payload["name"]


# ---------------------------------------------------------------------------
# CSV handling
# ---------------------------------------------------------------------------
def build_payload(record: dict[str, str]) -> dict[str, Any]:
    def value(column: str) -> str:
        return (record.get(column) or "").strip()

    payload: dict[str, Any] = {
        "name": value("Name"),
        "shortName": value("Short name"),
        "domainType": value("Domain type") or "AGGREGATE",
        "valueType": value("Value type"),
        "aggregationType": value("Aggregation operator"),
        "categoryCombo": {"id": value("Category combination UID")},
        "zeroIsSignificant": False,
    }
    optional = {
        "id": value("UID"),
        "code": value("Code"),
        "description": value("Description"),
        "formName": value("Form name"),
    }
    payload.update({key: val for key, val in optional.items() if val})
    return payload


def validate_payload(payload: dict[str, Any]) -> str | None:
    """Return a reason string if the payload is invalid, else None."""
    missing = [
        key
        for key in ("name", "shortName", "valueType", "aggregationType")
        if not payload.get(key)
    ]
    if not payload["categoryCombo"]["id"]:
        missing.append("categoryCombo")
    if missing:
        return f"missing required field(s): {', '.join(missing)}"
    if len(payload["name"]) > 230:
        return "name longer than 230 characters"
    if len(payload["shortName"]) > 50:
        return "short name longer than 50 characters"
    if len(payload.get("code", "")) > 50:
        return "code longer than 50 characters"
    return None


def load_rows(csv_path: Path) -> tuple[list[DataElementRow], list[dict[str, Any]]]:
    """Read the CSV and return (rows to post, rows rejected locally)."""
    with csv_path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        missing = REQUIRED_COLUMNS - set(reader.fieldnames or [])
        if missing:
            raise SystemExit(f"CSV is missing column(s): {', '.join(sorted(missing))}")
        records = list(reader)

    to_post: list[DataElementRow] = []
    rejected: list[dict[str, Any]] = []
    # DHIS2 requires name, shortName and code to be unique, so only the first
    # row for each value can be created; later rows are reported as duplicates.
    seen: dict[str, dict[str, int]] = {"name": {}, "shortName": {}, "code": {}}

    for line_no, record in enumerate(records, start=2):
        payload = build_payload(record)
        reason = validate_payload(payload)
        if reason is None:
            for key, first_seen in seen.items():
                val = payload.get(key)
                if val and val.lower() in first_seen:
                    reason = f"duplicate {key} in CSV (first seen on row {first_seen[val.lower()]})"
                    break
        if reason:
            rejected.append(result(line_no, payload, "skipped", reason=reason))
            continue
        for key, first_seen in seen.items():
            if payload.get(key):
                first_seen[payload[key].lower()] = line_no
        to_post.append(DataElementRow(line_no, payload))

    return to_post, rejected


def result(row: int, payload: dict[str, Any], status: str, *, uid: str = "",
           http_status: int | str = "", reason: str = "") -> dict[str, Any]:
    return {
        "row": row,
        "name": payload.get("name", ""),
        "short_name": payload.get("shortName", ""),
        "code": payload.get("code", ""),
        "status": status,
        "uid": uid,
        "http_status": http_status,
        "reason": reason,
    }


# ---------------------------------------------------------------------------
# DHIS2 API
# ---------------------------------------------------------------------------
_thread_local = threading.local()


def get_session(auth: tuple[str, str]) -> requests.Session:
    """One requests.Session per worker thread (Session is not thread-safe)."""
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        session.auth = auth
        session.headers.update({"Accept": "application/json", "Content-Type": "application/json"})
        retry = Retry(
            total=3,
            backoff_factor=1,
            status_forcelist=(502, 503, 504),
            allowed_methods=frozenset({"GET", "POST"}),
            raise_on_status=False,
        )
        session.mount("https://", HTTPAdapter(max_retries=retry, pool_maxsize=MAX_WORKERS))
        session.mount("http://", HTTPAdapter(max_retries=retry, pool_maxsize=MAX_WORKERS))
        _thread_local.session = session
    return session


def check_connection(base_url: str, auth: tuple[str, str]) -> None:
    response = get_session(auth).get(f"{base_url}/api/me", params={"fields": "username"}, timeout=REQUEST_TIMEOUT)
    if response.status_code == 401:
        raise SystemExit("Authentication failed: check DHIS2_USERNAME / DHIS2_PASSWORD")
    response.raise_for_status()
    log.info("Connected to %s as %s", base_url, response.json().get("username"))


def fetch_existing(base_url: str, auth: tuple[str, str]) -> dict[str, dict[str, str]]:
    """Map lower-cased name / shortName / code -> UID for existing data elements."""
    response = get_session(auth).get(
        f"{base_url}/api/dataElements",
        params={"fields": "id,name,shortName,code", "paging": "false"},
        timeout=REQUEST_TIMEOUT * 5,
    )
    response.raise_for_status()
    existing: dict[str, dict[str, str]] = {"name": {}, "shortName": {}, "code": {}}
    for element in response.json().get("dataElements", []):
        for key, lookup in existing.items():
            if element.get(key):
                lookup[element[key].lower()] = element["id"]
    log.info("Found %d existing data elements on the server", len(existing["name"]))
    return existing


def fetch_category_combos(base_url: str, auth: tuple[str, str]) -> set[str]:
    response = get_session(auth).get(
        f"{base_url}/api/categoryCombos",
        params={"fields": "id", "paging": "false"},
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    return {combo["id"] for combo in response.json().get("categoryCombos", [])}


def extract_error(response: requests.Response) -> str:
    """Pull human-readable error messages out of a DHIS2 import response."""
    try:
        body = response.json()
    except ValueError:
        return (response.text or response.reason or "no response body").strip()[:500]

    messages: list[str] = []

    def collect(node: Any) -> None:
        if isinstance(node, dict):
            for report in node.get("errorReports") or []:
                msg = report.get("message")
                if msg:
                    prop = report.get("errorProperty")
                    messages.append(f"{msg} [{prop}]" if prop else msg)
            for value in node.values():
                if isinstance(value, (dict, list)):
                    collect(value)
        elif isinstance(node, list):
            for item in node:
                collect(item)

    collect(body)
    if messages:
        return "; ".join(dict.fromkeys(messages))  # dedupe, keep order
    return str(body.get("message") or body.get("status") or body)[:500]


def extract_uid(response: requests.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return ""
    return (body.get("response") or {}).get("uid") or body.get("uid") or ""


def create_data_element(base_url: str, auth: tuple[str, str], item: DataElementRow) -> dict[str, Any]:
    try:
        response = get_session(auth).post(
            f"{base_url}/api/dataElements",
            data=json.dumps(item.payload),
            timeout=REQUEST_TIMEOUT,
        )
    except requests.RequestException as exc:
        return result(item.row, item.payload, "failed", reason=f"request error: {exc}")

    if response.status_code in (200, 201):
        try:
            body_status = response.json().get("status", "OK")
        except ValueError:
            body_status = "OK"
        if body_status in ("OK", "SUCCESS"):
            return result(item.row, item.payload, "created", uid=extract_uid(response),
                          http_status=response.status_code)

    return result(item.row, item.payload, "failed", http_status=response.status_code,
                  reason=extract_error(response))


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def write_results(path: Path, results: list[dict[str, Any]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=RESULT_FIELDS)
        writer.writeheader()
        writer.writerows(sorted(results, key=lambda r: r["row"]))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--csv", type=Path, default=DEFAULT_CSV, help="path to the data element CSV")
    parser.add_argument("--workers", type=int, default=MAX_WORKERS, help="concurrent requests")
    parser.add_argument("--dry-run", action="store_true", help="validate and preview without posting")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    LOG_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    setup_logging(LOG_DIR / f"import_{stamp}.log")
    results_path = LOG_DIR / f"results_{stamp}.csv"

    to_post, results = load_rows(args.csv)
    log.info("Read %s: %d data elements to create, %d rows skipped locally",
             args.csv.name, len(to_post), len(results))
    for skipped in results:
        log.warning("SKIPPED row %s '%s': %s", skipped["row"], skipped["name"], skipped["reason"])

    if args.dry_run:
        for item in to_post[:3]:
            log.info("Sample payload (row %d): %s", item.row, json.dumps(item.payload))
        results += [result(item.row, item.payload, "dry-run") for item in to_post]
        write_results(results_path, results)
        log.info("Dry run complete. Results written to %s", results_path)
        return 0

    if not (DHIS2_URL and DHIS2_USERNAME and DHIS2_PASSWORD):
        raise SystemExit("Set DHIS2_URL, DHIS2_USERNAME and DHIS2_PASSWORD at the top of main.py or as env vars")
    base_url = DHIS2_URL.rstrip("/")
    auth = (DHIS2_USERNAME, DHIS2_PASSWORD)

    check_connection(base_url, auth)
    existing = fetch_existing(base_url, auth)
    valid_combos = fetch_category_combos(base_url, auth)

    pending: list[DataElementRow] = []
    for item in to_post:
        match = next(
            ((key, existing[key][item.payload[key].lower()]) for key in ("name", "shortName", "code")
             if item.payload.get(key) and item.payload[key].lower() in existing[key]),
            None,
        )
        combo = item.payload["categoryCombo"]["id"]
        if match:
            reason = f"already exists on server (matching {match[0]})"
            results.append(result(item.row, item.payload, "skipped", uid=match[1], reason=reason))
            log.info("SKIPPED row %d '%s': %s", item.row, item.name, reason)
        elif combo not in valid_combos:
            reason = f"category combination {combo} does not exist on server"
            results.append(result(item.row, item.payload, "failed", reason=reason))
            log.error("FAILED  row %d '%s': %s", item.row, item.name, reason)
        else:
            pending.append(item)

    log.info("Posting %d data elements with %d workers", len(pending), args.workers)
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(create_data_element, base_url, auth, item) for item in pending]
        for done, future in enumerate(as_completed(futures), start=1):
            outcome = future.result()
            results.append(outcome)
            if outcome["status"] == "created":
                log.info("CREATED row %s '%s' uid=%s (%d/%d)",
                         outcome["row"], outcome["name"], outcome["uid"], done, len(pending))
            else:
                log.error("FAILED  row %s '%s' HTTP %s: %s (%d/%d)", outcome["row"], outcome["name"],
                          outcome["http_status"], outcome["reason"], done, len(pending))

    write_results(results_path, results)
    counts: dict[str, int] = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    log.info("Done. %s", ", ".join(f"{k}: {v}" for k, v in sorted(counts.items())))
    log.info("Results written to %s", results_path)
    return 1 if counts.get("failed") else 0


if __name__ == "__main__":
    sys.exit(main())
