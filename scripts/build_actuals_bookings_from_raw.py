from pathlib import Path
import sys


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.ingest.build_actuals_bookings_from_raw import main


if __name__ == "__main__":
    raise SystemExit(main())
