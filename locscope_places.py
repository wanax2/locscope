#!/usr/bin/env python3
"""LocScope places module.

Turns a Google Timeline export (Timeline.json from the phone) into named-place
reports. Place IDs are resolved to names with the Google Places API (New) and
kept in a local cache file, so each place is only ever looked up once.

LocScope itself uses this module automatically (see apply() and write_csvs() at the
bottom): place names and types from the cache go into the main report, and new
places are looked up when a Google key is available.

It can also be run by itself (PowerShell):
    $env:GOOGLE_MAPS_API_KEY = "your-key"
    python locscope_places.py Timeline.json --out "LocScope Places"

Without a key it still runs, using whatever is already in places_cache.json.

Reports written to the output folder (CSV, open in Excel):
    all_visits.csv       every visit to a named place
    places.csv           one row per place: visits, hours, first/last visit
    restaurants.csv      food and drink visits only
    overnight_stays.csv  nights away from home (hotels, rentals, family)
    closed_removed.csv   closed businesses and places deleted from Google Maps
    travel_by_year.csv   miles and hours by travel mode per year
    categories_by_year.csv  hours per place group per year
"""
import argparse, collections, csv, datetime as dt, json, math, os, re, sys, time
import urllib.error, urllib.parse, urllib.request

API = "https://places.googleapis.com/v1/places/"
FIELDS = "id,displayName,formattedAddress,primaryTypeDisplayName,types,businessStatus,location"
HOME_TYPES = ("HOME", "INFERRED_HOME")
WORK_TYPES = ("WORK", "INFERRED_WORK")

GROUPS = [
    ("Food & drink", r"restaurant|cafe|café|coffee|bar\b|pub|grill|pizza|bakery|diner|deli|ice cream|brewery|winery|steak|sushi|taco|burger|bistro|brasserie|creperie|donut|bagel|sandwich|kebab|yogurt|cake|food court|barbecue|crab house|salad|cider|distillery|tavern|juice|dessert|chocolate|noodle|ramen|buffet|takeout|cocktail|chicken|seafood|breakfast|brunch|beer garden|pizza delivery"),
    ("Lodging", r"hotel|\binn\b|resort|motel|lodging|bed & breakfast|hostel|vacation|cabin|campground"),
    ("Groceries & markets", r"grocery|supermarket|market|warehouse store|butcher|cheese|farm shop|orchard|produce|spice|liquor|wine store|beer store|convenience"),
    ("Gas & auto", r"gas station|dealer|auto|car wash|tire|truck stop|car detailing|powersports|car rental|parking|rest stop|park & ride"),
    ("Health", r"heliport|anesthesi|internist|hospital|clinic|dentist|doctor|dermatolog|optometr|eye care|optician|pharmacy|drug store|medical|urgent care|emergency|veterinar|animal hospital|ophthalm|radiolog|physical therapy|laboratory"),
    ("Travel & transit", r"airport|subway|bus stop|bus station|train|station|ferry|marina|boat|yacht|transit"),
    ("Parks & outdoors", r"park|garden|preserve|trail|beach|lake|river|forest|refuge|hiking|picnic|scenic|playground|golf|nature|farm\b|swimming|reserve"),
    ("Culture & sights", r"embassy|convention|live music|stadium|zoo|bridge|cultural|museum|historical|landmark|gallery|theater|theatre|cinema|art |arts|observatory|tourist|visitor center|memorial|shrine|church|cemetery|battlefield|library|event venue|wedding|fairground|amusement|circus|comedy|monument"),
    ("Shopping", r"store|shop|mall|outlet|boutique|jewel|furniture|nursery|garden center|antique|thrift|business center|florist|auction|wholesaler|supplier|showroom|plaza"),
    ("Services", r"bank|credit union|salon|barber|cleaner|laundr|post office|shipping|insurance|law|legal|real estate|tax|government|courthouse|city hall|police|school|university|college|preschool|gym|fitness|spa|nail|waxing|massage|landscap|inspector|consultant|office|non-profit|charity|martial|dance"),
    ("Residential & addresses", r"address|apartment|condominium|home builder|locality|property management|premise"),
]


