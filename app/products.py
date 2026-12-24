"""Packaged products from Open Food Facts, stored locally in data/products.db.

    python -m app.products update                     download the export and import it
    python -m app.products import FILE.csv.gz         import a file you downloaded yourself
    python -m app.products watch                      update now if needed, then regularly (used by Docker)

PRODUCT_COUNTRIES  all (default), off, or tags such as "germany,austria"
PRODUCT_DAYS       refresh after this many days (default 30, 0 = never by itself)
"""
import gzip
import json
import os
import re
import shutil
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path

URL = "https://static.openfoodfacts.org/data/en.openfoodfacts.org.products.csv.gz"
CREDIT = {
    "text": "Packaged products: Open Food Facts, https://openfoodfacts.org, entered by volunteers",
    "license": "Open Database License",
    "license_url": "https://opendatacommons.org/licenses/odbl/1-0/",
    "changes": "Reduced to names, amounts and the nutrients shown here.",
}
# Our field -> (column in the export, factor to our unit). The export uses grams for everything but energy.
NUTRIENTS = {
    "kcal": ("energy-kcal_100g", 1), "kj": ("energy-kj_100g", 1), "protein": ("proteins_100g", 1), "fat": ("fat_100g", 1),
    "saturated_fat": ("saturated-fat_100g", 1), "carbs": ("carbohydrates_100g", 1), "sugar": ("sugars_100g", 1),
    "fiber": ("fiber_100g", 1), "salt": ("salt_100g", 1), "vitamin_c": ("vitamin-c_100g", 1000),
    "potassium": ("potassium_100g", 1000), "calcium": ("calcium_100g", 1000), "magnesium": ("magnesium_100g", 1000),
    "iron": ("iron_100g", 1000), "zinc": ("zinc_100g", 1000),
}
UNITS = {**dict.fromkeys(NUTRIENTS, "g"), "kcal": "kcal", "kj": "kJ",
         **dict.fromkeys(("vitamin_c", "potassium", "calcium", "magnesium", "iron", "zinc"), "mg")}
FIELDS = list(NUTRIENTS)
REQUIRED = ("kcal", "protein", "fat", "carbs")  # without these a product can't be counted
COLUMNS = ["code", "name", "brand", "pack", "unit", "serving", *FIELDS]


def folder():
    return Path(os.environ.get("PRODUCTS_DIR") or Path(os.environ.get("FOODS_DB", "data/foods.db")).parent)


# --- Reading the export ---

def number(text, low=0, high=1e6):
    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    return value if low <= value <= high else None  # also drops nan


def amount(text):
    """'6 x 1,5 l' -> (9000, 'ml'); '500 g' -> (500, 'g'); unknown -> (None, 'g')."""
    match = re.search(r"(?:(\d+)\s*[x×*]\s*)?(\d+(?:[.,]\d+)?)\s*(kg|mg|g|gr|ml|cl|dl|l|liter|litre)\b", (text or "").lower())
    if not match:
        return None, "g"
    count, value, unit = match.groups()
    factor = {"kg": 1000, "mg": 0.001, "g": 1, "gr": 1, "ml": 1, "cl": 10, "dl": 100}.get(unit, 1000)
    total = round(int(count or 1) * float(value.replace(",", ".")) * factor, 2)
    return (total if 0 < total <= 50000 else None), ("g" if unit in ("kg", "mg", "g", "gr") else "ml")


def barcode(text):
    """Digits as a number, so 0-padded EAN-8 and UPC codes are the same product. None if it can't be one."""
    digits = re.sub(r"[\s-]", "", text or "")
    return int(digits) if re.fullmatch(r"\d{6,14}", digits) and int(digits) else None


def check_digit_ok(text):
    digits = re.sub(r"[\s-]", "", text)
    if len(digits) not in (8, 12, 13, 14):
        return False
    total = sum(int(d) * (3 if k % 2 else 1) for k, d in enumerate(reversed(digits)))
    return total % 10 == 0


def clean_text(text, limit):
    return " ".join((text or "").split())[:limit]


