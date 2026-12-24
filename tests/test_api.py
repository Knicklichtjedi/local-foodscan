"""Run against the real BLS data:  FOODS_DB=data/foods.db python -m pytest"""
import pytest
from fastapi.testclient import TestClient

from app.importer import parse_value
from app.main import app


@pytest.fixture(scope="module")
def api():
    with TestClient(app) as client:
        yield client


def find(api, q, limit=5):
    response = api.get("/foods/search", params={"q": q, "limit": limit})
    assert response.status_code == 200
    return response.json()["results"]


@pytest.mark.parametrize("query, expected", [
    ("Hähnchenbrust", "V4"), ("Haehnchenbrust", "V4"), ("Hahnchenbrust", "V4"), ("chicken breast", "V4"),
    ("Brokkoli", "G312"), ("broccoli", "G312"),
    ("Reis, gekocht", "C352032"), ("cooked rice", "C352032"), ("yellow rice, cooked", "C352032"), ("white rice cooked", "C352032"),
    ("Haferflocken", "C133000"), ("oatmeal", "C133000"),
    ("Rapsöl", "Q180000"), ("rapeseed oil", "Q180000"),
    ("Magerquark", "M713100"), ("Kartoffeln", "K1"), ("potatoes", "K1"),
    ("Vollkornbrot", "B1"), ("Zucchini", "G"), ("eggs", "E1"), ("Ei", "E1"), ("Butter", "Q61"),
    ("Tomaten", "G5"), ("tomatoes", "G5"), ("soy sauce", "R143000"), ("Olivenöl", "Q120000"),
    ("Apfel", "F1"), ("apple", "F1"), ("Milch", "M1"), ("salmon", "T"), ("Banane", "F5"),
    ("peas", "G"), ("Erbsen", "G"), ("Möhren", "G"), ("Hackfleisch", "U010"), ("Rotkohl", "G"), ("Sojasoße", "R143000"),
    ("oil", "Q180000"), ("salt", "R111000"), ("sugar", "S"), ("Hähnchen Brustfilet, ofengebacken", "V416162"),
    ("Hähnchen Brustfilet, im Ofen gebacken", "V416162"), ("rice, baked", "C352"), ("rice fried", "C352"), ("Reis, roh", "C352000"), ("egg, boiled", "E111132"), ("Kartoffeln, gebacken", "K110162"),
    ("chicken roasted", "V416"), ("pasta baked", "E401"), ("onions, fried", "G480"), ("Rice flour", "C453000"), ("Reismehl", "C453000"),
    ("brocolli", "G312"), ("Kartofel", "K1"),
])
def test_first_result(api, query, expected):
    results = find(api, query)
    assert results and results[0]["code"].startswith(expected), [(r["code"], r["name_de"], r["name_en"]) for r in results]


@pytest.mark.parametrize("query, expected", [("salmon fillet", "Lachs"), ("grilled chicken breast strips", "Hähnchen Brust"),
                                              ("steamed broccoli florets", "Broccoli"), ("gegrillte Hähnchenstreifen", "Hähnchen")])
def test_descriptive_names_from_the_model(api, query, expected):
    results = find(api, query)
    assert results and expected in results[0]["name_de"], results


def test_mixed_languages(api):
    assert find(api, "Hähnchen grilled")[0]["code"].startswith("V4")


def test_nonsense_finds_nothing(api):
    assert find(api, "xqzvw") == [] and find(api, "???") == []


def test_input_limits(api):
    assert api.get("/foods/search", params={"q": ""}).status_code == 422
    assert api.get("/foods/search", params={"q": "a" * 101}).status_code == 422
    assert api.get("/foods/NOPE").status_code == 404
    assert api.post("/meals/calculate", json={"items": [{"code": "NOPE", "grams": 1}]}).status_code == 422
    assert api.post("/meals/calculate", json={"items": [{"code": "V416100", "grams": -1}]}).status_code == 422


def test_food_has_all_values_and_variants(api):
    data = api.get("/foods/V416100").json()
    assert len(data["values"]) == 138
    assert "V416172" in [v["code"] for v in data["variants"]]  # grilled


def test_meal_adds_up(api):
    items = [{"code": "V416100", "grams": 100}, {"code": "C352032", "grams": 160}]
    totals = api.post("/meals/calculate", json={"items": items}).json()["totals"]
    expected = sum(next(v["value"] for v in api.get(f"/foods/{i['code']}").json()["values"] if v["nutrient"] == "ENERCC")
                   * i["grams"] / 100 for i in items)
    assert totals["kcal"]["amount"] == pytest.approx(expected, abs=0.01)


@pytest.mark.no_bls
def test_missing_is_not_zero():
    assert parse_value("-") == (None, "missing") and parse_value(None) == (None, "missing")
    assert parse_value("TR") == (0.0, "trace") and parse_value("<LOQ") == (0.0, "below_limit")
    with pytest.raises(ValueError):
        parse_value("something new")


def test_missing_value_is_reported(api):
    from app.main import connect
    db = connect()
    code = db.execute("SELECT code FROM food_values WHERE nutrient = 'VITC' AND status = 'missing' LIMIT 1").fetchone()[0]
    db.close()
    total = api.post("/meals/calculate", json={"items": [{"code": code, "grams": 100}]}).json()["totals"]["vitamin_c"]
    assert total["missing_for"] == [code]


def test_source_is_credited(api):
    source = api.get("/about").json()["sources"][0]
    assert "Max Rubner-Institut" in source["text"] and source["license"] == "CC BY 4.0"
