#!/usr/bin/env python3
"""
AtlSuspendActiveUsers

Suspend all ACTIVE managed Atlassian Cloud accounts whose "Last active date"
is before a specified cutoff date.

Authentication:
    Use -t / --token or ATLASSIAN_TOKEN for Organization API calls.
    Use -s / --site or ATLASSIAN_SITE for the Atlassian site URL.
    Site API calls require --jira-email and --jira-pat, or JIRA_EMAIL and JIRA_PAT.
    CLI values take precedence over their corresponding environment variables.
    Use --org / -o or ATLASSIAN_ORG for the organization ID.

Usage examples:
  # suspend all active accounts last active before 01.01.2023
    python AtlSuspendActiveUsers.py -d 01.01.2023

  # dry-run to preview what would be suspended
    python AtlSuspendActiveUsers.py -d 01.01.2023 --dry-run

  # specify org and output file
    python AtlSuspendActiveUsers.py --org YOUR_ORG_ID -d 01.06.2024 --out suspended.csv

    # provide authentication and site configuration on the command line
    python AtlSuspendActiveUsers.py -t TOKEN -s example.atlassian.net --jira-email admin@example.com --jira-pat PAT -d 01.01.2023

  # exclude specific domains from suspension
    python AtlSuspendActiveUsers.py -d 01.01.2023 --exclude-domain example.com --exclude-domain corp.example.com

Options: -t/--token, -s/--site, --jira-email, --jira-pat, --org/-o,
    -d/--before-date, -f/--file, --exclude-domain, --include-never-active,
    --include-invited, --out, and --dry-run. Use --help for details.
"""
import argparse
import base64
import calendar
import csv
import os
import re
import sys
from datetime import datetime, timedelta, timezone

import requests
from requests.adapters import HTTPAdapter
from requests.exceptions import RequestException
from urllib3.util.retry import Retry

DEFAULT_SITE = "https://api.atlassian.com"
ADMIN_API_BASE_URL = f"{DEFAULT_SITE}/admin/v1"
USER_MGMT_API_BASE_URL = f"{DEFAULT_SITE}/users"
SITE_PRODUCT_GROUPS = (
    "jira-software-users",
    "confluence-users",
    "jira-servicemanagement-users",
    "jira-core-users",
    "site-admins",
)


def get_config_value(cli_value, env_name: str) -> str:
    """Resolve a CLI setting before its environment-variable fallback."""
    return (cli_value or os.getenv(env_name) or "").strip()


def get_site_base_url(site=None) -> str:
    """Return the Atlassian base URL from ATLASSIAN_SITE."""
    raw_site = get_config_value(site, "ATLASSIAN_SITE")
    if not raw_site:
        raise ValueError("Atlassian site is required. Provide --site or set ATLASSIAN_SITE.")
    if raw_site.startswith("http://") or raw_site.startswith("https://"):
        return raw_site.rstrip("/")
    return f"https://{raw_site.rstrip('/')}"

YELLOW = '\033[33m'
GREEN = '\033[32m'
RED = '\033[31m'
RESET = '\033[0m'


def warn(msg: str):
    print(f"{YELLOW}Warning: {msg}{RESET}", file=sys.stderr)


def success(msg: str):
    print(f"{GREEN}{msg}{RESET}")


def error(msg: str):
    print(f"{RED}{msg}{RESET}", file=sys.stderr)


def create_request_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=3,
        read=3,
        connect=3,
        backoff_factor=0.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["GET", "POST", "PUT", "DELETE", "HEAD", "OPTIONS"]),
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def get_org_auth_header(token=None) -> dict:
    """Auth for api.atlassian.com (org admin API) — always Bearer token."""
    token = get_config_value(token, "ATLASSIAN_TOKEN")
    if not token:
        print("Error: Organization API token is required. Provide -t/--token or set ATLASSIAN_TOKEN.", file=sys.stderr)
        sys.exit(2)
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def get_site_auth_header(jira_email=None, jira_pat=None) -> dict:
    """Auth for site-level APIs using Jira email and API token credentials."""
    jira_email = get_config_value(jira_email, "JIRA_EMAIL")
    jira_pat = get_config_value(jira_pat, "JIRA_PAT")
    if not jira_email or not jira_pat:
        print("Error: Jira site API credentials are required. Provide --jira-email and --jira-pat, or set JIRA_EMAIL and JIRA_PAT.", file=sys.stderr)
        sys.exit(2)
    credentials = f"{jira_email}:{jira_pat}".encode("utf-8")
    encoded = base64.b64encode(credentials).decode("ascii")
    return {"Authorization": f"Basic {encoded}", "Content-Type": "application/json"}