def read_row(get):
    """One line of the export as a tuple in COLUMNS order, or None if it is of no use."""
    code, name = barcode(get("code")), clean_text(get("product_name") or get("generic_name"), 150)
    if not code or not name:
        return None
    values = {}
    for field, (column, factor) in NUTRIENTS.items():
        value = number(get(column), high=4000 if field == "kj" else 1000 if field == "kcal" else 100)
        values[field] = None if value is None else round(value * factor, 3)
    if values["kj"] is None and values["kcal"] is None:
        values["kj"] = number(get("energy_100g"), high=4000)
    if values["kcal"] is None and values["kj"] is not None:
        values["kcal"] = round(values["kj"] / 4.184, 1)
    elif values["kj"] is None and values["kcal"] is not None:
        values["kj"] = round(values["kcal"] * 4.184, 1)
    if values["salt"] is None and number(get("sodium_100g"), high=40) is not None:
        values["salt"] = round(number(get("sodium_100g")) * 2.5, 3)
    pack, unit = amount(get("quantity"))
    pack = pack or number(get("product_quantity"), 0.1, 50000)
    return (code, name, clean_text((get("brands") or "").split(",")[0], 60), pack, unit,
            number(get("serving_quantity"), 0.1, 5000), *values.values())


def import_file(path, target=None, countries=None, log=print):
    """Import into a new file and swap it in at the end. If anything fails, the old data stays."""
    target = Path(target or folder() / "products.db")
    countries = countries if countries is not None else wanted_countries()
    first = "en:" + os.environ.get("PRODUCT_COUNTRY_FIRST", "germany").strip().lower().removeprefix("en:")
    new = target.with_suffix(".new")
    new.unlink(missing_ok=True)
    opener = gzip.open if str(path).endswith((".gz", ".part")) else open
    started, seen, kept = time.time(), 0, 0
    try:
        with closing(sqlite3.connect(new)) as db, opener(path, "rt", encoding="utf-8", errors="replace", newline="\n") as file:
            db.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; PRAGMA cache_size=-100000;")
            db.execute(f"CREATE TABLE raw ({', '.join(COLUMNS)}, rank)")
            header = {name: k for k, name in enumerate(file.readline().rstrip("\n").split("\t"))}
            lacking = {"code", "product_name", "countries_tags", *(c for f in REQUIRED for c in NUTRIENTS[f][:1])} - set(header)
            if lacking:
                raise ValueError(f"The export has changed, columns are missing: {', '.join(sorted(lacking))}")

            def rows():
                nonlocal seen, kept
                for line in file:
                    seen += 1
                    if seen % 500_000 == 0:
                        log(f"  {seen:,} lines read, {kept:,} products kept")
                    cells = line.rstrip("\n").split("\t")
                    if len(cells) != len(header):
                        continue
                    tags = cells[header["countries_tags"]].split(",")
                    if countries and not countries.intersection(tags):
                        continue
                    row = read_row(lambda column: cells[header[column]] if column in header else None)
                    if row:
                        kept += 1
                        scans = number(cells[header["unique_scans_n"]]) if "unique_scans_n" in header else 0
                        yield (*row, (1e9 if first in tags else 0) + (scans or 0))

            db.executemany(f"INSERT INTO raw VALUES ({','.join('?' * (len(COLUMNS) + 1))})", rows())
            if not kept:
                raise ValueError("No products found. Is PRODUCT_COUNTRIES spelled correctly?")
            log(f"  Sorting and indexing {kept:,} products")
            # The id is the order in search results: your country first, then the most scanned.
            db.execute(f"CREATE TABLE products (id INTEGER PRIMARY KEY, {', '.join(COLUMNS)})")
            db.execute(f"INSERT INTO products ({', '.join(COLUMNS)}) SELECT {', '.join(COLUMNS)} FROM raw ORDER BY rank DESC")
            db.execute("DROP TABLE raw")
            db.execute("DELETE FROM products WHERE id NOT IN (SELECT MIN(id) FROM products GROUP BY code)")
            db.execute("CREATE UNIQUE INDEX by_code ON products (code)")
            db.execute("CREATE VIRTUAL TABLE words USING fts5(text, content='', detail=none, tokenize='unicode61 remove_diacritics 2')")
            db.execute("INSERT INTO words (rowid, text) SELECT id, name || ' ' || brand FROM products")
            count = db.execute("SELECT COUNT(*) FROM products").fetchone()[0]
            db.execute("CREATE TABLE info (imported_at INTEGER, products INTEGER, countries TEXT)")
            db.execute("INSERT INTO info VALUES (?,?,?)", (int(time.time()), count, ",".join(sorted(countries)) or "all"))
            db.commit()
            db.execute("VACUUM")
        old = info(target)
        if old and old["countries"] == (",".join(sorted(countries)) or "all") and count < old["products"] / 2:
            raise ValueError(f"Only {count:,} products instead of {old['products']:,}. Keeping the old data.")
        os.replace(new, target)
    except BaseException:
        new.unlink(missing_ok=True)
        raise
    log(f"Imported {count:,} products in {time.time() - started:.0f} s ({target.stat().st_size / 1e6:.0f} MB)")
    return count


