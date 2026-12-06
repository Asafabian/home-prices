# Nightly price robot for "חשבונות הבית".
# Pulls the official price files (Israeli price-transparency law) for a few
# branches only, keeps one small JSON for the app and a history of changes.
import asyncio, csv, datetime, glob, gzip, io, json, os, re, shutil, sys, tempfile, zipfile
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

from il_supermarket_scarper.scrappers_factory import ScraperFactory
from il_supermarket_scarper.utils import FileTypesFilters
from il_supermarket_scarper.utils.file_output import DiskFileOutput

TODAY = datetime.datetime.now(ZoneInfo("Asia/Jerusalem")).strftime("%Y-%m-%d")
OUT = "data"
LATEST = os.path.join(OUT, "latest.json")
LATEST_JS = os.path.join(OUT, "latest.js")  # same data as a script, for apps that cannot fetch JSON
HISTORY = os.path.join(OUT, "history.csv")
MIN_ITEMS = 1000  # fewer than this means a broken/partial file: keep the old data

# scraper name, name in the app, store id, branch name, run only once?
BRANCHES = [
    ("SHUFERSAL", "שופרסל שלי", 3, "שופרסל שלי גבעתיים - סירקין 17", False),
    ("RAMI_LEVY", "רמי לוי בשכונה", 713, "רמי לוי בשכונה - בן גוריון 182 גבעתיים", False),
    ("TIV_TAAM", "טיב טעם", 68, "טיב טעם - סירקין 13 גבעתיים", False),
    ("DOR_ALON", "am:pm כצנלסון", 531, "am:pm - כצנלסון 129 גבעתיים", False),
    ("OSHER_AD", "אושר עד, בני ברק", 11, "אושר עד - הקישון 11 בני ברק", True),
]


async def download_price_full(scraper, store_id, work):
    """Download the latest PriceFull file of one branch into `work`."""
    # files go to work/files; the library keeps its "already downloaded" status in
    # the parent folder (work), so every run starts clean
    out = os.path.join(work, "files")
    engine = ScraperFactory.get(scraper)(file_output=DiskFileOutput(storage_path=out))
    async for _ in engine.scrape(files_types=[FileTypesFilters.PRICE_FULL_FILE.name],
                                 store_id=store_id, limit=1):
        pass
    files = [f for f in glob.glob(os.path.join(work, "**", "*"), recursive=True)
             if os.path.isfile(f) and "pricefull" in os.path.basename(f).lower()]
    print("   downloaded:", [os.path.basename(f) for f in files])
    return files


def read_xml(path):
    data = open(path, "rb").read()
    if data[:2] == b"\x1f\x8b":
        data = gzip.decompress(data)
    elif data[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            data = z.read(z.namelist()[0])
    try:
        return ET.fromstring(data)
    except ET.ParseError:
        for enc in ("utf-16", "utf-8-sig", "cp1255"):
            try:
                text = re.sub(r"^\s*<\?xml[^>]*\?>", "", data.decode(enc))
                return ET.fromstring(text)
            except Exception:
                pass
        raise


def num(x):
    try:
        return round(float(x), 2)
    except Exception:
        return None


def read_prices(path, branch):
    """PriceFull file -> {code: [name, price, weighted, unitPrice, qty, branch]}"""
    items = {}
    for el in read_xml(path).iter():
        if el.tag.lower() not in ("item", "product"):
            continue
        d = {c.tag.lower(): (c.text or "").strip() for c in el}
        code, price = d.get("itemcode"), num(d.get("itemprice"))
        if not code or not price:
            continue
        name = d.get("itemname") or d.get("itemnm") or d.get("manufactureritemdescription") or ""
        weighted = d.get("bisweighted", "0").lower() in ("1", "true")
        qty = (d.get("quantity", "") + " " + d.get("unitqty", "")).strip()
        items[code] = [name, price, 1 if weighted else 0, num(d.get("unitofmeasureprice")), qty, branch]
    return items


def fetch(scraper, store_id, branch):
    work = tempfile.mkdtemp()
    try:
        files = asyncio.run(download_price_full(scraper, store_id, work))
        if not files:
            raise RuntimeError("no PriceFull file downloaded")
        return read_prices(max(files), branch)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main():
    os.makedirs(OUT, exist_ok=True)
    old = {"chains": {}, "items": {}}
    if os.path.exists(LATEST):
        old = json.load(open(LATEST, encoding="utf-8"))
        old.setdefault("chains", {})
        old.setdefault("items", {})
    only = set(sys.argv[1:])  # optional: run only some scrapers (for testing)
    new_items, status = {}, {}
    for scraper, label, store_id, branch, once in BRANCHES:
        if only and scraper not in only:
            continue
        if once and label in old["items"]:
            print("== %s: already checked once, skipping" % label)
            status[label] = "checked once on %s" % old["chains"].get(label, {}).get("date", "?")
            continue
        print("== %s (store %s)" % (label, store_id), flush=True)
        try:
            items = fetch(scraper, store_id, branch)
            print("   %d items" % len(items))
            if len(items) < MIN_ITEMS:
                raise RuntimeError("only %d items" % len(items))
            new_items[label] = items
            old["chains"][label] = {"branches": [branch], "date": TODAY, "count": len(items)}
            status[label] = "ok %d" % len(items)
        except Exception as e:  # one chain failing must not stop the others
            status[label] = "error: %s (kept previous data)" % e
            print("   ERROR", e, flush=True)

    # history: one line for each price that changed
    first = not os.path.exists(HISTORY) or os.path.getsize(HISTORY) == 0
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
    result = {"updated": TODAY, "status": status, "chains": old["chains"], "items": old["items"]}
    text = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    with open(LATEST, "w", encoding="utf-8") as f:
        f.write(text)
    with open(LATEST_JS, "w", encoding="utf-8") as f:
        f.write("window.NEST_PRICES = " + text + ";")
    print("STATUS", json.dumps(status, ensure_ascii=False))
    if not new_items and not only:
        sys.exit(1)


if __name__ == "__main__":
    main()