def group_for(category):
    c = (category or "").lower()
    if not c:
        return "Uncategorized"
    for name, rx in GROUPS:
        if re.search(rx, c):
            return name
    return "Other"


def latlng(text):
    a = re.findall(r"-?\d+\.\d+", text or "")
    return (float(a[0]), float(a[1])) if len(a) >= 2 else (None, None)


def metres(a, b, c, d):
    return math.hypot((a - c) * 111000, (b - d) * 111000 * math.cos(math.radians(a)))


# ---------------------------------------------------------------- loading
def load_timeline(path):
    data = json.load(open(path, encoding="utf-8"))
    visits, moves = [], []
    for seg in data.get("semanticSegments", []):
        try:
            s = dt.datetime.fromisoformat(seg["startTime"])
            e = dt.datetime.fromisoformat(seg["endTime"])
        except (KeyError, ValueError):
            continue
        v = seg.get("visit")
        if v:
            tc = v.get("topCandidate", {})
            pid = tc.get("placeId")
            lat, lng = latlng(tc.get("placeLocation", {}).get("latLng"))
            if pid and lat is not None:
                visits.append(dict(start=s, end=e, pid=pid, type=tc.get("semanticType", "UNKNOWN"),
                                   lat=lat, lng=lng, prob=tc.get("probability") or 0))
        a = seg.get("activity")
        if a:
            moves.append(dict(start=s, end=e, mode=a.get("topCandidate", {}).get("type", "UNKNOWN"),
                              metres=a.get("distanceMeters") or 0))
    return visits, moves


# ---------------------------------------------------------------- resolver
class PlaceCache:
    """place_id -> {name, category, address, city, status, lat, lng, fetched}."""

    def __init__(self, path):
        self.path = path
        self.d = json.load(open(path, encoding="utf-8")) if os.path.exists(path) else {}

    def save(self):
        tmp = self.path + ".tmp"
        json.dump(self.d, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=0)
        os.replace(tmp, self.path)


def city_of(address):
    p = [x.strip() for x in (address or "").split(",")]
    if p and p[-1] in ("USA", "United States"):
        p = p[:-1]
    if len(p) >= 2:
        m = re.match(r"^([A-Z]{2})\b", p[-1])
        return f"{p[-2]} {m.group(1)}" if m else f"{p[-2]}, {p[-1]}"
    return p[0] if p else ""


def fetch_place(pid, key):
    req = urllib.request.Request(API + urllib.parse.quote(pid),
                                 headers={"X-Goog-Api-Key": key, "X-Goog-FieldMask": FIELDS})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            j = json.load(r)
    except urllib.error.HTTPError as err:
        if err.code in (400, 404):          # ID no longer exists in Google Maps
            return dict(name="", category="", address="", city="", status="REMOVED")
        raise
    addr = j.get("formattedAddress", "")
    cat = (j.get("primaryTypeDisplayName") or {}).get("text", "")
    if not cat and j.get("types"):
        cat = j["types"][0].replace("_", " ").capitalize()
    status = {"CLOSED_PERMANENTLY": "Closed", "CLOSED_TEMPORARILY": "Temporarily closed"}.get(
        j.get("businessStatus", ""), "")
    loc = j.get("location") or {}
    return dict(name=(j.get("displayName") or {}).get("text", ""), category=cat, address=addr,
                city=city_of(addr), status=status, lat=loc.get("latitude"), lng=loc.get("longitude"))


