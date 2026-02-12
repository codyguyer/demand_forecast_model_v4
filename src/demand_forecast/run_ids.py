from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional


def generate_run_id(prefix: str = "RUN", when: Optional[datetime] = None) -> str:
    ts = when or datetime.now(timezone.utc)
    ts = ts.astimezone(timezone.utc)
    return f"{prefix}_{ts.strftime('%Y%m%d_%H%M%SZ')}"