def request_with_retries(session, method, url, headers=None, params=None, json=None, timeout=20):
    """Perform an HTTP request using a session configured with retries."""
    if session is None:
        session = create_request_session()
    request_kwargs = {
        "headers": headers,
        "params": params,
        "timeout": timeout,
    }
    if json is not None:
        request_kwargs["json"] = json
    response = session.request(method, url, **request_kwargs)
    if url.startswith(f"{ADMIN_API_BASE_URL}/") and response.status_code in (401, 403):
        error(
            f"Organization API authorization failed (HTTP {response.status_code}). "
            "The token may be invalid or may lack access to the specified organization ID. "
            "An Atlassian Organization API key is required; create one in "
            "admin.atlassian.com > Settings > API keys."
        )
        sys.exit(2)
    return response


def is_service_account_job_title(job_title: str) -> bool:
    if not job_title:
        return False
    return "service account" in (job_title or "").lower()


def get_user_profile(account_id, headers, session=None):
    """Retrieve a user's profile to inspect the job title before suspension."""
    if not account_id:
        return None
    url = f"{USER_MGMT_API_BASE_URL}/{account_id}/manage/profile"
    try:
        resp = request_with_retries(session, "GET", url, headers=headers, timeout=30)
        if resp.status_code == 403:
            return ""
        resp.raise_for_status()
        data = resp.json()
    except (RequestException, ValueError) as exc:
        warn(f"Could not read profile for {account_id}: {exc}")
        return None

    account = data.get("account", data) if isinstance(data, dict) else data
    extended_profile = account.get("extended_profile") if isinstance(account, dict) else {}
    jt = (
        account.get("job_title")
        if isinstance(account, dict) else None
    ) or (
        account.get("jobTitle")
        if isinstance(account, dict) else None
    ) or (
        extended_profile.get("job_title")
        if isinstance(extended_profile, dict) else None
    ) or (
        extended_profile.get("jobTitle")
        if isinstance(extended_profile, dict) else None
    )
    return jt if jt is not None else ""


def search_site_user(email, headers, session=None, site=None):
    """Find a site user by exact, case-insensitive email address."""
    email = email.strip()
    url = f"{get_site_base_url(site)}/rest/api/3/user/search"
    try:
        resp = request_with_retries(
            session,
            "GET",
            url,
            headers=headers,
            params={"query": email, "maxResults": 50},
            timeout=30,
        )
        resp.raise_for_status()
        users = resp.json()
    except (RequestException, ValueError) as exc:
        warn(f"Could not search Jira site users for {email}: {exc}")
        return None

    if not isinstance(users, list):
        return None
    for user in users:
        email_address = (user.get("emailAddress") or "").strip()
        if email_address and email_address.lower() != email.lower():
            continue
        return {
            "email": email_address or email,
            "account_id": user.get("accountId"),
            "name": user.get("displayName", ""),
            "account_status": "active" if user.get("active") else "inactive",
            "account_type": user.get("accountType", ""),
            "last_active": None,
            "product_access": [],
        }
    return None


def is_non_manageable_site_principal(account_id, account_type):
    normalized_type = (account_type or "").strip().lower()
    normalized_id = (account_id or "").strip().lower()
    return normalized_type in {"app", "customer"} or normalized_id.startswith("qm:")


def parse_last_active(last_active_str):
    """Parse the last_active ISO timestamp into a datetime object (UTC).

    Returns None if parsing fails or value is empty.
    """
    if not last_active_str:
        return None
    try:
        # handle various ISO formats from the API
        clean = last_active_str.replace('Z', '+00:00')
        parsed = datetime.fromisoformat(clean)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


