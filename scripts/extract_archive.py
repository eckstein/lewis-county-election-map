"""Save a past Lewis County election's certified results in data/archive/<id>/, for build.py.

For elections before the results.votewa.gov feed (2022 through 2025). Everything comes from public
state files, downloaded on each run:

  results.vote.wa.gov/results/<id>/export/<id>_LewisPrecincts.csv
      every Lewis contest, votes by precinct (no header; race, choice, precinct, precinct no., votes)
  results.vote.wa.gov/results/<id>/export/<id>_Lewis.csv
      the same contests' county totals, in ballot order, with candidates' party preferences
  results.vote.wa.gov/results/<id>/export/<id>_AllCounties.csv
      every county's totals: the statewide and district totals for the "vs. statewide" comparison
  results.vote.wa.gov/results/<id>/lewis/
      the county's results page: registered voters, ballots counted and the certification date
  The Secretary of State's statewide precinct shapefile for that year -> site/data/<id>.geojson
  The SOS precinct turnout file, where one was published (2022 and 2024 generals only):
      registered voters and ballots cast by precinct. Without it, turnout is countywide only.

Writes data/archive/<id>/results.csv, wide.csv, summary.json and, when there is precinct turnout,
turnout.csv. build.py turns those into site/data/<id>.json.

With no ids it does every election below, and also redraws the 2022 General's map
(site/data/20221108.geojson) from the 2022 shapefile.

Usage:
  pip install pyshp
  python scripts/extract_archive.py [20241105 ...]
"""

import csv
import datetime as dt
import html
import io
import json
import re
import sys
import urllib.request
import zipfile
from collections import OrderedDict, defaultdict
from pathlib import Path

import shapefile  # pyshp

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build  # noqa: E402  (shared paths and helpers)

ROOT = build.ROOT
SITE = build.OUT
ARCHIVE = ROOT / "data" / "archive"
RESULTS = "https://results.vote.wa.gov/results"
SOS = build.SOS_FILES

# Statewide precinct shapefile for each election (from the SOS precinct-shapefiles page),
# and the SOS precinct turnout file where one exists: (zip url, csv in the zip, registered, ballots).
ELECTIONS = {
    "20220802": {"shapefile": f"{SOS}/2023-05/statewide_precincts_2022general.zip"},
    "20231107": {"shapefile": f"{SOS}/2023-12/Statewide_Precincts_2023General_0.zip"},
    "20240806": {"shapefile": f"{SOS}/2024-12/Statewide_Precincts_2024General_1.zip"},
    "20241105": {"shapefile": f"{SOS}/2024-12/Statewide_Precincts_2024General_1.zip",
                 "turnout": (f"{SOS}/2025-01/2024Gen_Precinct_Results_GIS-Ready.zip",
                             "2024Gen_Precinct_Turnout_GIS-Ready.csv", "G24TREGVOT", "G24TBALCST")},
    "20251104": {"shapefile": f"{SOS}/2025-11/Statewide_Precincts_2025General.zip"},
}
# Field names change from year to year.
NAME_FIELDS = ("PrecinctNa", "PrecName")
NUM_FIELDS = ("PrecinctNu", "Precinct", "PrecCode")
CD_FIELDS = ("CD", "CONG", "Congress")
LD_FIELDS = ("LD", "LEG", "Legis")

# Contests that cover other counties too get a statewide or district comparison. County offices
# and party precinct committee officers share names with other counties' different races, so not those.
LOCAL_JURISDICTIONS = {"County", "Commissioner", "PCO"}
MEASURE_CHOICES = {"YES", "NO", "APPROVED", "REJECTED", "REPEALED", "MAINTAINED"}
PARTIES = [("Democratic", "DEM"), ("Republican", "REP"), ("GOP", "REP"), ("Independent", "IND"),
           ("Libertarian", "LIB"), ("Green", "GRN")]


def get(url):
    return build.fetch(url, timeout=300)


def read_csv(url, header=True):
    text = get(url).decode("utf-8-sig")
    return list(csv.DictReader(io.StringIO(text)) if header else csv.reader(io.StringIO(text)))


def norm(s):
    return " ".join(str(s).replace("(*)", "").upper().split())