def resolve(visits, cache, key, max_calls, pause=0.1):
    need = [p for p in dict.fromkeys(v["pid"] for v in visits
                                     if v["type"] not in HOME_TYPES + WORK_TYPES) if p not in cache.d]
    if not need:
        return
    if not key:
        print(f"{len(need)} places not in cache and no API key set; they will show as unresolved.")
        return
    todo = need[:max_calls]
    print(f"Looking up {len(todo)} of {len(need)} new places...")
    for n, pid in enumerate(todo, 1):
        try:
            rec = fetch_place(pid, key)
        except Exception as err:            # stop cleanly on quota/network trouble
            print("Stopped:", err)
            break
        rec["fetched"] = dt.date.today().isoformat()
        cache.d[pid] = rec
        if n % 50 == 0:
            cache.save(); print(f"  {n}/{len(todo)}")
        time.sleep(pause)
    cache.save()


# ---------------------------------------------------------------- reports
def write(path, header, rows):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f); w.writerow(header); w.writerows(rows)
    print(f"  {os.path.basename(path)}: {len(rows)} rows")


def build_reports(visits, moves, cache, out):
    os.makedirs(out, exist_ok=True)
    home = [(v["lat"], v["lng"]) for v in visits if v["type"] in HOME_TYPES]
    work = [(v["lat"], v["lng"]) for v in visits if v["type"] in WORK_TYPES]

    def near(points, v, limit):
        return any(metres(v["lat"], v["lng"], a, b) < limit for a, b in set(points))

    rows, agg, removed = [], {}, {}
    for v in visits:
        mins = round((v["end"] - v["start"]).total_seconds() / 60)
        rec = cache.d.get(v["pid"])
        if v["type"] in HOME_TYPES:
            key = ("Home", "Home", "Home", "", "")
        elif v["type"] in WORK_TYPES:
            key = ("Work", "Work", "Work", "", "")
        elif rec and rec.get("name"):
            key = (rec["name"], rec.get("category", ""), group_for(rec.get("category")),
                   rec.get("city", ""), rec.get("status", ""))
            rows.append([v["start"].strftime("%Y-%m-%d"), key[0], key[1], key[2], key[3], mins,
                         v["start"].strftime("%H:%M"), v["end"].strftime("%H:%M"),
                         v["start"].strftime("%a"), key[4], round(v["prob"] * 100)])
        else:
            # deleted from Google Maps (or not looked up yet): try to explain it
            if near(home, v, 80):
                label = "Home (older place ID)"
            elif near(work, v, 200):
                label = "Work (older place ID)"
            else:
                label = "(removed from Google Maps)" if rec else "(not looked up yet)"
            key = (label, "", "Unknown", "", "Removed" if rec else "")
            r = removed.setdefault(v["pid"], [label, 0, 0, v["start"], v["end"], v["lat"], v["lng"]])
            r[1] += 1; r[2] += mins; r[3] = min(r[3], v["start"]); r[4] = max(r[4], v["end"])
        a = agg.setdefault(key, [0, 0, v["start"], v["end"]])
        a[0] += 1; a[1] += mins; a[2] = min(a[2], v["start"]); a[3] = max(a[3], v["end"])

    rows.sort(key=lambda r: (r[0], r[6]))
    head = ["Date", "Place", "Category", "Group", "City", "Minutes", "Arrive", "Leave", "Day",
            "Status", "Google confidence %"]
    write(os.path.join(out, "all_visits.csv"), head, rows)
    write(os.path.join(out, "restaurants.csv"), head, [r for r in rows if r[3] == "Food & drink"])

    places = [[k[0], k[1], k[2], k[3], a[0], round(a[1] / 60, 1), a[2].strftime("%Y-%m-%d"),
               a[3].strftime("%Y-%m-%d"), k[4]] for k, a in agg.items()]
    places.sort(key=lambda r: -r[4])
    write(os.path.join(out, "places.csv"),
          ["Place", "Category", "Group", "City", "Visits", "Total hours", "First visit", "Last visit",
           "Status"], places)

    # closed businesses + removed IDs, with links for looking up what used to be there
    def links(name, lat, lng, year):
        q = urllib.parse.quote_plus(f"{name} closed" if name else f"{lat},{lng} business {year}")
        return (f"https://www.google.com/search?q={q}",
                f"https://www.google.com/maps/@{lat},{lng},19z",
                f"https://web.archive.org/web/{year}0601000000*/{urllib.parse.quote(name)}" if name else "")
    closed = []
    for p in places:
        if p[8] == "Closed":
            rec = next((r for r in cache.d.values() if r.get("name") == p[0] and r.get("city", "") == p[3]), {})
            closed.append(["Closed business", p[0], p[1], p[3], p[4], p[5], p[6], p[7],
                           rec.get("lat", ""), rec.get("lng", "")] + list(links(p[0], rec.get("lat", ""), rec.get("lng", ""), p[7][:4])))
    named = [(r["lat"], r["lng"], r["name"]) for r in cache.d.values() if r.get("name") and r.get("lat")]
    for pid, r in sorted(removed.items(), key=lambda kv: -kv[1][1]):
        hint = ""
        if named:
            b = min(named, key=lambda n: metres(r[5], r[6], n[0], n[1]))
            hint = f"{round(metres(r[5], r[6], b[0], b[1]))} m from {b[2]}"
        closed.append(["Removed from Google Maps", r[0], hint, "", r[1], round(r[2] / 60, 1),
                       r[3].strftime("%Y-%m-%d"), r[4].strftime("%Y-%m-%d"), round(r[5], 5), round(r[6], 5)]
                      + list(links("", round(r[5], 5), round(r[6], 5), r[4].year)))
    write(os.path.join(out, "closed_removed.csv"),
          ["Kind", "Place", "Type / nearest known place", "City", "Visits", "Total hours", "First visit",
           "Last visit", "Latitude", "Longitude", "Web search", "Map", "Web archive"], closed)

    # overnight stays: 4+ hours away from home/work that span 3 a.m., merged per place
    stays = []
    for v in sorted(visits, key=lambda v: v["start"]):
        if v["type"] in HOME_TYPES + WORK_TYPES or near(home, v, 80):
            continue
        three = v["start"].replace(hour=3, minute=0, second=0, microsecond=0)
        if three < v["start"]:
            three += dt.timedelta(days=1)
        if (v["end"] - v["start"]).total_seconds() >= 4 * 3600 and three < v["end"]:
            if stays and stays[-1]["pid"] == v["pid"] and (v["start"] - stays[-1]["end"]).total_seconds() < 36 * 3600:
                stays[-1]["end"] = v["end"]
            else:
                stays.append(dict(v))
    srows = []
    for s in stays:
        rec = cache.d.get(s["pid"]) or {}
        srows.append([s["start"].strftime("%Y-%m-%d"), s["end"].strftime("%Y-%m-%d"),
                      max(1, (s["end"].date() - s["start"].date()).days),
                      rec.get("name") or "(unresolved)", rec.get("category", ""), rec.get("city", ""),
                      round(s["lat"], 5), round(s["lng"], 5)])
    write(os.path.join(out, "overnight_stays.csv"),
          ["Check-in", "Check-out", "Nights", "Place", "Category", "City", "Latitude", "Longitude"], srows)

    # travel by mode per year
    t = collections.defaultdict(lambda: [0, 0.0, 0.0])
    for m in moves:
        k = (m["start"].year, m["mode"].replace("_", " ").capitalize())
        t[k][0] += 1; t[k][1] += m["metres"] / 1609.344
        t[k][2] += (m["end"] - m["start"]).total_seconds() / 3600
    write(os.path.join(out, "travel_by_year.csv"), ["Year", "Mode", "Trips", "Miles", "Hours"],
          [[y, mode, a[0], round(a[1]), round(a[2])] for (y, mode), a in sorted(t.items())])

    # hours per group per year
    g = collections.defaultdict(float)
    for r in rows:
        g[(r[0][:4], r[3])] += r[5] / 60
    write(os.path.join(out, "categories_by_year.csv"), ["Year", "Group", "Hours"],
          [[y, grp, round(h, 1)] for (y, grp), h in sorted(g.items())])