def subtract_calendar_months(value, months):
    """Subtract whole calendar months while clamping to the final valid day."""
    month_index = value.year * 12 + value.month - 1 - months
    year, month_zero_based = divmod(month_index, 12)
    month = month_zero_based + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def resolve_cutoff_date(value, now=None):
    """Resolve an explicit DD.MM.YYYY date or a relative UTC offset."""
    raw_value = (value or "").strip()
    if not raw_value:
        raise ValueError("Cutoff date is required.")

    try:
        return datetime.strptime(raw_value, "%d.%m.%Y").replace(tzinfo=timezone.utc)
    except ValueError:
        pass

    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)

    natural_match = re.fullmatch(
        r"(?P<amount>\d+)\s*(?P<unit>days?|d|weeks?|w|months?|m|years?|y)(?:\s+ago)?",
        raw_value,
        re.IGNORECASE,
    )
    compact_match = re.fullmatch(
        r"(?P<amount>\d+)(?P<unit>d|w|m|y)",
        raw_value,
        re.IGNORECASE,
    )
    match = natural_match or compact_match
    if not match:
        raise ValueError(
            f"Invalid date '{raw_value}'. Use DD.MM.YYYY (for example 01.09.2026), "
            "a natural relative phrase (for example '3 months ago' or '90 days'), "
            "or compact notation (for example 3m or 90d)."
        )

    amount = int(match.group("amount"))
    if amount < 1:
        raise ValueError(
            f"Invalid relative date '{raw_value}'. The offset amount must be greater than zero."
        )
    unit = match.group("unit").lower()
    if unit.startswith("d"):
        return now - timedelta(days=amount)
    if unit.startswith("w"):
        return now - timedelta(weeks=amount)
    if unit.startswith("m"):
        return subtract_calendar_months(now, amount)
    if unit.startswith("y"):
        return subtract_calendar_months(now, amount * 12)
    raise ValueError(f"Invalid relative date '{raw_value}'.")


def extract_last_active(record):
    """Extract the most recent activity timestamp from an Admin or directory user record."""
    candidates = [
        record.get("last_active"),
        record.get("lastActive"),
        record.get("last_active_date"),
        record.get("lastActiveDate"),
        record.get("lastActiveTime"),
        record.get("activity", {}).get("lastActive") if isinstance(record.get("activity"), dict) else None,
    ]
    product_access = (
        record.get("product_access")
        or record.get("productAccess")
        or record.get("access")
        or []
    )
    if isinstance(product_access, list):
        for product in product_access:
            if isinstance(product, dict):
                candidates.extend([
                    product.get("last_active"),
                    product.get("lastActive"),
                    product.get("last_active_date"),
                    product.get("lastActiveDate"),
                    product.get("lastActiveTime"),
                ])
    valid = [
        value for value in candidates
        if value and parse_last_active(value) is not None
    ]
    if not valid:
        return None
    return max(
        valid,
        key=lambda value: parse_last_active(value),
    )


def normalize_admin_user(record, default_account_type="managed"):
    """Normalize an organization or directory user record."""
    account = record.get("account") if isinstance(record.get("account"), dict) else {}
    email = record.get("email") or record.get("emailAddress") or account.get("email") or account.get("emailAddress")
    account_id = (
        record.get("account_id")
        or record.get("accountId")
        or account.get("accountId")
        or account.get("account_id")
    )
    if not email and not account_id:
        return None
    account_status = (
        record.get("account_status")
        or record.get("accountStatus")
        or record.get("status")
        or account.get("accountStatus")
        or account.get("status")
        or ""
    )
    if "is_managed" in record:
        account_type = "managed" if record["is_managed"] else "external"
    elif "managed" in record:
        account_type = "managed" if record["managed"] else "external"
    else:
        account_type = (
            record.get("account_type")
            or record.get("accountType")
            or account.get("accountType")
            or default_account_type
        )
        if normalize_account_type(account_type) == "managed":
            account_type = "managed"
        elif normalize_account_type(account_type) == "external":
            account_type = "external"
    product_access = (
        record.get("product_access")
        or record.get("productAccess")
        or record.get("access")
        or []
    )
    return {
        "email": email or (f"{account_id}@external.atlassian" if account_id else ""),
        "account_id": account_id,
        "name": record.get("name") or record.get("displayName") or account.get("name") or account.get("displayName") or "",
        "account_status": account_status,
        "account_type": account_type,
        "last_active": extract_last_active(record),
        "product_access": product_access,
    }