def party_of(label):
    """'(Prefers Democratic Party)' or 'Democratic Party Nominees' -> DEM. Only the plain party
    names count, so 'Trump Republican' or 'Progressive Dem' stay as they are: blank."""
    m = re.match(r"\(Prefers (.+) Party\)$|(.+) Party Nominees$", label.strip())
    name = m and (m.group(1) or m.group(2))
    return next((code for word, code in PARTIES if name == word), "")


def choice_name(name):
    name = " ".join(html.unescape(name).split())  # the county file has "O&#39;Haver"
    return "Write-in" if name.upper() == "WRITE-IN" else name


SMALL = {"of", "and", "the", "for", "a", "an", "to", "in", "on", "at", "by"}


def tidy(words):
    """Title-case the county's upper-case jurisdiction names: 'FIRE DISTRICT 10 - PACKWOOD' ->
    'Fire District 10 - Packwood'. Mixed-case words are left alone."""
    keep = {"PUD", "EMS", "II", "III", "U.S.", "EMS:"}
    out = []
    for i, w in enumerate(words.split(" ")):
        if w.isupper() and w not in keep and len(w) > 1:
            w = "-".join(p.capitalize() for p in w.split("-"))
            w = re.sub(r"^Mc(\w)", lambda m: "Mc" + m.group(1).upper(), w)
        if i and w.lower() in SMALL and w != w.lower() and w[1:] == w[1:].lower():
            w = w.lower()
        out.append(w)
    return " ".join(out).replace("Crk", "Creek")


def contest_name(race):
    """The state's race names, worded as the 2026 feed words them where the map groups them."""
    r = " ".join(race.split())
    rules = [
        (r"^Washington State - ", ""),
        (r"^Washington State ", ""),
        (r"^United States ", ""),
        (r"^CONGRESSIONAL DISTRICT (\d+) -? ?U\.S\. Representative$", r"U.S. Representative - Congressional District \1"),
        (r"^LEGISLATIVE DISTRICT (\d+) -? ?(State .+)$", r"\2 - Legislative District \1"),
        (r"^SUPREME COURT -? ?(Justice Position .+)$", r"\1 - Supreme Court"),
        (r"^(COURT OF APPEALS, DIVISION \d+, DISTRICT \d+) -? ?(Judge Position .+)$",
         lambda m: f"{m.group(2)} - {tidy(m.group(1))}"),
        (r"^LEWIS SUPERIOR COURT -? ?(Judge Position .+)$", r"Superior Court \1"),
        (r"^DISTRICT COURT District Court Judge, Dept (\d+)$", r"District Court Judge Dept. \1"),
        (r"^(?:Lewis )?(Assessor|Auditor|Clerk|Coroner|Prosecuting Attorney|Sheriff|Treasurer)$", r"\1"),
        (r"^(?:COUNTY COMMISSIONER DISTRICT #\d+ |Lewis )?County (Commissioner, District \d+)$", r"County \1"),
        (r"^PUD (?:DISTRICT-AT-LARGE|DIST COMM #\d+) (Commissioner District \d+)$", r"PUD \1"),
        (r"^Lewis (?:Lewis County )?", "Lewis County "),
        (r"^(\w+) COUNCIL DIST #\d+ Council District (\d+)$", r"\1 City Council District \2"),
        (r"^SCH DIST (\d+) - (\w+) School \d+ ", r"\2 School District No. \1 "),
        # "FIRE DISTRICT 5 - NAPAVINE Lewis County Fire Protection District No. 5: Proposition ..."
        (r"^.+? ((?:Lewis County Fire Protection District No\. \d+|Riverside Fire Authority): )", r"\1"),
        (r"^(.+?) +(?:Republican|Democratic|Democrat) Precinct Committee Officer$", None),
        (r"^(.+?) +Precinct Committee Officer - (Republican|Democratic|Democrat)$", r"\1 \2 Precinct Committee Officer"),
    ]
    for pattern, repl in rules:
        if repl is None:
            if re.match(pattern, r, flags=re.I):
                break
            continue
        new = re.sub(pattern, repl, r, flags=re.I)
        if new != r:
            r = new
            break
    r = re.sub(r" - (Republican|Democratic|Democrat) Precinct", r" \1 Precinct", r)
    return tidy(r.strip()).replace(" NO. ", " No. ")


