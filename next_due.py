"""Print the epoch time of the next posts.csv row that is not yet due and not yet posted (nothing if none)."""
import csv
from datetime import datetime, timezone

now = datetime.now(timezone.utc)
with open("posts.csv", newline="", encoding="utf-8") as f:
    times = [datetime.fromisoformat(r["time"]) for r in csv.DictReader(f) if not (r["status"] or "").strip()]
upcoming = [t for t in times if t > now]
if upcoming:
    print(int(min(upcoming).timestamp()))
