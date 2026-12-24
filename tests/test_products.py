"""Barcode products. The export lines here are made up, in the format of the real file."""
import gzip
import http.server
import io
import threading

import pytest
import zxingcpp
from fastapi.testclient import TestClient
from PIL import Image

from app import main, products
from app.meals import Meals

COLUMNS = ["code", "product_name", "generic_name", "quantity", "brands", "countries_tags", "serving_quantity", "energy-kj_100g",
           "energy-kcal_100g", "energy_100g", "fat_100g", "saturated-fat_100g", "carbohydrates_100g", "sugars_100g", "fiber_100g",
           "proteins_100g", "salt_100g", "sodium_100g", "calcium_100g", "unique_scans_n"]


def line(code, name, **more):
    row = {"code": code, "product_name": name, "countries_tags": "en:germany", "energy-kcal_100g": "400", "fat_100g": "10",
           "carbohydrates_100g": "60", "proteins_100g": "15"} | {k.replace("__", "-"): v for k, v in more.items()}
    return "\t".join(row.get(c, "") for c in COLUMNS)


ROWS = [
    line("4000000000006", 'Müsli "Knusper"', brands="Testmarke,Other", quantity="750 g", serving_quantity="40", unique_scans_n="5", calcium_100g="0.12"),
    line("4000000000006", "Duplicate of the first"),
    line("3000000000007", "Muesli aux fruits", countries_tags="en:france,en:belgium", unique_scans_n="900"),
    line("96385074", "Kaugummi", quantity="6 x 14g"),
    line("0000050000005", "Limo", quantity="1,5 l", energy__kcal_100g="", energy__kj_100g="180", sodium_100g="0.02"),
    line("4000000000013", "Broken numbers", energy__kcal_100g="4000", fat_100g="abc", proteins_100g="150"),
    line("4000000000020", ""), line("abc", "No barcode"), "too\tfew\tcells",
]


@pytest.fixture
def export(tmp_path, monkeypatch):
    monkeypatch.setenv("PRODUCTS_DIR", str(tmp_path))
    monkeypatch.setenv("MEALS_DIR", str(tmp_path))
    monkeypatch.delenv("PRODUCT_COUNTRIES", raising=False)
    path = tmp_path / "export.csv.gz"
    path.write_bytes(gzip.compress(("\t".join(COLUMNS) + "\n" + "\n".join(ROWS) + "\n").encode()))
    return path


@pytest.fixture
def shop(export, tmp_path):
    products.import_file(export, log=lambda _: None)
    return products.Products(Meals(tmp_path))


pure = pytest.mark.no_bls


@pure
def test_import_and_lookup(shop):
    muesli = shop.get("4000000000006")
    assert muesli["title"] == 'Müsli "Knusper", Testmarke' and (muesli["pack"], muesli["serving"], muesli["unit"]) == (750, 40, "g")
    assert muesli["values"]["calcium"] == 120 and muesli["values"]["kj"] == 1673.6 and muesli["values"]["iron"] is None
    assert shop.get("96385074")["code"] == "ean:96385074" and shop.get("96385074")["pack"] == 84
    limo = shop.get("50000005")  # the same number without its zeros
    assert (limo["pack"], limo["unit"], limo["values"]["kcal"], limo["values"]["salt"]) == (1500, "ml", 43, 0.05)
    assert shop.get("4000000000013")["missing"] == ["kcal", "protein", "fat"]
    assert shop.get("4000000000020") is None and products.info()["products"] == 5


@pure
def test_search_prefers_your_country(shop):
    names = lambda q: [p["name"] for p in shop.search(q)]
    assert names("müsli") == names("Musli") == names("muesli")[:1] == ['Müsli "Knusper"']
    assert names("testmarke knus") == ['Müsli "Knusper"'] and names("fruits") == ["Muesli aux fruits"]
    assert names("xyz") == [] and names('"* OR -') == []