def slug(eid, n, text):
    """Stable, readable contest ids: a24-005-governor."""
    return f"a{eid[2:4]}-{n:03d}-" + re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:48].rstrip("-")


def county_page(eid):
    page = get(f"{RESULTS}/{eid}/lewis/").decode("utf-8", "replace")
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", page))

    def field(label):
        m = re.search(re.escape(label) + r" ([\d,/]+)", text)
        if not m:
            raise ValueError(f"no '{label}' on the county results page")
        return m.group(1)

    month, day, year = field("Certification Date").split("/")
    return {
        "registered": int(field("Number of Registered Voters").replace(",", "")),
        "ballotsCast": int(field("Total Ballots Counted").replace(",", "")),
        # Certified at the end of the canvass board meeting; 5 p.m. Pacific is close enough to show a date.
        "certified": dt.datetime(int(year), int(month), int(day), 17, tzinfo=dt.timezone(dt.timedelta(hours=-8)))
                       .astimezone(dt.timezone.utc).isoformat(timespec="seconds"),
        "url": f"{RESULTS}/{eid}/lewis/",
    }


def first(rec, fields):
    return next((rec[f] for f in fields if rec.get(f) not in (None, "")), None)


def write_boundaries(eid, shapefile_url):
    """site/data/<id>.geojson from that year's statewide shapefile. Files without district fields
    take them from the 2026 primary map, whose lines match those years' precinct for precinct."""
    zip_path = build.CACHE / Path(shapefile_url).name
    if not zip_path.exists():
        build.CACHE.mkdir(parents=True, exist_ok=True)
        print(f"  downloading {shapefile_url}")
        zip_path.write_bytes(get(shapefile_url))
    with zipfile.ZipFile(zip_path) as zf:
        stem = next(n[:-4] for n in zf.namelist() if n.lower().endswith(".shp"))
        reader = shapefile.Reader(**{ext: io.BytesIO(zf.read(f"{stem}.{ext}")) for ext in ("shp", "shx", "dbf")})

    later = {f["properties"]["name"]: f["properties"]
             for f in json.loads((SITE / "20260804.geojson").read_text(encoding="utf-8"))["features"]}
    features = []
    for sr in reader.iterShapeRecords():
        rec = sr.record.as_dict()
        if str(rec.get("CountyName", "")).strip().upper() != build.COUNTY_NAME:
            continue
        name = build.norm(first(rec, NAME_FIELDS))
        num = int(first(rec, NUM_FIELDS))
        cd, ld = first(rec, CD_FIELDS), first(rec, LD_FIELDS)
        if cd is None or ld is None:
            cd, ld = later[name]["cd"], later[name]["ld"]
        geom = sr.shape.__geo_interface__
        if geom["type"] == "Polygon":
            geom = {"type": "Polygon", "coordinates": [build.round_ring(r) for r in geom["coordinates"]]}
        else:
            geom = {"type": "MultiPolygon",
                    "coordinates": [[build.round_ring(r) for r in poly] for poly in geom["coordinates"]]}
        features.append({"type": "Feature",
                         "properties": {"name": name, "num": num, "code": rec.get("St_Code") or f"LE{num:08d}",
                                        "cd": int(cd), "ld": int(ld)},
                         "geometry": geom})
    features.sort(key=lambda f: f["properties"]["num"])
    (SITE / f"{eid}.geojson").write_text(json.dumps({"type": "FeatureCollection", "features": features},
                                                    separators=(",", ":")), encoding="utf-8")
    return features


