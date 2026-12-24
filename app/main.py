import asyncio
import io
import logging
import os
import re
import sqlite3
import uuid
from contextlib import asynccontextmanager, closing
from datetime import date, datetime
from pathlib import Path
from typing import Annotated, Literal

import zxingcpp
from fastapi import FastAPI, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from PIL import Image
from pydantic import BaseModel, Field

from .analyze import AnalyzeError, Model, analyze, prepare_photo
from .meals import Meals
from .products import CREDIT, REQUIRED, UNITS, Products, barcode, check_digit_ok
from .products import info as products_info
from .products import wanted_countries
from .search import FoodIndex

MAX_UPLOAD = 20 * 1024 * 1024
MAX_JOBS = 30
log = logging.getLogger("uvicorn.error")

CITATION = {
    "text": "Max Rubner-Institut (2025): Bundeslebensmittelschlüssel (BLS), Version 4.0 — "
            "Deutsche Nährstoffdatenbank. Karlsruhe. DOI: 10.25826/Data20251217-134202-0",
    "license": "CC BY 4.0",
    "license_url": "https://creativecommons.org/licenses/by/4.0/",
    "changes": "Converted to SQLite. Trace and below-limit values count as 0 in totals.",
}
# What the app shows: BLS id -> (field, daily reference). References: Regulation (EU)
# No 1169/2011, Annex XIII; fiber: DGE, at least 30 g a day.
SHOWN = {
    "ENERCC": ("kcal", 2000), "ENERCJ": ("kj", 8400), "PROT625": ("protein", 50), "FAT": ("fat", 70),
    "FASAT": ("saturated_fat", 20), "CHO": ("carbs", 260), "SUGAR": ("sugar", 90), "FIBT": ("fiber", 30),
    "NACL": ("salt", 6), "VITC": ("vitamin_c", 80), "K": ("potassium", 2000), "CA": ("calcium", 800),
    "MG": ("magnesium", 375), "FE": ("iron", 14), "ZN": ("zinc", 10),
}


def connect():
    path = os.path.abspath(os.environ.get("FOODS_DB", "data/foods.db"))
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


@asynccontextmanager
async def lifespan(app):
    with closing(connect()) as db:
        app.state.index = FoodIndex(tuple(r) for r in db.execute("SELECT code, name_de, name_en FROM foods"))
        app.state.energy = {code: kcal or 0 for code, kcal in db.execute(
            "SELECT code, value FROM food_values WHERE nutrient = 'ENERCC'")}
    app.state.model = Model()
    app.state.meals = Meals()
    app.state.products = Products(app.state.meals)
    app.state.jobs = {}      # analyses, in memory only until a meal is saved
    app.state.photos = {}    # the reduced photo of each of these analyses
    app.state.tasks = set()
    app.state.turn = asyncio.Lock()  # the model server has one slot, so one photo at a time
    yield
    for task in app.state.tasks:
        task.cancel()
    await app.state.model.http.aclose()


app = FastAPI(title="Food scanner API", version="0.7.0", lifespan=lifespan)


def values(db, code, nutrients=None):
    rows = db.execute(
        "SELECT v.nutrient, v.value, v.status, v.origin, n.unit, n.name_de FROM food_values v "
        "JOIN nutrients n ON n.id = v.nutrient WHERE v.code = ? ORDER BY n.pos", (code,))
    return [dict(r) for r in rows if nutrients is None or r["nutrient"] in nutrients]


@app.get("/", include_in_schema=False)
def page():
    return FileResponse(Path(__file__).parent / "index.html", headers={"Cache-Control": "no-cache"})


async def run_job(job, photo, note):
    def stage(name):
        job["stage"] = name
    try:
        async with app.state.turn:
            stage("starting")
            photo = app.state.photos[job["id"]] = await asyncio.to_thread(prepare_photo, photo)
            job["result"] = await analyze(app.state.model, app.state.index, app.state.energy.__getitem__,
                                          photo, note, stage, [p for p in app.state.meals.pantry() if p["left"]][:25])
            job["status"] = "done"
    except AnalyzeError as error:
        job.update(status="error", error=str(error))
    except Exception:
        log.exception("Analysis failed")
        job.update(status="error", error="Something went wrong. The server log has the details.")


