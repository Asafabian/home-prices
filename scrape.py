# Nightly price robot for "חשבונות הבית".
# Pulls the official price files (Israeli price-transparency law) for a few
# branches only, keeps one small JSON for the app and a history of changes.
import csv, glob, gzip, io, json, os, re, shutil, sys, tempfile, zipfile, datetime
import xml.etree.ElementTree as ET

from il_supermarket_scarper import ScarpingTask
from il_supermarket_scarper.utils import FileTypesFilters

TODAY = datetime.datetime.utcnow().strftime("%Y-%m-%d")
OUT = "data"
LATEST = os.path.join(OUT, "latest.json")
HISTORY = os.path.join(OUT, "history.csv")

# scraper name, name in the app, city names/codes to keep, run only once?
CHAINS = [
    ("RAMI_LEVY", "רמי לוי בשכונה", ["גבעתיים", "6300"], False),
    ("SHUFERSAL", "שופרסל", ["גבעתיים", "6300"], False),
    ("TIV_TAAM", "טיב טעם", ["גבעתיים", "6300"], False),
    ("OSHER_AD", "אושר עד, בני ברק", ["בני ברק", "6100"], True),
]


def ftype(*names):
    for n in names:
        if hasattr(FileTypesFilters, n):
            return getattr(FileTypesFilters, n).name
    raise SystemExit("file type not found: %s" % (names,))


STORE_T = ftype("STORE_FILE")
PRICE_T = ftype("PRICE_FULL_FILE", "PRICE_FILE")


def download(scraper, types, regex=None):
    """Run the open-source scraper in a fresh folder, return downloaded files."""
    work = tempfile.mkdtemp()
    here = os.getcwd()
    os.chdir(work)
    try:
        kw = dict(enabled_scrapers=[scraper], files_types=[types], multiprocessing=1)
        if regex:
            kw["file_name_regex"] = regex
        task = ScarpingTask(**kw)
        task.start(limit=None, single_pass=True)
        if hasattr(task, "join"):
            task.join()  # start() runs in the background: wait for the downloads
    finally:
        os.chdir(here)
    files = [f for f in glob.glob(os.path.join(work, "**", "*"), recursive=True)
             if os.path.isfile(f) and not f.endswith(".json")]
    print("   downloaded %d files" % len(files))
    return files


def read_xml(path):
    data = open(path, "rb").read()
    if data[:2] == b"\x1f\x8b":
        data = gzip.decompress(data)
    elif data[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            data = z.read(z.namelist()[0])
    return ET.fromstring(data)


def low(el):
    return {c.tag.lower(): (c.text or "").strip() for c in el}


def find_stores(files, cities):
    keep = {}
    seen = set()
    for f in files:
        try:
            root = read_xml(f)
        except Exception as e:
            print("   could not read", os.path.basename(f), e)
            continue
        for el in root.iter():
            d = low(el)
            if "storeid" not in d:
                continue
            city = d.get("city", "")
            seen.add(city)
            if any(c == city or c in city for c in cities):
                sid = str(int(d["storeid"])) if d["storeid"].isdigit() else d["storeid"]
                keep[sid] = d.get("storename", "") or d.get("storeid")
    return keep, seen


def num(x):
    try:
        return round(float(x), 2)
    except Exception:
        return None


def read_prices(files, stores):
    """Latest PriceFull per store -> {code: [name, price, weighted, unitPrice, qty, branch]}"""
    latest = {}
    for f in files:
        m = re.search(r"PriceFull\d+-0*(\d+)-(\d{8,14})", os.path.basename(f), re.I)
        if not m or m.group(1) not in stores:
            continue
        sid, stamp = m.group(1), m.group(2)
        if sid not in latest or stamp > latest[sid][0]:
            latest[sid] = (stamp, f)
    items = {}
    for sid, (stamp, f) in latest.items():
        branch = stores[sid]
        try:
            root = read_xml(f)
        except Exception as e:
            print("   could not read", os.path.basename(f), e)
            continue
        n = 0
        for el in root.iter():
            if el.tag.lower() not in ("item", "product"):
                continue
            d = low(el)
            code, price = d.get("itemcode"), num(d.get("itemprice"))
            if not code or not price:
                continue
            name = d.get("itemname") or d.get("itemnm") or ""
            weighted = d.get("bisweighted", "0") in ("1", "true")
            row = [name, price, 1 if weighted else 0, num(d.get("unitofmeasureprice")),
                   (d.get("quantity", "") + " " + d.get("unitqty", "")).strip(), branch]
            if code not in items or price < items[code][1]:
                items[code] = row
            n += 1
        print("   %s: %d items" % (branch, n))
    return items


def main():
    os.makedirs(OUT, exist_ok=True)
    old = json.load(open(LATEST, encoding="utf-8")) if os.path.exists(LATEST) else {"chains": {}, "items": {}}
    new_items, status = {}, {}
    for scraper, label, cities, once in CHAINS:
        if once and label in old["chains"]:
            print("== %s: already checked once, skipping" % label)
            continue
        print("== %s" % label)
        try:
            stores, seen = find_stores(download(scraper, STORE_T), cities)
            if not stores:
                print("   no branch found in", cities, "| cities seen:", sorted(seen)[:40])
                status[label] = "no branch found"
                continue
            print("   branches:", stores)
            regex = r"PriceFull\d+-0*(%s)-" % "|".join(stores)
            items = read_prices(download(scraper, PRICE_T, regex), stores)
            if not items:
                status[label] = "no prices downloaded (blocked?)"
                print("   no prices downloaded")
                continue
            new_items[label] = items
            old["chains"][label] = {"branches": sorted(set(stores.values())), "date": TODAY, "count": len(items)}
            status[label] = "ok %d" % len(items)
        except Exception as e:
            status[label] = "error: %s" % e
            print("   ERROR", e)

    # history: one line for each price that changed
    first = not os.path.exists(HISTORY)
    with open(HISTORY, "a", newline="", encoding="utf-8") as h:
        w = csv.writer(h)
        if first:
            w.writerow(["date", "store", "code", "name", "price"])
        for label, items in new_items.items():
            prev = old["items"].get(label, {})
            for code, row in items.items():
                if code not in prev or prev[code][1] != row[1]:
                    w.writerow([TODAY, label, code, row[0], row[1]])

    for label, items in new_items.items():
        old["items"][label] = items
    old["updated"] = TODAY
    old["status"] = status
    json.dump(old, open(LATEST, "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    print("STATUS", json.dumps(status, ensure_ascii=False))
    if not new_items:
        sys.exit(1)


if __name__ == "__main__":
    main()