def load_all_org_users(org_id, headers, session=None):
    """Paginate all organization users via the Admin v1 users endpoint.

    Returns list of dicts with email, account_id, name, account_status, last_active, product_access.
    """
    url = f"{ADMIN_API_BASE_URL}/orgs/{org_id}/users"
    all_users = []
    page = 0

    while url:
        page += 1
        print(f"  Loading organization users page {page}...", end="\r")
        resp = request_with_retries(
            session,
            "GET",
            url,
            headers=headers,
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()

        for u in data.get("data", []):
            email = u.get("email") or u.get("emailAddress")
            if not email:
                continue
            product_access = u.get("product_access") or u.get("productAccess") or []
            last_active_str = u.get("last_active") or u.get("lastActive")
            if not last_active_str and product_access:
                product_dates = [
                    p.get("last_active") or p.get("lastActive")
                    for p in product_access
                    if p.get("last_active") or p.get("lastActive")
                ]
                if product_dates:
                    last_active_str = max(
                        product_dates,
                        key=lambda value: parse_last_active(value) or datetime.min.replace(tzinfo=timezone.utc),
                    )

            if "is_managed" in u:
                account_type = "managed" if u["is_managed"] else "external"
            elif "managed" in u:
                account_type = "managed" if u["managed"] else "external"
            else:
                account_type = u.get("account_type") or u.get("accountType") or "managed"

            all_users.append({
                "email": email,
                "account_id": u.get("account_id") or u.get("accountId"),
                "name": u.get("name") or u.get("displayName", ""),
                "account_status": u.get("account_status") or u.get("accountStatus") or u.get("status", ""),
                "account_type": account_type,
                "last_active": last_active_str,
                "product_access": product_access,
            })

        next_link = data.get("links", {}).get("next")
        url = next_link if next_link else None

    print(f"  Loaded {len(all_users)} users across {page} pages.")
    return all_users


def load_all_directory_users(org_id, headers, session=None):
    """Load external/directory users and activity metadata through organization directory endpoints."""
    all_users = []
    url = f"{ADMIN_API_BASE_URL}/orgs/{org_id}/directory/users"
    page = 0
    while url:
        page += 1
        try:
            resp = request_with_retries(session, "GET", url, headers=headers, timeout=30)
            if resp.status_code in (404, 405):
                break
            resp.raise_for_status()
            data = resp.json()
        except (RequestException, ValueError) as exc:
            warn(f"Could not load organization directory users: {exc}")
            break
        records = data.get("data") if isinstance(data, dict) else data
        if not isinstance(records, list):
            records = []
        for record in records:
            if not isinstance(record, dict):
                continue
            normalized = normalize_admin_user(record, default_account_type="external")
            if normalized:
                all_users.append(normalized)
        next_link = data.get("links", {}).get("next") if isinstance(data, dict) else None
        url = next_link if next_link else None

    if not all_users:
        search_url = f"{ADMIN_API_BASE_URL}/orgs/{org_id}/directory/users/search"
        try:
            resp = request_with_retries(
                session,
                "POST",
                search_url,
                headers=headers,
                json={"query": "", "limit": 1000},
                timeout=30,
            )
            if resp.status_code not in (404, 405):
                resp.raise_for_status()
                data = resp.json()
                records = data.get("data") if isinstance(data, dict) else data
                if not isinstance(records, list):
                    records = []
                for record in records:
                    if isinstance(record, dict):
                        normalized = normalize_admin_user(record, default_account_type="external")
                        if normalized:
                            all_users.append(normalized)
        except (RequestException, ValueError) as exc:
            warn(f"Could not search organization directory users: {exc}")

    unique = {}
    for user in all_users:
        key = user.get("account_id") or user.get("email", "").lower()
        if key:
            unique[key] = user
    all_users = list(unique.values())
    if all_users:
        print(f"  Loaded {len(all_users)} organization directory users.")
    return all_users


def get_admin_user_activity(org_id, account_id, headers, session=None):
    """Fetch product activity dates for one account from the organization directory."""
    if not account_id:
        return None
    url = f"{ADMIN_API_BASE_URL}/orgs/{org_id}/directory/users/{account_id}/last-active-dates"
    try:
        resp = request_with_retries(session, "GET", url, headers=headers, timeout=30)
        if resp.status_code in (404, 405):
            return None
        resp.raise_for_status()
        data = resp.json()
    except (RequestException, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    record = data.get("data") if isinstance(data.get("data"), dict) else data
    if not isinstance(record, dict):
        return None
    last_active = extract_last_active(record)
    if not last_active:
        return None
    return {
        "last_active": last_active,
        "product_access": record.get("product_access") or record.get("productAccess") or [],
    }


def load_all_site_users(headers, session=None, site=None):
    """Paginate Jira site users to discover accounts absent from the org list."""
    url = f"{get_site_base_url(site)}/rest/api/3/users/search"
    all_users = []
    start_at = 0
    max_results = 1000

    while True:
        try:
            resp = request_with_retries(
                session,
                "GET",
                url,
                headers=headers,
                params={"startAt": start_at, "maxResults": max_results},
                timeout=30,
            )
            resp.raise_for_status()
            users = resp.json()
        except (RequestException, ValueError) as exc:
            warn(f"Could not load Jira site users: {exc}")
            break

        if not isinstance(users, list):
            break

        for user in users:
            email = user.get("emailAddress") or user.get("email")
            account_id = user.get("accountId") or user.get("account_id")
            if not account_id:
                continue
            account_type = user.get("accountType") or user.get("account_type")
            if is_non_manageable_site_principal(account_id, account_type):
                continue
            email = email or f"{account_id}@external.atlassian"
            account_status = (
                user.get("accountStatus")
                or user.get("status")
                or ("active" if user.get("active") else "inactive")
            )
            all_users.append({
                "email": email,
                "account_id": account_id,
                "name": user.get("displayName") or user.get("name", ""),
                "account_status": account_status,
                "account_type": "managed" if account_type == "atlassian" else "external",
                "last_active": None,
                "product_access": [],
            })

        if len(users) < max_results:
            break
        start_at += len(users)

    return all_users


def load_all_product_group_users(headers, session=None, site=None):
    """Paginate product access groups to discover external site accounts."""
    url = f"{get_site_base_url(site)}/rest/api/3/group/member"
    all_users = []
    max_results = 50

    for group_name in SITE_PRODUCT_GROUPS:
        start_at = 0
        while True:
            try:
                resp = request_with_retries(
                    session,
                    "GET",
                    url,
                    headers=headers,
                    params={
                        "groupname": group_name,
                        "startAt": start_at,
                        "maxResults": max_results,
                    },
                    timeout=30,
                )
                resp.raise_for_status()
                data = resp.json()
            except (RequestException, ValueError) as exc:
                warn(f"Could not load members of product group {group_name}: {exc}")
                break

            members = data.get("values", []) if isinstance(data, dict) else []
            for user in members:
                account_id = user.get("accountId") or user.get("account_id")
                if not account_id:
                    continue
                account_type = user.get("accountType") or user.get("account_type")
                if is_non_manageable_site_principal(account_id, account_type):
                    continue
                email = user.get("emailAddress") or user.get("email")
                account_status = (
                    user.get("accountStatus")
                    or user.get("status")
                    or ("active" if user.get("active") else "inactive")
                )
                all_users.append({
                    "email": email or f"{account_id}@external.atlassian",
                    "account_id": account_id,
                    "name": user.get("displayName") or user.get("name", ""),
                    "account_status": account_status,
                    "account_type": "managed" if account_type == "atlassian" else "external",
                    "last_active": None,
                    "product_access": [],
                })

            if len(members) < max_results:
                break
            start_at += len(members)

    return all_users


def merge_org_users(*user_lists):
    """Merge discovery results while retaining one record per organization user."""
    merged = {}
    for users in user_lists:
        for user in users:
            key = user.get("account_id") or user.get("email", "").lower()
            if not key:
                continue
            existing = merged.get(key, {})
            existing_activity = parse_last_active(existing.get("last_active"))
            incoming_activity = parse_last_active(user.get("last_active"))
            best_activity = existing.get("last_active")
            if incoming_activity is not None and (
                existing_activity is None or incoming_activity > existing_activity
            ):
                best_activity = user["last_active"]
            merged[key] = {
                **existing,
                **{field: value for field, value in user.items() if value not in (None, "", [])},
                "last_active": best_activity,
            }
    return list(merged.values())

def normalize_account_type(account_type):
    normalized = (account_type or "").strip().lower().replace("_", "-")
    if normalized in {"external", "unmanaged", "unmanaged-account", "external-account"}:
        return "external"
    if normalized in {"managed", "managed-account"}:
        return "managed"
    if normalized == "atlassian":
        return "managed"
    return "unknown"


def suspend_user(org_id, user, headers, dry_run=False, session=None):
    """Suspend a managed account or suspend external organization access."""
    account_id = user.get("account_id")
    if not account_id:
        warn("Cannot suspend user without account_id")
        return False, "Missing account_id"

    is_external = (
        normalize_account_type(user.get("account_type")) == "external"
        or (user.get("account_status") or "").lower() == "invited"
    )
    lifecycle_url = f"{USER_MGMT_API_BASE_URL}/{account_id}/manage/lifecycle/disable"
    directory_url = f"{ADMIN_API_BASE_URL}/orgs/{org_id}/directory/users/{account_id}/suspend-access"
    url = directory_url if is_external else lifecycle_url
    if dry_run:
        print(f"  DRY RUN: POST {url}")
        return True, ""

    try:
        resp = request_with_retries(session, 'POST', url, headers=headers, timeout=20)
    except RequestException as e:
        error(f"  Suspend request failed for {account_id}: {e}")
        return False, "Suspension request failed"

    if resp.status_code in (200, 204):
        return True, ""

    if resp.status_code == 403 and url == lifecycle_url:
        response_text = resp.text.lower()
        if "scim" in response_text or "externaldirectory" in response_text:
            reason = "SCIM-managed or external-directory account"
        elif "verified org admin" in response_text:
            reason = "verified organization administrator"
        else:
            reason = "HTTP 403"
        warn(f"  Lifecycle suspension denied for {account_id} ({reason}); trying directory suspension.")
        try:
            resp = request_with_retries(
                session, "POST", directory_url, headers=headers, timeout=20
            )
        except RequestException as e:
            error(f"  Directory suspend request failed for {account_id}: {e}")
            return False, "Suspension request failed"
        if resp.status_code in (200, 204):
            return True, ""

    if resp.status_code == 409:
        reason = "Billing administrator conflict"
        error(f"  Suspend blocked for {account_id}: {reason} ({resp.text})")
        return False, reason

    error(f"  Suspend failed for {account_id}: {resp.status_code} {resp.text}")
    return False, "Suspension failed"


def domain_of(email: str):
    return email.split('@', 1)[1].lower() if email and '@' in email else None


def write_results_csv(path, results):
    """Write suspension outcomes to CSV, including skipped users."""
    with open(path, 'w', newline='', encoding='utf-8') as f:
        w = csv.writer(f)
        w.writerow(["email", "name", "account_id", "account_type", "last_active", "action", "reason"])
        for u in results:
            w.writerow([
                u["email"],
                u["name"],
                u["account_id"],
                u["account_type"],
                u["last_active"] or "never",
                u["action"],
                u["reason"],
            ])


def get_available_filename(path):
    if not os.path.exists(path):
        return path
    base, ext = os.path.splitext(path)
    i = 1
    while True:
        candidate = f"{base}-{i}{ext}"
        if not os.path.exists(candidate):
            return candidate
        i += 1


def load_email_file(path):
    """Load non-empty email values from a UTF-8 or UTF-8-BOM CSV file."""
    with open(path, "r", encoding="utf-8-sig", newline="") as source:
        return [row[0].strip() for row in csv.reader(source) if row and row[0].strip()]


def result_for(user, action, reason=""):
    return {
        "email": user.get("email", ""),
        "name": user.get("name", ""),
        "account_id": user.get("account_id", ""),
        "account_type": normalize_account_type(user.get("account_type")),
        "last_active": user.get("last_active"),
        "action": action,
        "reason": reason,
    }


def main():
    p = argparse.ArgumentParser(
        description="AtlSuspendActiveUsers: suspend active Atlassian accounts by date or CSV input",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python AtlSuspendActiveUsers.py -d 01.01.2023\n"
            "  python AtlSuspendActiveUsers.py -d 01.01.2023 --dry-run\n"
            "  python AtlSuspendActiveUsers.py --file users.csv --dry-run\n"
            "  python AtlSuspendActiveUsers.py -t TOKEN -s example.atlassian.net --jira-email admin@example.com --jira-pat PAT -d 01.01.2023\n"
            "CLI authentication and site options override their matching environment variables.\n"
            "Environment fallbacks: ATLASSIAN_TOKEN, ATLASSIAN_SITE, JIRA_EMAIL, JIRA_PAT, ATLASSIAN_ORG.\n"
        )
    )
    p.add_argument('-t', '--token', dest='token',
                   help='Organization API bearer token (or set ATLASSIAN_TOKEN)')
    p.add_argument('-s', '--site',
                   help='Atlassian site hostname or URL (or set ATLASSIAN_SITE)')
    p.add_argument('--jira-email',
                   help='Jira account email for site API calls (or set JIRA_EMAIL)')
    p.add_argument('--jira-pat',
                   help='Jira API token for site API calls (or set JIRA_PAT)')
    p.add_argument('-o', '--org', required=False,
                   help='Organization ID (or set ATLASSIAN_ORG env var)')
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument('-d', '--before-date',
                   help='Cutoff as DD.MM.YYYY or relative offset (3 months ago, 90 days, 2w, 1y). Accounts last active BEFORE this date will be suspended.')
    mode.add_argument('-f', '--file',
                   help='CSV file containing one email address per row, without a header')
    p.add_argument('--exclude-domain', action='append', default=[],
                   help='Domain(s) to exclude from suspension (can be specified multiple times)')
    p.add_argument('--include-never-active', action='store_true',
                   help='Also suspend accounts that have never been active (no last_active date)')
    p.add_argument('--include-invited', action='store_true',
                   help='Also suspend invited accounts, including those never active or older than the cutoff')
    p.add_argument('--out', required=False, default='atl_suspended_users.csv',
                   help='Output CSV file path (default: atl_suspended_users.csv)')
    p.add_argument('--dry-run', action='store_true',
                   help='Preview suspensions without performing them')
    args = p.parse_args()

    cutoff_date = None
    resolved_cutoff_description = None
    if args.before_date:
        try:
            cutoff_date = resolve_cutoff_date(args.before_date)
            resolved_cutoff_description = cutoff_date.strftime("%d.%m.%Y")
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(2)

    requested_emails = []
    if args.file:
        try:
            requested_emails = load_email_file(args.file)
        except (OSError, csv.Error) as exc:
            print(f"Error: Could not read CSV file '{args.file}': {exc}", file=sys.stderr)
            sys.exit(2)

    # Org ID
    org_id = (args.org or os.getenv("ATLASSIAN_ORG") or "").strip()
    if not org_id:
        print("Error: Org ID required. Provide --org or set ATLASSIAN_ORG env var.", file=sys.stderr)
        sys.exit(2)
    if not args.org and os.getenv("ATLASSIAN_ORG"):
        warn("--org not provided, using ATLASSIAN_ORG from environment")

    try:
        site = get_site_base_url(args.site)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(2)

    org_headers = get_org_auth_header(args.token)
    site_headers = get_site_auth_header(args.jira_email, args.jira_pat)
    session = create_request_session()

    # File mode searches the Jira site directly; date mode combines org and site discovery.
    if args.file:
        all_users = []
    else:
        print(f"Loading all organization users from org {org_id}...")
        org_users = load_all_org_users(org_id, org_headers, session=session)
        directory_users = load_all_directory_users(org_id, org_headers, session=session)
        site_users = load_all_site_users(site_headers, session=session, site=site)
        group_users = load_all_product_group_users(site_headers, session=session, site=site)
        all_users = merge_org_users(org_users, directory_users, site_users, group_users)
        for u in all_users:
            account_status = (u.get("account_status") or "").lower()
            if u.get("last_active") or account_status != "active":
                continue
            activity = get_admin_user_activity(org_id, u.get("account_id"), org_headers, session=session)
            if activity and activity.get("last_active"):
                u["last_active"] = activity["last_active"]
                if not u.get("product_access") and activity.get("product_access"):
                    u["product_access"] = activity["product_access"]
        if not all_users:
            print("No users found in org.")
            return

    # Filter: active accounts selected by date or by email.
    exclude_domains = set(d.lower().strip() for d in args.exclude_domain)
    candidates = []
    skipped_inactive = 0
    skipped_domain = 0
    skipped_recent = 0
    skipped_never_active = 0
    skipped_not_found = 0
    skipped_service_account = 0
    results = []

    if args.file:
        for email in requested_emails:
            user = search_site_user(email, site_headers, session=session, site=site)
            if not user:
                skipped_not_found += 1
                results.append(result_for({"email": email}, "skipped", "User not found"))
                continue
            if (user.get("account_status") or "").lower() != "active":
                skipped_inactive += 1
                results.append(result_for(user, "skipped", "Already inactive"))
                continue
            if exclude_domains and domain_of(user["email"]) in exclude_domains:
                skipped_domain += 1
                results.append(result_for(user, "skipped", "Excluded domain"))
                continue
            candidates.append(user)

    for u in all_users if args.before_date else []:
        account_status = (u.get("account_status") or "").lower()
        is_invited = account_status == "invited"
        if account_status != "active" and not (is_invited and args.include_invited):
            skipped_inactive += 1
            continue

        # exclude specific domains
        if exclude_domains and domain_of(u["email"]) in exclude_domains:
            skipped_domain += 1
            continue

        last_active_dt = parse_last_active(u.get("last_active"))

        if last_active_dt is None:
            # never active
            if args.include_never_active or (is_invited and args.include_invited):
                candidates.append(u)
            else:
                skipped_never_active += 1
            continue

        if last_active_dt < cutoff_date:
            candidates.append(u)
        else:
            skipped_recent += 1

    # Report
    action = "DRY RUN" if args.dry_run else "LIVE"
    if args.file:
        mode_description = f"emails from {args.file}"
    elif resolved_cutoff_description:
        mode_description = (
            f"last active before {resolved_cutoff_description} "
            f"(resolved from '{args.before_date}')"
        )
    else:
        mode_description = f"last active before {args.before_date}"
    print(f"\nSuspend mode [{action}]: suspending active accounts selected by {mode_description}")
    if exclude_domains:
        print(f"  Excluding domains: {', '.join(sorted(exclude_domains))}")
    print(f"  Candidates for suspension: {len(candidates)}")
    print(f"  Skipped (already inactive): {skipped_inactive}")
    print(f"  Skipped (excluded domain):  {skipped_domain}")
    print(f"  Skipped (user not found):   {skipped_not_found}")
    print(f"  Skipped (active after cutoff): {skipped_recent}")
    print(f"  Skipped (never active, not included): {skipped_never_active}")
    print(f"  Skipped (Service Account): {skipped_service_account}")

    if not candidates and not results:
        print("\nNo accounts to suspend.")
        return

    if not candidates:
        print("\nNo accounts to suspend.")
        out_path = get_available_filename(args.out)
        if out_path != args.out:
            warn(f"Output file {args.out} exists, writing to: {out_path}")
        write_results_csv(out_path, results)
        print(f"Wrote results to: {out_path}")
        return

    # Suspend
    suspended = []
    failed = 0
    billing_conflicts = 0

    for i, u in enumerate(candidates, 1):
        print(f"  [{i}/{len(candidates)}] Suspending {u['email']} (last active: {u['last_active'] or 'never'})...")
        if u.get("account_id"):
            job_title = get_user_profile(u["account_id"], org_headers, session=session)
            if job_title is None:
                warn(f"  Could not verify profile for {u['email']} — skipping")
                results.append(result_for(u, "skipped", "Profile unavailable"))
                continue
        else:
            job_title = ""

        if is_service_account_job_title(job_title):
            skipped_service_account += 1
            print(f"{YELLOW}    Skipped: {u['email']} — Service Account — skipped{RESET}")
            results.append(result_for(u, "skipped", "Service Account"))
            continue

        ok, failure_reason = suspend_user(
            org_id, u, org_headers, dry_run=args.dry_run, session=session
        )
        if ok:
            if not args.dry_run:
                success(f"    Suspended: {u['email']}")
            else:
                print(f"    Would suspend: {u['email']}")
            suspended.append(result_for(u, "suspended" if not args.dry_run else "would_suspend"))
            results.append(suspended[-1])
        else:
            failed += 1
            if failure_reason == "Billing administrator conflict":
                billing_conflicts += 1
            results.append(result_for(u, "failed", failure_reason))

    # Write results
    if results:
        out_path = get_available_filename(args.out)
        if out_path != args.out:
            warn(f"Output file {args.out} exists, writing to: {out_path}")
        write_results_csv(out_path, results)
        print(f"\nWrote results to: {out_path}")

    # Summary
    label = "Suspended" if not args.dry_run else "Would suspend"
    print(f"\nSummary:")
    print(f"  Org users loaded:          {len(all_users)}")
    print(f"  Selection:                 {mode_description}")
    print(f"  Candidates:                {len(candidates)}")
    print(f"  {label:<15} {len(suspended)}")
    print(f"  Skipped (Service Account): {skipped_service_account}")
    if failed:
        print(f"  Failed:                    {failed}")
    if billing_conflicts:
        print(f"  Billing admin conflicts:   {billing_conflicts}")


if __name__ == '__main__':
    main()