@app.post("/analyses", status_code=202)
async def start_analysis(photo: UploadFile, note: str = Form("", max_length=500)):
    """Start a photo analysis. Then ask GET /analyses/{id} until `status` is done or error."""
    data = await photo.read(MAX_UPLOAD + 1)
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, "The photo is larger than 20 MB")
    jobs = app.state.jobs
    if sum(j["status"] == "running" for j in jobs.values()) >= 5:
        raise HTTPException(429, "Too many photos are waiting. Try again in a minute.")
    for old in [k for k, j in jobs.items() if j["status"] != "running"][:max(0, len(jobs) - MAX_JOBS + 1)]:
        del jobs[old]
        app.state.photos.pop(old, None)
    job = {"id": uuid.uuid4().hex, "status": "running", "stage": "queued", "note": note.strip(), "result": None, "error": None}
    jobs[job["id"]] = job
    task = asyncio.create_task(run_job(job, data, note.strip()))
    app.state.tasks.add(task)
    task.add_done_callback(app.state.tasks.discard)
    return job


@app.get("/analyses/{job_id}")
async def analysis(job_id: str):
    job = app.state.jobs.get(job_id)
    if not job:
        raise HTTPException(404, "Unknown analysis. The server may have restarted.")
    return job


@app.get("/foods/search")
def search(q: str = Query(min_length=1, max_length=100), limit: int = Query(20, ge=1, le=50), raw: bool = False):
    """Search German and English names together. The photo analysis uses the same index."""
    results = app.state.index.search(q, limit)
    if raw:  # for the pantry: food as bought, unless the search says otherwise
        first = app.state.index.search(q + " roh", limit)
        first = [f for f in first if f["match"] == "match" and {"roh", "raw"} & set(re.findall(r"[a-z]+", f["name_de"].lower() + " " + f["name_en"].lower()))]
        codes = {f["code"] for f in first}
        # An exact default such as butter or oats has no "raw" entry: keep it on top.
        top = results[:1] if results and not any(f["code"][:4] == results[0]["code"][:4] for f in first) else []
        results = (top + first + [f for f in results if f["code"] not in codes and f not in top])[:limit]
    with closing(connect()) as db:
        for food in results:
            food["per_100g"] = {SHOWN[v["nutrient"]][0]: v["value"] for v in
                                values(db, food["code"], {"ENERCC", "PROT625", "CHO", "FAT"})}
    return {"query": q, "results": results}


@app.get("/foods/{code}")
def food(code: str):
    """All 138 values, and the same food in other forms (raw, boiled, grilled)."""
    with closing(connect()) as db:
        row = db.execute("SELECT * FROM foods WHERE code = ?", (code,)).fetchone()
        if not row:
            raise HTTPException(404, "Unknown food code")
        variants = db.execute("SELECT code, name_de, name_en FROM foods WHERE substr(code, 1, 4) = ? "
                              "AND code != ? ORDER BY code", (code[:4], code)).fetchall()
        return {**dict(row), "values": values(db, code), "variants": [dict(v) for v in variants]}


class Item(BaseModel):
    code: str = Field(max_length=24)  # BLS code, or "ean:" and a barcode
    grams: float = Field(ge=0, le=10000, allow_inf_nan=False)


class Meal(BaseModel):
    items: list[Item] = Field(min_length=1, max_length=50)


def food_names(db, code):
    if code.startswith("ean:"):
        product = app.state.products.get(code)
        return product and (product["title"], product["title"])
    row = db.execute("SELECT name_de, name_en FROM foods WHERE code = ?", (code,)).fetchone()
    return row and tuple(row)


def shown_values(db, code):
    """(field, value per 100 g, unit) from the BLS or from a product label."""
    if code.startswith("ean:"):
        product = app.state.products.get(code)
        return [(field, product["values"].get(field), UNITS[field]) for field, _ in SHOWN.values()]
    return [(SHOWN[v["nutrient"]][0], v["value"], v["unit"]) for v in values(db, code, SHOWN)]