# ======================================================================
# Used by locscope.py: name places in the main report, extra CSVs
# ======================================================================

KEY_FILE = "google_api_key.txt"
CACHE_FILE = "places_cache.json"
NEW_CSVS = ("place_visits.csv", "restaurants.csv", "lodging_stays.csv", "closed_removed.csv",
            "categories_by_year.csv")


def ptype_for(category):
    """Google's category -> LocScope's own place-type groups (the ones locscope_plus uses)."""
    c = (category or "").lower()
    g = group_for(category)
    if g == "Gas & auto":
        return "Gas" if re.search(r"gas station|truck stop", c) else "Shopping"
    if g == "Culture & sights":
        return "Worship" if re.search(r"church|shrine|synagogue|mosque|temple", c) else "Sights & culture"
    if g == "Services":
        if re.search(r"school|university|college|preschool", c):
            return "Education"
        if re.search(r"gym|fitness|martial|dance", c):
            return "Fitness & sports"
        return "Offices & services"
    return {"Food & drink": "Food & drink", "Lodging": "Lodging", "Groceries & markets": "Groceries",
            "Health": "Health & medical", "Travel & transit": "Travel & transit",
            "Parks & outdoors": "Parks & outdoors", "Shopping": "Shopping",
            "Residential & addresses": "Homes & neighborhoods", "Other": "Other"}.get(g)