@pure
def test_country_filter_and_failures_keep_old_data(shop, export, monkeypatch, tmp_path):
    monkeypatch.setenv("PRODUCT_COUNTRIES", "France, belgium")
    assert products.wanted_countries() == {"en:france", "en:belgium"} and products.due(30)
    assert products.import_file(export, log=lambda _: None) == 1 and not products.due(30)
    monkeypatch.setenv("PRODUCT_COUNTRIES", "atlantis")
    with pytest.raises(ValueError, match="spelled"):
        products.import_file(export, log=lambda _: None)
    broken = tmp_path / "broken.csv.gz"
    broken.write_bytes(export.read_bytes()[:-30])
    with pytest.raises((EOFError, OSError, ValueError)):
        products.import_file(broken, countries=set(), log=lambda _: None)
    changed = tmp_path / "changed.csv"
    changed.write_text("code\tname\n1\t2\n")
    with pytest.raises(ValueError, match="columns are missing"):
        products.import_file(changed, countries=set(), log=lambda _: None)
    assert products.info()["products"] == 1 and not list(tmp_path.glob("*.new"))
    monkeypatch.setenv("PRODUCT_COUNTRIES", "off")
    assert products.wanted_countries() is None and not products.due(30)


@pure
def test_download_continues_after_a_break(export, monkeypatch):
    data, asked = export.read_bytes(), []

    class Server(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            start = int((self.headers.get("Range") or "bytes=0-")[6:-1])
            asked.append(start)
            self.send_response(206 if start else 200)
            self.send_header("Content-Length", str(len(data) - start))
            self.end_headers()
            self.wfile.write(data[start:start + 100] if len(asked) == 1 else data[start:])

        def log_message(self, *_):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Server)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(products.time, "sleep", lambda _: None)
    part = products.download(f"http://127.0.0.1:{server.server_port}/x", log=lambda _: None)
    server.shutdown()
    assert part.read_bytes() == data and asked[0] == 0 and asked[1] == 100


@pure
@pytest.mark.parametrize("text, expected", [
    ("500 g", (500, "g")), ("6 x 1,5 l", (9000, "ml")), ("0,33l", (330, "ml")), ("1.5kg", (1500, "g")), ("75 cl", (750, "ml")),
    ("12 Stück", (None, "g")), ("", (None, "g")), (None, (None, "g"))])
def test_amount(text, expected):
    assert products.amount(text) == expected


@pure
def test_check_digit_and_warnings():
    assert products.check_digit_ok("4000000000006") and products.check_digit_ok("96385074") and not products.check_digit_ok("4000000000007")
    good = {"kcal": 400, "protein": 15, "fat": 10, "carbs": 60}
    assert products.warnings(good) == [] and products.warnings({}) == []
    assert "energy" in products.warnings({**good, "kcal": 1})[0]
    assert len(products.warnings({**good, "carbs": 90, "sugar": 95, "fat": 5, "saturated_fat": 9})) == 3


def picture(text="4000000000006", kind=zxingcpp.BarcodeFormat.EAN13, angle=0):
    code = Image.fromarray(zxingcpp.create_barcode(text, kind).to_image(scale=3, add_quiet_zones=True))
    page = Image.new("L", (900, 700), 200)
    page.paste(code, (200, 200))
    out = io.BytesIO()
    page.rotate(angle, fillcolor=200).convert("RGB").save(out, "JPEG", quality=60)
    return out.getvalue()


@pure
def test_reading_barcodes():
    assert main.read_barcode(picture()) == "4000000000006" == main.read_barcode(picture(angle=12))
    assert main.read_barcode(picture("96385074", zxingcpp.BarcodeFormat.EAN8)) == "96385074"
    assert main.read_barcode(picture("https://example.org", zxingcpp.BarcodeFormat.QRCode)) is None


@pure
@pytest.mark.parametrize("angle", [0, 90, 185, 270])
def test_small_barcode_anywhere_in_the_picture(angle):
    code = Image.fromarray(zxingcpp.create_barcode("4000000000006", zxingcpp.BarcodeFormat.EAN13).to_image(scale=4, add_quiet_zones=True)).convert("L")
    code = code.rotate(angle, expand=True, fillcolor=255)
    code.thumbnail((210, 210), Image.Resampling.LANCZOS)  # a tenth of the width
    frame = Image.new("L", (1920, 1080), 120)
    frame.paste(code, (1500, 60))
    out = io.BytesIO()
    frame.save(out, "JPEG", quality=75)
    assert main.read_barcode(out.getvalue()) == "4000000000006"