def energy_of(code):
    if code.startswith("ean:"):
        product = app.state.products.get(code)
        return (product and product["values"].get("kcal")) or 0
    return app.state.energy.get(code, 0)


def keep_products(codes):
    """A product may vanish from the next export. Meals and the pantry keep a copy."""
    for code in {c for c in codes if c.startswith("ean:")}:
        app.state.products.save(app.state.products.get(code), edited=False)


@app.post("/meals/calculate")
def calculate(meal: Meal):
    """Plain arithmetic, no AI. `missing_for` lists foods without data, so a total can be marked incomplete."""
    totals = {f: {"amount": 0.0, "unit": "", "reference": ref, "missing_for": []} for f, ref in SHOWN.values()}
    items = []
    with closing(connect()) as db:
        for item in meal.items:
            names = food_names(db, item.code)
            if not names:
                raise HTTPException(422, f"Unknown food code: {item.code}")
            kcal = 0.0
            for field, value, unit in shown_values(db, item.code):
                total = totals[field]
                total["unit"] = unit
                if value is None:
                    if item.code not in total["missing_for"]:
                        total["missing_for"].append(item.code)
                    continue
                amount = value * item.grams / 100
                total["amount"] += amount
                if field == "kcal":
                    kcal = amount
            items.append({"code": item.code, "grams": item.grams, "name_de": names[0], "name_en": names[1], "kcal": round(kcal, 1)})
    for total in totals.values():
        total["percent"] = round(total["amount"] / total["reference"] * 100)
        total["amount"] = round(total["amount"], 2)
    return {"items": items, "totals": totals}


RETAIL = [zxingcpp.BarcodeFormat.EAN13, zxingcpp.BarcodeFormat.EAN8, zxingcpp.BarcodeFormat.UPCA, zxingcpp.BarcodeFormat.UPCE]


def read_barcode(data):
    try:
        image = Image.open(io.BytesIO(data))
        if image.width * image.height > 60_000_000:
            raise HTTPException(413, "The picture is too large")
        image = image.convert("L")
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as error:
        raise HTTPException(422, "This picture can't be read") from error
    image.thumbnail((3000, 3000))
    # Enlarging helps with small codes. Sharpening doesn't: it turned blurry codes into wrong numbers.
    for factor in (1, 2) if max(image.size) <= 2000 else (1,):
        picture = image.resize((image.width * 2, image.height * 2), Image.Resampling.BICUBIC) if factor == 2 else image
        for result in zxingcpp.read_barcodes(picture, formats=RETAIL):
            if result.valid and barcode(result.text):
                return result.text
    return None


@app.post("/barcode")
async def find_barcode(request: Request):
    """The body is one camera picture. Nothing is stored."""
    data = b""
    async for chunk in request.stream():
        data += chunk
        if len(data) > MAX_UPLOAD:
            raise HTTPException(413, "The picture is larger than 20 MB")
    return {"barcode": await asyncio.to_thread(read_barcode, data)}


@app.get("/products/search")
def search_products(q: str = Query(min_length=1, max_length=100), limit: int = Query(10, ge=1, le=50)):
    return {"query": q, "results": app.state.products.search(q, limit)}


@app.get("/products/{code}")
def get_product(code: str):
    digits = code.removeprefix("ean:")
    if not barcode(digits):
        raise HTTPException(422, "A barcode has 8 to 14 digits")
    product = app.state.products.get(digits)
    if product:
        return product
    if not check_digit_ok(digits):
        raise HTTPException(422, "This barcode has a typo: its last digit doesn't fit the others")
    raise HTTPException(404, "This product is not in the database")


class Label(BaseModel):
    """What is printed on the pack, per 100 g or 100 ml."""
    code: str = Field(max_length=24)
    name: str = Field(min_length=1, max_length=150)
    brand: str = Field("", max_length=60)
    unit: Literal["g", "ml"] = "g"
    pack: float | None = Field(None, gt=0, le=50000, allow_inf_nan=False)
    serving: float | None = Field(None, gt=0, le=5000, allow_inf_nan=False)
    values: dict[str, Annotated[float, Field(ge=0, le=5000, allow_inf_nan=False)] | None]


