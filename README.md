AtlSuspendActiveUsers
=====================

Purpose
-------
Suspend active Atlassian Cloud accounts selected by a last-active cutoff date or by a single-column email CSV. Managed accounts use the lifecycle API; external accounts use the organization-level access suspension action. The script supports dry-run, domain exclusions, and writing results to CSV.

Prerequisites
-------------
- Python 3.8+ (3.11 recommended)
- requests library (pip install requests)
- Organization API token: `-t` / `--token` or `ATLASSIAN_TOKEN`
- Atlassian site: `-s` / `--site` or `ATLASSIAN_SITE`
- Jira site API credentials: `--jira-email` and `--jira-pat`, or `JIRA_EMAIL` and `JIRA_PAT`
- Org ID: `--org` / `-o` or `ATLASSIAN_ORG`

For each setting, a command-line value takes precedence over its matching environment variable. Jira site API calls require both Jira credentials; the Organization API token is not used for site authentication. Missing required configuration exits with code 2.

Quick examples
--------------
- Suspend accounts last active before 01.01.2023 (live):
  python AtlSuspendActiveUsers.py -d 01.01.2023

- Preview accounts last active before a relative cutoff:
  python AtlSuspendActiveUsers.py -d "3 months ago" --dry-run
  python AtlSuspendActiveUsers.py -d 90d --dry-run

- Dry-run (preview only):
  python AtlSuspendActiveUsers.py -d 01.01.2023 --dry-run

- Suspend users from a UTF-8 CSV with one email per row and no header:
  python AtlSuspendActiveUsers.py --file users.csv

- Preview CSV suspensions:
  python AtlSuspendActiveUsers.py -f users.csv --dry-run

- Specify org and output CSV:
  python AtlSuspendActiveUsers.py --org YOUR_ORG_ID -d 01.06.2024 --out suspended.csv

- Provide authentication and site settings on the command line:
  python AtlSuspendActiveUsers.py -t TOKEN -s example.atlassian.net --jira-email admin@example.com --jira-pat PAT -d 01.01.2023

- Exclude domains from suspension:
  python AtlSuspendActiveUsers.py -d 01.01.2023 --exclude-domain example.com --exclude-domain corp.example.com

Arguments (summary)
-------------------
- -d, --before-date    Cutoff date in DD.MM.YYYY or relative syntax: `3 months ago`, `90 days`, `2w`, `1y`. Accounts last active BEFORE this resolved date are candidates.
- -f, --file           CSV containing one email address per row, without a header. Mutually exclusive with --before-date.
- --org                Atlassian organization ID (or set ATLASSIAN_ORG env var)
- -t, --token          Organization API token (or set ATLASSIAN_TOKEN)
- -s, --site           Atlassian site hostname or URL (or set ATLASSIAN_SITE)
- --jira-email         Jira account email for site API calls (or set JIRA_EMAIL)
- --jira-pat           Jira API token for site API calls (or set JIRA_PAT)
- --exclude-domain     Exclude one or more domains from suspension (can be repeated)
- --include-never-active  Include accounts with no last_active value
- --include-invited  Include invited accounts, including invited accounts with no last_active value
- --out                Output CSV path (default: atl_suspended_users.csv)
- --dry-run            Do not perform suspensions; show what would be done

Use `python AtlSuspendActiveUsers.py --help` for the complete option list. If an Organization API request returns HTTP 401 or 403, the script exits cleanly with guidance to check the Organization API key and organization access.

Behavior notes
--------------
- Date mode combines managed organization users from `GET /admin/v1/orgs/{org_id}/users` with Jira site users from `GET /rest/api/3/users/search` and product access group members from `GET /rest/api/3/group/member`. Organization responses use `links.next` pagination; site and group responses use paginated requests. The lists are merged by account ID, preserving organization activity data when both sources contain the same account.
- External/directory users are discovered through `GET /admin/v1/orgs/{org_id}/directory/users`, with `POST /admin/v1/orgs/{org_id}/directory/users/search` used as a fallback search endpoint when directory listing is unavailable or empty.
- Directory records and site records are merged by account ID. The latest non-empty `last_active` value is retained across organization, directory, site, and product-access data. For active site-only accounts that still lack activity, the script calls `GET /admin/v1/orgs/{org_id}/directory/users/{account_id}/last-active-dates`; inactive accounts are not queried.
- Site and product-group users without a visible email are retained with the stable identifier `<account_id>@external.atlassian`.
- App principals, JSM portal customers, and accounts whose ID starts with `qm:` are excluded from site discovery because they cannot be suspended through the organization APIs.
- Invited accounts are skipped by default; `--include-invited` includes invited accounts older than the cutoff or never active, and routes them through directory suspension.
- File mode matches a populated `emailAddress` exactly, case-insensitively, and accepts a result with a privacy-redacted email address because the search query is the requested email. It uses the returned account ID, display name, active status, and account type.
- CSV input accepts UTF-8 and UTF-8-BOM files, strips whitespace, and ignores blank rows.
- Users not found in the organization are recorded as skipped with reason `User not found`.
- Managed accounts, including Jira users reported with `accountType="atlassian"`, use User Management lifecycle disable. External/unmanaged accounts use `POST /admin/v1/orgs/{org_id}/directory/users/{account_id}/suspend-access`.
- If lifecycle disable returns HTTP 403 for an account classified as managed, including SCIM-managed accounts and verified organization administrators, the script warns and attempts suspension through the organization directory endpoint. Dry-run only previews the initial endpoint.
- Output CSV columns are `email`, `name`, `account_id`, `account_type`, `last_active`, `action`, and `reason`.
- When the top-level last_active is missing, the script falls back to the most recent product-level last_active.
- Account status comparisons are case-insensitive.
- Before suspension, the script calls the user profile endpoint and checks the job title. If the title contains "Service Account" (case-insensitive), the user is skipped and recorded in the CSV with action="skipped" and reason="Service Account".
- Accounts with an account ID are checked through the profile endpoint before suspension so service-account job titles are honored consistently.
- If the profile endpoint returns HTTP 403 for an external account, the account proceeds without a job-title check because external profiles are not organization-managed. Other profile failures remain skipped with action="skipped" and reason="Profile unavailable".
- HTTP 409 suspension responses are recorded as failed with reason "Billing administrator conflict" and do not interrupt processing of later candidates.
- HTTP requests use a retry-enabled session for 429 and 5xx responses.
- The script prints ANSI-colored messages; on Windows you may want to enable VT100 support or use colorama.

Service account exclusion
-------------------------
- Users whose job title contains "Service Account" are automatically skipped.
- Matching is case-insensitive, so "service account", "Service Account", and "SERVICE ACCOUNT" are all treated the same.
- Example output:
  - `Skipped: user@example.com — Service Account — skipped`

License
-------
No license specified. Use and modify as needed.