def _dirs(args):
    here = os.path.dirname(os.path.abspath(__file__))
    geo = getattr(args, "geodata", None) or os.path.join(here, "geodata")
    return here, geo


def find_key(args):
    """--google-key, else the GOOGLE_MAPS_API_KEY variable, else google_api_key.txt beside the cache or script."""
    k = (getattr(args, "google_key", None) or os.environ.get("GOOGLE_MAPS_API_KEY") or "").strip()
    if k:
        return k
    here, geo = _dirs(args)
    for d in (geo, here, os.getcwd()):
        try:
            with open(os.path.join(d, KEY_FILE), encoding="utf-8") as f:
                k = f.read().strip()
            if k:
                return k
        except OSError:
            pass
    return ""


def open_cache(args):
    """The place-name cache. A places_cache.json beside the script or in the current folder is merged in once."""
    here, geo = _dirs(args)
    path = getattr(args, "places_cache", None) or os.path.join(geo, CACHE_FILE)
    try:
        cache = PlaceCache(path)
    except (OSError, ValueError):
        cache = PlaceCache(os.devnull)
        cache.path, cache.d = path, {}
    added = 0
    for d in (here, os.getcwd()):
        seed = os.path.join(d, CACHE_FILE)
        if os.path.abspath(seed) == os.path.abspath(path) or not os.path.exists(seed):
            continue
        try:
            with open(seed, encoding="utf-8") as f:
                for k, v in json.load(f).items():
                    if k not in cache.d:
                        cache.d[k] = v
                        added += 1
        except (OSError, ValueError):
            pass
    if added:
        try:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            cache.save()
        except OSError:
            pass
    return cache