@app.post("/products", status_code=201)
def save_label(label: Label):
    """Enter a missing product or correct one. Your version then always wins."""
    code = barcode(label.code.removeprefix("ean:"))
    if not code or not label.name.strip():
        raise HTTPException(422, "Please enter a barcode and a name")
    if set(label.values) - set(UNITS):
        raise HTTPException(422, "Unknown nutrient")
    if any(label.values.get(f) is None for f in REQUIRED):
        raise HTTPException(422, "Please enter energy, fat, carbs and protein")
    entered = {f: label.values.get(f) for f in UNITS}
    if entered["kcal"] > 1000 or any(v is not None and v > 100 for f, v in entered.items() if UNITS[f] == "g"):
        raise HTTPException(422, "A value is too high for 100 g. Please check the label.")
    entered["kj"] = round(entered["kcal"] * 4.184, 1)
    app.state.products.save({**label.model_dump(), "name": " ".join(label.name.split()), "brand": " ".join(label.brand.split()), "values": entered})
    return app.state.products.get(label.code)


class FoodRef(BaseModel):
    code: str = Field(max_length=24)
    name_de: str = Field(max_length=300)
    name_en: str = Field(max_length=300)


class SavedItem(Item):
    name: str = Field(max_length=300)
    weight_source: Literal["photo", "note", "you", "usual", "pantry"] = "you"
    pieces: float = Field(0, ge=0, le=1000, allow_inf_nan=False)
    piece_grams: float = Field(0, ge=0, le=10000, allow_inf_nan=False)
    options: list[FoodRef] = Field([], max_length=20)
    pantry_id: int | None = None
    unit: Literal["g", "ml"] = "g"
    point: list[Annotated[float, Field(ge=0, le=1)]] | None = Field(None, min_length=2, max_length=2)  # on the photo


class MealEdit(BaseModel):
    eaten_at: datetime  # the phone's local time
    items: list[SavedItem] = Field(min_length=1, max_length=50)


class NewMeal(MealEdit):
    analysis_id: str | None = Field(None, max_length=64)


def meal_values(meal):
    if meal.eaten_at.tzinfo:
        raise HTTPException(422, "eaten_at must be local time without a time zone")
    totals = calculate(Meal(items=[Item(code=i.code, grams=i.grams) for i in meal.items]))["totals"]
    keep_products(i.code for i in meal.items)
    return meal.eaten_at.strftime("%Y-%m-%dT%H:%M"), [i.model_dump() for i in meal.items], totals


@app.post("/meals", status_code=201)
def save_meal(meal: NewMeal):
    """Save a confirmed meal, with the photo and the model's first guess if the analysis is still known."""
    eaten_at, items, totals = meal_values(meal)
    job = app.state.jobs.get(meal.analysis_id) or {}
    photo = app.state.photos.get(meal.analysis_id)
    meal_id = app.state.meals.add(eaten_at, items, totals, job.get("result"), job.get("note", ""), photo)
    return {"id": meal_id, "has_photo": bool(photo)}


@app.put("/meals/{meal_id}")
def edit_meal(meal_id: str, meal: MealEdit):
    if not app.state.meals.update(meal_id, *meal_values(meal)):
        raise HTTPException(404, "Unknown meal")
    return {"id": meal_id}


@app.delete("/meals/{meal_id}")
def delete_meal(meal_id: str):
    """Deletes the meal and its photo for good."""
    if not app.state.meals.delete(meal_id):
        raise HTTPException(404, "Unknown meal")
    return {"id": meal_id}


def add_up(parts):
    """Sum stored totals and work out the share of the daily reference."""
    totals = {f: {"amount": 0.0, "unit": "", "reference": ref, "missing_for": []} for f, ref in SHOWN.values()}
    for part in parts:
        for field, total in totals.items():
            if field in part:
                total["amount"] += part[field]["amount"]
                total["unit"] = part[field]["unit"]
                total["missing_for"] += [c for c in part[field]["missing_for"] if c not in total["missing_for"]]
    return totals


def finish(totals, days=1):
    for total in totals.values():
        total["amount"] = round(total["amount"] / days, 2)
        total["percent"] = round(total["amount"] / total["reference"] * 100)
    return totals