def extract(eid):
    cfg = ELECTIONS[eid]
    out_dir = ARCHIVE / eid
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"[{eid}]")

    features = write_boundaries(eid, cfg["shapefile"])
    on_map = {f["properties"]["name"] for f in features}

    by_precinct = read_csv(f"{RESULTS}/{eid}/export/{eid}_LewisPrecincts.csv", header=False)
    county = read_csv(f"{RESULTS}/{eid}/export/{eid}_Lewis.csv")
    everywhere = read_csv(f"{RESULTS}/{eid}/export/{eid}_AllCounties.csv")

    # The precinct file words races a little differently from the county file ("Governor" vs
    # "Washington State Governor"), but lists the same races in the same order.
    precinct_races = list(OrderedDict.fromkeys(r[0] for r in by_precinct))
    county_races = list(OrderedDict.fromkeys(r["Race"] for r in county))
    if len(precinct_races) != len(county_races):
        raise ValueError(f"{len(precinct_races)} races by precinct but {len(county_races)} in the county file")
    race_for = dict(zip(precinct_races, county_races))

    choices = defaultdict(list)  # county race -> [(choice, party)] in ballot order
    for r in county:
        choices[r["Race"]].append((choice_name(r["Candidate"]), party_of(r["Party"])))
    for p_race, c_race in race_for.items():
        a = {norm(choice_name(r[1])) for r in by_precinct if r[0] == p_race}
        b = {norm(c) for c, _ in choices[c_race]}
        if a != b:
            raise ValueError(f"choices differ for {c_race!r}: {sorted(a ^ b)}")

    # Statewide and district totals, for contests that reach beyond Lewis.
    wide = defaultdict(lambda: defaultdict(int))
    counties = defaultdict(set)
    for r in everywhere:
        if r["Race"] in choices and r["JurisdictionName"] not in LOCAL_JURISDICTIONS:
            wide[r["Race"]][choice_name(r["Candidate"])] += int(r["Votes"] or 0)
            counties[r["Race"]].add(r["County"])

    rows, missing = [], set()
    ids = {}
    for race, choice, precinct, _num, votes in by_precinct:
        if precinct == "Total":
            continue
        name = norm(precinct)
        if name not in on_map:
            missing.add(name)
        c_race = race_for[race]
        title = contest_name(c_race)
        cid = ids.setdefault(c_race, slug(eid, county_races.index(c_race) + 1, title))
        order = [norm(c) for c, _ in choices[c_race]]
        choice = choice_name(choice)
        i = order.index(norm(choice))
        # Measures' choices: Yes/No, Approved/Rejected, or "Levy, Yes".
        is_measure = {c.split(",")[-1].strip() for c in order} <= MEASURE_CHOICES
        rows.append({"contest_id": cid, "contest": title, "type": "BallotMeasure" if is_measure else "Candidate",
                     "order": 99 if choice == "Write-in" else i + 1, "choice": choices[c_race][i][0],
                     "party": choices[c_race][i][1], "precinct": name, "votes": int(votes or 0)})
    if missing:
        raise ValueError(f"precincts in the results but not on the map: {sorted(missing)}")
    if len(set(ids.values())) != len(ids):
        raise ValueError("two contests got the same id")

    with open(out_dir / "results.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    with open(out_dir / "wide.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["contest_id", "counties", "choice", "votes"])
        for race, cid in ids.items():
            if len(counties[race]) > 1:
                for choice, votes in wide[race].items():
                    w.writerow([cid, len(counties[race]), choice, votes])

    summary = county_page(eid)
    turnout = None
    if "turnout" in cfg:
        url, member, reg_col, bal_col = cfg["turnout"]
        with zipfile.ZipFile(io.BytesIO(get(url))) as zf:
            text = zf.read(member).decode("utf-8-sig")
        names = {f["properties"]["code"]: f["properties"]["name"] for f in features}
        turnout = {names[r["St_Code"]]: (int(r[reg_col] or 0), int(r[bal_col] or 0))
                   for r in csv.DictReader(io.StringIO(text)) if r["St_Code"] in names}
        with open(out_dir / "turnout.csv", "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["precinct", "registered", "ballots_cast"])
            for name in sorted(turnout):
                w.writerow([name, *turnout[name]])
        reg, cast = sum(t[0] for t in turnout.values()), sum(t[1] for t in turnout.values())
        print(f"  precinct turnout: {cast} of {reg} (county page: {summary['ballotsCast']} of {summary['registered']})")
    elif (out_dir / "turnout.csv").exists():
        (out_dir / "turnout.csv").unlink()
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=1) + "\n", encoding="utf-8")
    print(f"  {len(features)} precincts on the map, {len(ids)} contests, "
          f"{sum(1 for r in ids if len(counties[r]) > 1)} with statewide or district totals")


def main(ids):
    for eid in ids or ELECTIONS:
        extract(eid)
    if not ids:
        # The 2022 General (scripts/extract_2022.py) uses that year's lines too.
        write_boundaries("20221108", ELECTIONS["20220802"]["shapefile"])
        print("[20221108] boundaries from the 2022 shapefile")


if __name__ == "__main__":
    main(sys.argv[1:])