@pytest.fixture
def api(shop):
    with TestClient(main.app) as client:
        yield client


LABEL = {"code": "4000000000037", "name": "Own soup", "brand": "", "pack": 400, "values": {"kcal": 50, "protein": 2, "fat": 1, "carbs": 8, "salt": 0.9}}


def test_endpoints(api):
    assert api.post("/barcode", content=picture()).json() == {"barcode": "4000000000006"}
    assert api.post("/barcode", content=b"nonsense").status_code == 422
    assert api.get("/products/4000000000006").json()["brand"] == "Testmarke"
    assert [api.get(f"/products/{c}").status_code for c in ("4000000000037", "4000000000038", "abc")] == [404, 422, 422]
    assert api.get("/products/search", params={"q": "musli"}).json()["results"][0]["code"] == "ean:4000000000006"
    assert len(api.get("/about").json()["sources"]) == 2


def test_own_label_wins(api):
    assert api.post("/products", json=LABEL).json()["source"] == "you"
    assert api.get("/products/4000000000037").json()["values"]["kj"] == 209.2
    fixed = {**LABEL, "code": "ean:4000000000006", "name": "Corrected"}
    assert api.post("/products", json=fixed).status_code == 201 and api.get("/products/4000000000006").json()["name"] == "Corrected"
    assert [p["name"] for p in api.get("/products/search", params={"q": "corrected"}).json()["results"]] == ["Corrected"]
    for bad in ({"name": " "}, {"code": "x"}, {"values": {"kcal": 50}}, {"values": {**LABEL["values"], "fat": 101}}, {"values": {**LABEL["values"], "gold": 1}}):
        assert api.post("/products", json={**LABEL, **bad}).status_code == 422


def test_products_in_meals_pantry_and_trends(api, tmp_path):
    item = {"code": "ean:4000000000006", "grams": 50, "name": "Müsli"}
    totals = api.post("/meals/calculate", json={"items": [item, {"code": "C352032", "grams": 100}]}).json()["totals"]
    assert totals["kcal"]["amount"] == 317 and totals["iron"]["missing_for"] == ["ean:4000000000006"] and totals["kcal"]["missing_for"] == []
    stock = api.post("/pantry", json={"code": item["code"], "grams": 750, "portions": 15}).json()["id"]
    saved = api.post("/meals", json={"eaten_at": "2026-01-31T08:00", "items": [{**item, "pantry_id": stock}]}).json()["id"]
    assert api.get("/pantry").json()["items"][0]["left"] == 700
    top = api.get("/stats", params={"start": "2026-01-31", "end": "2026-01-31", "today": "2026-02-01"}).json()["foods"][0]
    assert top["kcal"] == 200
    (tmp_path / "products.db").unlink()  # the product is gone, or the database is switched off
    assert api.get("/products/4000000000006").json()["name"] == 'Müsli "Knusper"'
    assert api.put(f"/meals/{saved}", json={"eaten_at": "2026-01-31T09:00", "items": [{**item, "pantry_id": stock}]}).status_code == 200
    assert api.get("/products/search", params={"q": "musli"}).json()["results"] == []


def test_packaged_pantry_food_is_offered_to_the_model():
    from app.analyze import use_pantry
    item = {"seen_en": "granola", "code": "C133000", "grams": 80, "pieces": 0, "piece_grams": 0, "weight_source": "photo", "matched_by": "model",
            "changes": [], "options": [], "pantry": 1}
    use_pantry([item], [{"id": 9, "code": "ean:4000000000006", "name_de": "Müsli", "name_en": "Müsli", "portion": 50}])
    assert (item["code"], item["grams"], item["pantry_id"]) == ("ean:4000000000006", 50, 9)