# --- Keeping it up to date ---

def wanted_countries():
    """Empty set = all countries, None = switched off."""
    text = os.environ.get("PRODUCT_COUNTRIES", "").strip().lower() or "all"
    if text == "off":
        return None
    return set() if text == "all" else {"en:" + c.strip().removeprefix("en:").replace(" ", "-") for c in text.split(",") if c.strip()}


def info(path=None):
    path = Path(path or folder() / "products.db")
    if not path.is_file():
        return None
    try:
        with closing(connect(path)) as db:
            return dict(db.execute("SELECT * FROM info").fetchone())
    except (sqlite3.Error, TypeError):
        return None


def connect(path):
    db = sqlite3.connect(f"file:{Path(path).resolve()}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def download(url=URL, log=print):
    """Continue a broken download instead of starting over."""
    part = folder() / "products.csv.gz.part"
    if part.exists() and time.time() - part.stat().st_mtime > 12 * 3600:
        part.unlink()  # a new export has replaced it since
    for attempt in range(8):
        have = part.stat().st_size if part.exists() else 0
        request = urllib.request.Request(url, headers={"User-Agent": "local-foodscan (self-hosted, monthly import)",
                                                       **({"Range": f"bytes={have}-"} if have else {})})
        try:
            with urllib.request.urlopen(request, timeout=60) as response, open(part, "ab" if response.status == 206 else "wb") as out:
                size = int(response.headers.get("Content-Length") or 0) + (have if response.status == 206 else 0)
                log(f"Downloading {size / 1e6:.0f} MB from Open Food Facts" + (f", {have / 1e6:.0f} MB already here" if have else ""))
                if shutil.disk_usage(part.parent).free < 3 * max(size, 1):
                    raise OSError("Not enough free disk space")
                shutil.copyfileobj(response, out, 1 << 20)
            if not size or part.stat().st_size == size:
                return part
            log("Download incomplete, continuing")
        except urllib.error.HTTPError as error:
            if error.code != 416:
                raise
            part.unlink(missing_ok=True)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
            log(f"Download interrupted: {error}")
        time.sleep(min(300, 5 * 2 ** attempt))
    raise OSError("The download failed several times")


def update(log=print):
    part = download(log=log)
    try:
        return import_file(part, log=log)
    finally:
        part.unlink(missing_ok=True)


def due(days):
    current, countries = info(), wanted_countries()
    if countries is None:
        return False
    if not current or current["countries"] != (",".join(sorted(countries)) or "all"):
        return True
    return days > 0 and time.time() - current["imported_at"] > days * 86400


def watch():
    log = lambda text: print(text, flush=True)
    if wanted_countries() is None:
        return log("Packaged products are switched off (PRODUCT_COUNTRIES=off)")
    days = number(os.environ.get("PRODUCT_DAYS") or "30", 0, 3650)
    days = 30 if days is None else days
    while True:
        wait = 6 * 3600
        if due(days):
            try:
                update(log)
            except Exception as error:
                log(f"Update failed, the old data stays: {error}")
                wait = 3 * 3600
        time.sleep(wait)


# --- Using it ---

class Products:
    """Your own entries and copies come from meals.db, everything else from products.db."""

    def __init__(self, meals):
        self.meals = meals
        with closing(meals.connect()) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS my_products (
                code INTEGER PRIMARY KEY, data TEXT NOT NULL,
                edited INTEGER NOT NULL)  -- 1 = entered or corrected by you, 0 = copy, in case it disappears from the export
                """)
            db.commit()

    def get(self, code):
        number_ = barcode(code.removeprefix("ean:"))
        if not number_:
            return None
        with closing(self.meals.connect()) as db:
            own = db.execute("SELECT data, edited FROM my_products WHERE code = ?", (number_,)).fetchone()
        if own and own["edited"]:
            return self.finish(json.loads(own["data"]), "you")
        path = folder() / "products.db"
        if path.is_file():
            with closing(connect(path)) as db:
                row = db.execute("SELECT * FROM products WHERE code = ?", (number_,)).fetchone()
            if row:
                return self.finish(self.as_dict(row), "openfoodfacts")
        return self.finish(json.loads(own["data"]), "openfoodfacts") if own else None

    def search(self, query, limit=10):
        path = folder() / "products.db"
        words = re.findall(r"[^\W_]+", query.lower())[:8]
        if not words:
            return []
        with closing(self.meals.connect()) as db:
            own = [json.loads(r["data"]) for r in db.execute("SELECT data FROM my_products WHERE edited = 1")]
        mine = [p for p in own if all(w in f"{p['name']} {p['brand']}".lower() for w in words)]
        found = [self.finish(p, "you") for p in mine[:limit]]
        if path.is_file():
            # "kaese" also finds "Käse", which is stored without its dots
            terms = [" OR ".join(f'"{v}"*' for v in {w, re.sub("([aou])e", r"\1", w)}) for w in words]
            with closing(connect(path)) as db:
                rows = db.execute("SELECT p.* FROM (SELECT rowid AS id FROM words WHERE words MATCH ? ORDER BY rowid LIMIT ?) w "
                                  "JOIN products p ON p.id = w.id ORDER BY p.id",
                                  (" AND ".join(f"({t})" for t in terms), limit + len(mine))).fetchall()
            known = {p["code"] for p in found}
            found += [p for p in (self.finish(self.as_dict(r), "openfoodfacts") for r in rows) if p["code"] not in known]
        return found[:limit]

    def save(self, product, edited=True):
        """Store your label, or a copy of a product that a meal or the pantry uses."""
        data = {k: product[k] for k in ("name", "brand", "pack", "unit", "serving", "values")} | {"number": barcode(product["code"].removeprefix("ean:"))}
        with closing(self.meals.connect()) as db, db:
            db.execute("INSERT INTO my_products VALUES (?,?,?) ON CONFLICT (code) DO UPDATE SET data = excluded.data, edited = excluded.edited"
                       + ("" if edited else " WHERE edited = 0"), (data["number"], json.dumps(data, ensure_ascii=False), int(edited)))

    @staticmethod
    def as_dict(row):
        return {"number": row["code"], "name": row["name"], "brand": row["brand"], "pack": row["pack"], "unit": row["unit"],
                "serving": row["serving"], "values": {f: row[f] for f in FIELDS}}

    @staticmethod
    def finish(product, source):
        digits = str(product["number"])
        title = product["name"] if not product["brand"] or product["brand"].lower() in product["name"].lower() else f"{product['name']}, {product['brand']}"
        return {**{k: v for k, v in product.items() if k != "number"}, "code": f"ean:{digits.zfill(8 if len(digits) <= 8 else 13)}", "title": title, "source": source,
                "missing": [f for f in REQUIRED if product["values"].get(f) is None], "warnings": warnings(product["values"])}


def warnings(v):
    """Volunteers make typos. Say so if the numbers contradict each other."""
    found, known = [], lambda *names: all(v.get(n) is not None for n in names)
    if known("protein", "fat", "carbs"):
        if v["protein"] + v["fat"] + v["carbs"] > 105:
            found.append("Protein, fat and carbs add up to more than 100 g.")
        elif known("kcal"):
            expected = 4 * v["protein"] + 9 * v["fat"] + 4 * v["carbs"] + 2 * (v.get("fiber") or 0)
            # Alcohol and sweeteners explain small gaps, so only large ones count.
            if abs(expected - v["kcal"]) > max(40, 0.3 * max(expected, v["kcal"])):
                found.append(f"The energy doesn't fit the other values, which suggest about {expected:.0f} kcal.")
    if known("sugar", "carbs") and v["sugar"] > v["carbs"] + 0.5:
        found.append("There is more sugar than carbs.")
    if known("saturated_fat", "fat") and v["saturated_fat"] > v["fat"] + 0.5:
        found.append("There is more saturated fat than fat.")
    return found


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "watch":
        watch()
    elif command == "update":
        if wanted_countries() is None:
            raise SystemExit("PRODUCT_COUNTRIES is off")
        update()
    elif command == "import" and len(sys.argv) == 3:
        import_file(sys.argv[2], countries=wanted_countries() or set())
    else:
        raise SystemExit(__doc__)