def apply(an):
    """Give Google's name and type to every place LocScope only knows by place ID. Call after build_places()."""
    a = an.args
    if getattr(a, "no_google_places", False):
        return None
    cache = open_cache(a)
    targets = [p for p in an.places.values()
               if p.get("place_id") and not p.get("named") and not p["semantic"]
               and p is not an.home and p is not an.work]
    targets.sort(key=lambda p: -p["hours"])
    need = [p["place_id"] for p in targets if p["place_id"] not in cache.d]
    if need:
        key = find_key(a)
        if key:
            todo = need[:max(0, getattr(a, "places_max", 1000))]
            print(f"Place names: looking up {len(todo)} of {len(need)} new places on Google (sends their place IDs)...")
            for n, pid in enumerate(todo, 1):
                try:
                    rec = fetch_place(pid, key)
                except Exception as err:  # noqa: BLE001  quota / network / bad key: stop, keep what we have
                    print(f"  Google lookups stopped: {err}")
                    break
                rec["fetched"] = dt.date.today().isoformat()
                cache.d[pid] = rec
                if n % 50 == 0:
                    print(f"  {n}/{len(todo)}")
                    cache.save()
                time.sleep(0.1)
            try:
                cache.save()
            except OSError:
                pass
        else:
            print(f"Place names: {len(need)} places aren't in the cache yet. Put a Google Places API key in "
                  f"{KEY_FILE} (next to the script) or in GOOGLE_MAPS_API_KEY to name them.")
    named = closed = removed = 0
    for p in targets:
        rec = cache.d.get(p["place_id"])
        if not rec:
            continue
        p["g"] = rec
        if rec.get("name"):
            if not p.get("name"):
                p["name"] = rec["name"]
            if not p.get("address") and rec.get("address"):
                p["address"] = rec["address"]
            t = ptype_for(rec.get("category"))
            if t:
                p["ptype"] = t
            named += 1
            closed += rec.get("status") == "Closed"
        elif rec.get("status") == "REMOVED":
            removed += 1
    for p in an.places.values():  # older place IDs Google itself tagged Home / Work: say so instead of bare coordinates
        if p.get("name") or p.get("named") or not p["semantic"] or p is an.home or p is an.work:
            continue
        kind = p["semantic"].most_common(1)[0][0]
        ref = an.home if kind == "HOME" else an.work
        same = ref is not None and metres(p["lat"], p["lon"], ref["lat"], ref["lon"]) < 300
        p["name"] = kind.capitalize() if same else f"{kind.capitalize()} (earlier or other)"
    if targets:
        print(f"  place names from Google: {named:,} of {len(targets):,} places "
              f"({closed:,} now closed, {removed:,} no longer on Google Maps)")
    return dict(named=named, closed=closed, removed=removed, places=len(targets))


def _city(an, p):
    rec = p.get("g") or {}
    if rec.get("city"):
        return rec["city"]
    r = p.get("region")
    return ", ".join(x for x in (r[0], r[1]) if x) if r else ""