@app.get("/stats")
def stats(start: date, end: date, today: date):
    """Totals per day, the average logged day, and the foods that brought the most energy.

    Days without meals are left out of the average, and so is today, because it isn't over yet.
    """
    if not 0 <= (end - start).days <= 366:
        raise HTTPException(422, "Choose between 1 and 367 days")
    days, foods = {}, {}
    for day_, items, totals in app.state.meals.between(start.isoformat(), end.isoformat()):
        days.setdefault(day_, []).append((items, totals))
        for i in items:
            name = next(((o["name_de"], o["name_en"]) for o in i["options"] if o["code"] == i["code"]), (i["name"], i["name"]))
            food_ = foods.setdefault(i["code"], {"code": i["code"], "name_de": name[0], "name_en": name[1], "grams": 0, "kcal": 0, "days": set()})
            food_["grams"] += i["grams"]
            food_["kcal"] += energy_of(i["code"]) * i["grams"] / 100
            food_["days"].add(day_)
    counted = [d for d in days if d != today.isoformat()] or list(days)
    average = finish(add_up(t for d in counted for _, t in days[d]), len(counted)) if counted else None
    return {"days": [{"day": d, "meals": len(m), **{f: round(sum(t[f]["amount"] for _, t in m), 1) for f in ("kcal", "protein", "carbs", "fat")}}
                     for d, m in days.items()],
            "average": average, "average_days": len(counted), "today_left_out": bool(days) and today.isoformat() in days and len(days) > 1,
            "foods": [{**f, "grams": round(f["grams"]), "kcal": round(f["kcal"]), "days": len(f["days"])}
                      for f in sorted(foods.values(), key=lambda f: -f["kcal"])[:8]]}


class Purchase(BaseModel):
    code: str = Field(max_length=24)
    grams: float = Field(gt=0, le=100000, allow_inf_nan=False)
    portions: int = Field(ge=1, le=500)


@app.get("/pantry")
def pantry():
    items = app.state.meals.pantry()
    for item in items:
        product = app.state.products.get(item["code"]) if item["code"].startswith("ean:") else None
        item["unit"] = product["unit"] if product else "g"
    return {"items": items}


@app.post("/pantry", status_code=201)
def buy(purchase: Purchase):
    with closing(connect()) as db:
        names = food_names(db, purchase.code)
    if not names:
        raise HTTPException(422, "Unknown food code")
    keep_products([purchase.code])
    return {"id": app.state.meals.add_to_pantry(purchase.code, *names, purchase.grams, purchase.portions)}


@app.put("/pantry/{item_id}")
def change_purchase(item_id: int, purchase: Purchase):
    if not app.state.meals.change_pantry(item_id, purchase.grams, purchase.portions):
        raise HTTPException(404, "Not in the pantry")
    return {"id": item_id}


@app.delete("/pantry/{item_id}")
def used_up(item_id: int):
    """Take it off the list. Meals already saved keep their numbers."""
    if not app.state.meals.remove_from_pantry(item_id):
        raise HTTPException(404, "Not in the pantry")
    return {"id": item_id}


@app.get("/meals")
def day(day: date):
    """All meals of one day, and the day's totals."""
    meals = app.state.meals.day(day.isoformat())
    totals = finish(add_up(m["totals"] for m in meals))
    return {"day": day.isoformat(), "meals": meals, "totals": totals}


@app.get("/meals/{meal_id}/photo")
def meal_photo(meal_id: str, small: bool = False):
    if not re.fullmatch(r"[0-9a-f]{32}", meal_id) or not app.state.meals.photo_path(meal_id, small).is_file():
        raise HTTPException(404, "No photo")
    return FileResponse(app.state.meals.photo_path(meal_id, small), media_type="image/jpeg",
                        headers={"Cache-Control": "private, max-age=31536000, immutable"})


@app.get("/about")
def about():
    """Shown on the 'About the data' screen; CC BY 4.0 requires it."""
    return {"sources": [CITATION] + ([CREDIT] if products_info() else []), "products": products_info(), "products_wanted": wanted_countries() is not None}
