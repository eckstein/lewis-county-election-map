"""Save the final results the "Results by race" page (site/races.html) shows, so
the page loads them from this site instead of polling live feeds.

Writes, under site/data/final/:
  lewis-county-wa-<id>.json  the county's certified results.votewa.gov feed
  washington-<id>.json       the state's certified feed
  national-<id>.json         national races: The People's Tally race list and
                             calls, and civicAPI counts (through our Worker)

Open America is left out: after the election its feed went back to made-up
sample data. Run once, after certification:
  python scripts/freeze_races.py 20261103
"""

import json
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "site" / "data" / "final"
FEED = "https://results.votewa.gov/results/public/api/elections"
WORKER = "https://lc-results-proxy.zacharyeckstein.workers.dev"
TALLY = "https://thepeoplestally.com"
UA = {"User-Agent": "Mozilla/5.0 (votemapwa.org archive)"}


def get(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=120) as resp:
        return json.loads(resp.read().decode("utf-8"))


def write(name, data):
    path = OUT / name
    path.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
    print(f"wrote {path.relative_to(ROOT)} ({path.stat().st_size:,} bytes)")


def main(election_id):
    OUT.mkdir(parents=True, exist_ok=True)
    for slug in ("lewis-county-wa", "washington"):
        feed = get(f"{FEED}/{slug}/{election_id}/data")
        if not feed["election"].get("isOfficialResults"):
            sys.exit(f"{slug} hasn't certified {election_id} yet")
        # The page only reads the election summary, contests and statistics.
        keep = ("election", "ballotItems", "statistics")
        write(f"{slug}-{election_id}.json", {k: feed.get(k) for k in keep})

    live = get(f"{WORKER}/national/live")
    civic = get(f"{WORKER}/national/civic")
    write(f"national-{election_id}.json", {
        "saved": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "core": get(f"{TALLY}/data/core.json"),
        "results": get(f"{TALLY}/data/results.json").get("races") or {},
        "live": {"res": live.get("res") or {}, "st": live.get("st") or {}},
        "civic": civic,
    })


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "20261103")