def write_csvs(an, out):
    """place_visits / restaurants / lodging_stays / closed_removed / categories_by_year, from the analyzed history."""
    if not any(p.get("g") for p in an.places.values()):
        return []
    from locscope import display_name

    def w(name, header, rows):
        with open(os.path.join(out, name), "w", newline="", encoding="utf-8-sig") as f:
            cw = csv.writer(f)
            cw.writerow(header)
            cw.writerows(rows)

    rows = []
    by_year = collections.defaultdict(float)
    for v in sorted(an.visits, key=lambda v: v["start"]):
        p = an.places.get(v.get("place"))
        rec = (p or {}).get("g")
        if not rec or not rec.get("name"):
            continue
        ls, le = an.local(v["start"]), an.local(v["end"])
        mins = round((v["end"] - v["start"]).total_seconds() / 60)
        grp = group_for(rec.get("category"))
        rows.append([ls.strftime("%Y-%m-%d"), display_name(an, p), rec.get("category", ""), grp, _city(an, p), mins,
                     ls.strftime("%H:%M"), le.strftime("%H:%M" if le.date() == ls.date() else "%Y-%m-%d %H:%M"),
                     ls.strftime("%a"), rec.get("status", "")])
        by_year[(ls.year, grp)] += mins / 60
    head = ["date", "place", "category", "group", "city", "minutes", "arrive", "leave", "weekday", "status"]
    w("place_visits.csv", head, rows)
    w("restaurants.csv", head, [r for r in rows if r[3] == "Food & drink"])
    w("categories_by_year.csv", ["year", "group", "hours"],
      [[y, g, round(h, 1)] for (y, g), h in sorted(by_year.items())])

    # nights away: a stop of 4+ hours that includes 3 a.m., not at home or work; back-to-back nights are merged
    stays = []
    for v in sorted(an.visits, key=lambda v: v["start"]):
        p = an.places.get(v.get("place"))
        if p is None or p is an.home or p is an.work or p["semantic"]:
            continue
        if an.home is not None and metres(v["lat"], v["lon"], an.home["lat"], an.home["lon"]) < 150:
            continue
        ls, le = an.local(v["start"]), an.local(v["end"])
        three = ls.replace(hour=3, minute=0, second=0, microsecond=0)
        if three < ls:
            three += dt.timedelta(days=1)
        if (le - ls).total_seconds() >= 4 * 3600 and three < le:
            if stays and stays[-1][2] is p and (ls - stays[-1][1]).total_seconds() < 36 * 3600:
                stays[-1][1] = le
            else:
                stays.append([ls, le, p])
    w("lodging_stays.csv", ["check_in", "check_out", "nights", "place", "category", "city", "lat", "lon"],
      [[s.strftime("%Y-%m-%d"), e.strftime("%Y-%m-%d"), max(1, (e.date() - s.date()).days), display_name(an, p),
        (p.get("g") or {}).get("category", ""), _city(an, p), f"{p['lat']:.5f}", f"{p['lon']:.5f}"] for s, e, p in stays])

    # closed businesses and places Google has deleted, with links for finding out what was there
    known = [(p["lat"], p["lon"], p["name"]) for p in an.places.values() if (p.get("g") or {}).get("name")]
    closed = []
    for p in sorted(an.places.values(), key=lambda p: -p["n"]):
        rec = p.get("g") or {}
        st = rec.get("status")
        if st not in ("Closed", "REMOVED"):
            continue
        first, last = an.local(p["first"]), an.local(p["last"])
        la, lo = round(p["lat"], 5), round(p["lon"], 5)
        if st == "Closed":
            nm, kind, hint = rec["name"], "Closed business", rec.get("category", "")
            q = f"{nm} {_city(an, p)} closed"
            arch = f"https://web.archive.org/web/{last.year}0601000000*/{urllib.parse.quote(nm)}"
        else:
            nm, kind, hint, arch = display_name(an, p), "Removed from Google Maps", "", ""
            if known:
                b = min(known, key=lambda k: metres(la, lo, k[0], k[1]))
                hint = f"{round(metres(la, lo, b[0], b[1]))} m from {b[2]}"
            q = f"{la},{lo} business {last.year}"
        closed.append([kind, nm, hint, _city(an, p), p["n"], round(p["hours"], 1), first.strftime("%Y-%m-%d"),
                       last.strftime("%Y-%m-%d"), la, lo,
                       "https://www.google.com/search?q=" + urllib.parse.quote_plus(q),
                       f"https://www.google.com/maps/@{la},{lo},19z", arch])
    w("closed_removed.csv", ["kind", "place", "type_or_nearest_known_place", "city", "visits", "hours", "first_visit",
                             "last_visit", "lat", "lon", "web_search", "map", "web_archive"], closed)
    return list(NEW_CSVS)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("timeline", help="Timeline.json exported from Google Maps on your phone")
    ap.add_argument("--out", default="LocScope Places", help="output folder")
    ap.add_argument("--cache", default="places_cache.json", help="place-name cache file")
    ap.add_argument("--max-calls", type=int, default=1000,
                    help="most API lookups in one run (keeps you inside the free allowance)")
    ap.add_argument("--retry-removed", action="store_true",
                    help="look up places previously marked removed again")
    a = ap.parse_args()
    visits, moves = load_timeline(a.timeline)
    print(f"{len(visits)} visits, {len(moves)} trips between places")
    cache = PlaceCache(a.cache)
    if a.retry_removed:
        for k in [k for k, r in cache.d.items() if r.get("status") == "REMOVED"]:
            del cache.d[k]
    resolve(visits, cache, os.environ.get("GOOGLE_MAPS_API_KEY", ""), a.max_calls)
    build_reports(visits, moves, cache, a.out)


if __name__ == "__main__":
    sys.exit(main())
