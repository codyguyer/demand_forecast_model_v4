import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]
ESSBASE_DIR = BASE_DIR / "data" / "raw" / "essbase"
REFRESH_SCRIPT = ESSBASE_DIR / "refresh_essbase_workbook.py"
CREDENTIALS_PATH = BASE_DIR / ".local" / "essbase_credentials.json"
WORKBOOKS = (
    "Actuals_raw_data.xlsx",
    "Bookings_raw_data.xlsx",
    "Budget_raw_data.xlsx",
    "Shipments (scheduled and unscheduled).xlsx",
    "Forecasts_raw_data.xlsx",
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Refresh the raw Essbase input workbooks used by the SQL pipeline."
    )
    parser.add_argument("--username", default=None, help="Essbase username.")
    parser.add_argument(
        "--password",
        default=None,
        help="Essbase password. Defaults to .local/essbase_credentials.json or ESSBASE_PASSWORD.",
    )
    parser.add_argument(
        "--no-verify",
        action="store_true",
        help="Skip the post-refresh numeric-cell verification (--verify in the shared driver). "
        "Default ON: an empty/cleared grid after refresh raises and the workbook is not saved.",
    )
    return parser.parse_args()


def load_local_credentials() -> dict[str, str]:
    if not CREDENTIALS_PATH.exists():
        return {}
    payload = json.loads(CREDENTIALS_PATH.read_text(encoding="utf-8"))
    return {
        "username": str(payload.get("username", "")).strip(),
        "password": str(payload.get("password", "")).strip(),
    }


def refresh_workbook(workbook_name: str, username: str, password: str, verify: bool = True) -> None:
    workbook_path = ESSBASE_DIR / workbook_name
    if not workbook_path.exists():
        raise FileNotFoundError(f"Workbook not found: {workbook_path}")
    cmd = [
        sys.executable,
        str(REFRESH_SCRIPT),
        "--workbook",
        str(workbook_path),
        "--username",
        username,
        "--password",
        password,
    ]
    if verify:
        cmd.append("--verify")
    subprocess.run(cmd, cwd=ESSBASE_DIR, check=True)


def main() -> int:
    args = parse_args()
    local_creds = load_local_credentials()
    username = args.username or local_creds.get("username") or os.getenv("ESSBASE_USERNAME") or "cguyer"
    password = args.password or local_creds.get("password") or os.getenv("ESSBASE_PASSWORD")
    if not password:
        raise ValueError("ESSBASE password is required. Pass --password or set ESSBASE_PASSWORD.")
    if not REFRESH_SCRIPT.exists():
        raise FileNotFoundError(f"Refresh script not found: {REFRESH_SCRIPT}")

    for workbook_name in WORKBOOKS:
        print(f"Refreshing {workbook_name} ...")
        refresh_workbook(workbook_name, username, password, verify=not args.no_verify)
    print("All Essbase workbooks refreshed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
