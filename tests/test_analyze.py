"""The photo analysis against a fake model server, so no GPU is needed."""
import io
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import main
from app.analyze import AnalyzeError, Model, clean_point, prepare_photo, spread_points, weight_in_note
from app.meals import Meals

FOODS = {"items": [
    {"name_en": "yellow rice, cooked", "name_de": "Reis, gekocht", "grams": 180, "weight_source": "photo", "confidence": "high", "alternatives": []},
    {"name_en": "green peas, cooked", "name_de": "Erbsen grün, gekocht", "grams": 30, "weight_source": "photo", "confidence": "high", "alternatives": []},
    {"name_en": "chicken breast, raw", "name_de": "Hähnchen Brustfilet, roh", "grams": 150, "weight_source": "note", "confidence": "medium", "alternatives": ["pork"]},
], "hidden": ["frying oil", "spices", "black pepper"]}


class FakeServer:
    def __init__(self, refuse_no_thinking=False, foods=FOODS, second="pick", down=False, picks=(), changes=()):
        self.refuse, self.foods, self.second, self.down, self.bodies = refuse_no_thinking, foods, second, down, []
        self.picks, self.changes = list(picks), list(changes)

    def __call__(self, request):
        if self.down:
            raise httpx.ConnectError("down")
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "test-model", "status": {"value": "loaded"}}]})
        body = json.loads(request.content)
        self.bodies.append(body)
        if self.refuse and "chat_template_kwargs" in body:
            return httpx.Response(500, json={"error": {"message": "template error"}})
        asked = body["response_format"]["json_schema"]["schema"]["required"][0]
        if asked == "photo_shows":
            content = json.dumps(self.foods)
        elif asked == "changes":
            content = json.dumps({"changes": self.changes})
        elif self.picks:
            content = json.dumps({"choices": self.picks.pop(0)})
        elif self.second == "pick":
            content = json.dumps({"choices": [{"item": 1, "code": "C352032"}, {"item": 2, "code": "none"}, {"item": 3, "code": "Q120000"}]})
        else:
            content = "{ broken"
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


def photo(size=(3000, 2000), **save):
    out = io.BytesIO()
    Image.new("RGB", size, "tomato").save(out, "JPEG", **save)
    return out.getvalue()


@pytest.fixture
def run(monkeypatch, tmp_path):
    monkeypatch.setenv("MEALS_DIR", str(tmp_path))
    monkeypatch.setenv("LLM_URL", "http://model.test/v1")
    monkeypatch.setenv("LLM_MODEL", "test-model")

    def go(server, data=None, note=""):
        with TestClient(main.app) as api:
            main.app.state.model = Model(httpx.MockTransport(server))
            for purchase in go.pantry:
                assert api.post("/pantry", json=purchase).status_code == 201
            r = api.post("/analyses", files={"photo": ("p.jpg", data or photo(), "image/jpeg")}, data={"note": note})
            assert r.status_code == 202, r.text
            job = r.json()
            for _ in range(100):
                if job["status"] != "running":
                    return job
                time.sleep(0.05)
                job = api.get(f"/analyses/{job['id']}").json()
            raise AssertionError("never finished")
    go.pantry = []
    return go


def test_photo_to_foods(run):
    server = FakeServer()
    job = run(server, note="150 g chicken raw")
    rice, peas, chicken = job["result"]["items"]
    assert (rice["code"], rice["matched_by"]) == ("C352032", "model")
    assert peas["code"].startswith("G760") and peas["matched_by"] == "search"  # model said "none": closest hit, to be checked
    assert chicken["matched_by"] == "search"         # Q120000 (olive oil) was not on offer for item 3
    assert chicken["code"].startswith("V4") and chicken["weight_source"] == "note"
    assert [(h["code"], h["grams"]) for h in job["result"]["hidden"]] == [("Q180000", 10)]
    assert "150 g chicken raw" in server.bodies[0]["messages"][1]["content"][1]["text"]


def test_falls_back_when_thinking_cannot_be_disabled(run):
    server = FakeServer(refuse_no_thinking=True)
    assert run(server)["status"] == "done"
    assert [b.get("reasoning_effort") for b in server.bodies] == [None, "low", "low", "low"]  # remembered from then on


def test_broken_second_answer_still_gives_a_result(run):
    assert all(i["code"] for i in run(FakeServer(second="broken"))["result"]["items"])


@pytest.mark.parametrize("en, de, code", [
    ("chicken breast, baked", "Hähnchen Brustfilet, gebacken", "V416162"),
    ("rice, baked with peas", "Reis, gebacken mit Erbsen", "C35"),
    ("chicken breast, smoked", "Hähnchen Brustfilet, geräuchert", "V416"),
])
def test_other_words_for_the_preparation(run, en, de, code):
    food = {"name_en": en, "name_de": de, "grams": 100, "weight_source": "photo", "confidence": "high", "alternatives": []}
    item = run(FakeServer(foods={"items": [food], "hidden": []}, second="broken"))["result"]["items"][0]
    assert item["code"].startswith(code), item["options"]


def test_https_hint(run):
    def server(request):
        return httpx.Response(400, text="Client sent an HTTP request to an HTTPS server.\n")
    assert "https://" in run(server)["error"]


def test_no_food(run):
    server = FakeServer(foods={"photo_shows": "a keyboard", "items": [], "hidden": ["butter"]})
    assert run(server)["result"] == {"shows": "a keyboard", "items": [], "hidden": []}
    assert len(server.bodies) == 1  # nothing to match or review


def test_server_down_and_bad_file_give_clear_errors(run):
    assert "Can't reach the model server" in run(FakeServer(down=True))["error"]
    assert "can't be read" in run(FakeServer(), data=b"not a photo")["error"]


def test_missing_model_name(run, monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "")
    assert "LLM_MODEL" in run(FakeServer())["error"]


@pytest.mark.no_bls
def test_photo_is_reduced_and_loses_metadata():
    exif = Image.Exif()
    exif[0x0112] = 6              # rotated by the camera
    exif[0x010F] = "SecretCamera"
    out = prepare_photo(photo(exif=exif))
    image = Image.open(io.BytesIO(out))
    assert image.size == (853, 1280) and not image.getexif() and b"SecretCamera" not in out
    with pytest.raises(AnalyzeError):
        prepare_photo(photo()[:500])


def test_upload_limit_and_page(monkeypatch, tmp_path):
    monkeypatch.setenv("MEALS_DIR", str(tmp_path))
    with TestClient(main.app) as api:
        big = b"0" * (main.MAX_UPLOAD + 1)
        assert api.post("/analyses", files={"photo": ("p.jpg", big, "image/jpeg")}).status_code == 413
        assert api.get("/analyses/nope").status_code == 404
        assert "Food scanner" in api.get("/").text


def one(en, de, source="photo"):
    return {"items": [{"name_en": en, "name_de": de, "grams": 100, "weight_source": source, "confidence": "high", "alternatives": []}], "hidden": []}


def test_model_can_search_again(run):
    server = FakeServer(foods=one("mystery fish", "Fischfilet"), picks=[
        [{"item": 1, "code": "none", "search": "Zander"}], [{"item": 1, "code": "T", "search": ""}]])
    zander = next(f["code"] for f in search_codes("Zander"))
    server.picks[1][0]["code"] = zander
    item = run(server)["result"]["items"][0]
    assert (item["code"], item["matched_by"]) == (zander, "model")


def search_codes(q):
    with TestClient(main.app) as api:
        return api.get("/foods/search", params={"q": q}).json()["results"]


def test_searching_again_has_a_limit(run):
    terms = ["Zander", "Lachs", "Hering", "Forelle", "Karpfen"]
    server = FakeServer(foods=one("mystery fish", "Fischfilet"), picks=[[{"item": 1, "code": "none", "search": s}] for s in terms])
    assert run(server)["status"] == "done"
    assert len(server.bodies) == 1 + 3 + 1  # foods, three rounds of matching, one review
    assert len(server.picks) == 2


def test_review_corrects_weight_and_match(run):
    lentils = search_codes("Linsen gekocht")[0]["code"]
    server = FakeServer(foods=one("peas", "Erbsen"), picks=[[{"item": 1, "code": "G760132", "search": ""}], [{"item": 1, "code": lentils, "search": ""}]],
                        changes=[{"item": 1, "grams": 60, "remove": False, "search": "Linsen gekocht"}])
    item = run(server)["result"]["items"][0]
    assert (item["grams"], item["code"]) == (60, lentils)
    assert item["changes"] == ["Weight corrected from 100 g", "Match corrected"]


def test_review_cannot_touch_weights_from_the_note(run):
    server = FakeServer(foods=one("peas", "Erbsen", "note"), picks=[[{"item": 1, "code": "G760132", "search": ""}]],
                        changes=[{"item": 1, "grams": 500, "remove": True, "search": ""}])
    items = run(server, note="100 g peas")["result"]["items"]
    assert len(items) == 1 and items[0]["grams"] == 100


def test_review_removes_a_duplicate(run):
    server = FakeServer(changes=[{"item": 2, "grams": 0, "remove": True, "search": ""}])
    assert [i["seen_en"] for i in run(server)["result"]["items"]] == ["yellow rice, cooked", "chicken breast, raw"]


def test_claimed_note_weight_is_checked(run):
    """The note has no numbers, yet the model says that the weight comes from it."""
    server = FakeServer(foods=one("cheese", "Käse", "note"), second="broken")
    item = run(server, note="some cheese on top, egg in the sauce")["result"]["items"][0]
    assert item["weight_source"] == "photo"


@pytest.mark.no_bls
@pytest.mark.parametrize("note, grams, expected", [
    ("150 g chicken", 150, True), ("150g", 150, True), ("0,2 kg Reis", 200, True), ("1.5 kg", 1500, True),
    ("2 eggs", 100, False), ("1150 g", 150, False), ("", 100, False)])
def test_weight_in_note(note, grams, expected):
    assert weight_in_note(grams, note) is expected


def cookies(pieces=5, piece_grams=8, grams=99, source="photo"):
    return {"items": [{"name_en": "vanilla crescent cookie", "name_de": "Vanillekipferl", "pieces": pieces, "piece_grams": piece_grams,
                       "grams": grams, "weight_source": source, "confidence": "high", "alternatives": []}], "hidden": ["butter", "sugar"]}


def test_pieces_and_no_extras_for_finished_products(run):
    result = run(FakeServer(foods=cookies(), second="broken"))["result"]
    item = result["items"][0]
    assert item["code"].startswith("D") and (item["pieces"], item["piece_grams"], item["grams"]) == (5, 8, 40)
    assert result["hidden"] == []  # butter and sugar are already in the cookies


@pytest.mark.parametrize("note, grams, expected", [
    ("8 g each", 99, (5, 8, 40, "note")), ("60 g cookies", 60, (5, 12, 60, "note")), ("8 cookies", 99, (5, 8, 40, "photo"))])
def test_pieces_with_a_note(run, note, grams, expected):
    item = run(FakeServer(foods=cookies(grams=grams, source="note"), second="broken"), note=note)["result"]["items"][0]
    assert (item["pieces"], item["piece_grams"], item["grams"], item["weight_source"]) == expected


def test_review_corrects_the_count(run):
    server = FakeServer(foods=cookies(), second="broken", changes=[{"item": 1, "grams": 0, "pieces": 6, "remove": False, "search": ""}])
    server.second = "pick"
    server.picks = [[{"item": 1, "code": "none", "search": ""}]]
    item = run(server)["result"]["items"][0]
    assert (item["pieces"], item["grams"], item["changes"]) == (6, 48, ["Count corrected from 5"])


ITEM = {"code": "C352032", "grams": 200, "name": "rice", "weight_source": "you",
        "options": [{"code": "C352032", "name_de": "Reis poliert, gekocht", "name_en": "White rice boiled"}]}


@pytest.fixture
def api(monkeypatch, tmp_path):
    monkeypatch.setenv("MEALS_DIR", str(tmp_path))
    monkeypatch.setenv("LLM_URL", "http://model.test/v1")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    with TestClient(main.app) as client:
        client.folder = tmp_path
        yield client


def test_save_edit_and_delete_a_meal(api):
    main.app.state.model = Model(httpx.MockTransport(FakeServer()))
    job = api.post("/analyses", files={"photo": ("p.jpg", photo(), "image/jpeg")}).json()
    while api.get(f"/analyses/{job['id']}").json()["status"] == "running":
        time.sleep(0.05)
    saved = api.post("/meals", json={"eaten_at": "2026-12-24T18:30", "analysis_id": job["id"], "items": [ITEM]})
    assert saved.status_code == 201 and saved.json()["has_photo"]
    meal_id = saved.json()["id"]
    api.post("/meals", json={"eaten_at": "2026-12-24T09:00", "items": [ITEM]})
    api.post("/meals", json={"eaten_at": "2026-12-25T00:05", "items": [ITEM]})
    day = api.get("/meals", params={"day": "2026-12-24"}).json()
    assert [m["eaten_at"][11:] for m in day["meals"]] == ["09:00", "18:30"]
    assert day["totals"]["kcal"]["amount"] == 468 and day["totals"]["kcal"]["percent"] == 23
    for size in ("", "?small=true"):
        assert Image.open(io.BytesIO(api.get(f"/meals/{meal_id}/photo{size}").content)).format == "JPEG"
    with Meals(api.folder).connect() as db:  # the untouched guess is kept for later comparison
        assert len(json.loads(db.execute("SELECT guess FROM meals WHERE id = ?", (meal_id,)).fetchone()[0])["items"]) == 3
    assert api.put(f"/meals/{meal_id}", json={"eaten_at": "2026-12-24T19:00", "items": [{**ITEM, "grams": 100}]}).status_code == 200
    assert api.get("/meals", params={"day": "2026-12-24"}).json()["totals"]["kcal"]["amount"] == 351
    assert api.delete(f"/meals/{meal_id}").status_code == 200
    assert api.delete(f"/meals/{meal_id}").status_code == 404 and not list(api.folder.glob("photos/*"))
    assert api.get(f"/meals/{meal_id}/photo").status_code == 404


def test_meals_survive_a_restart_and_bad_input_is_refused(api):
    assert api.post("/meals", json={"eaten_at": "2026-12-24T18:30", "analysis_id": "gone", "items": [ITEM]}).json()["has_photo"] is False
    assert len(Meals(api.folder).day("2026-12-24")) == 1
    for bad in ({"items": []}, {"items": [{**ITEM, "code": "NOPE"}]}, {"items": [{**ITEM, "grams": -1}]}, {"eaten_at": "2026-12-24T18:30Z"}):
        assert api.post("/meals", json={"eaten_at": "2026-12-24T18:30", "items": [ITEM], **bad}).status_code == 422
    assert api.get("/meals/..%2F..%2Ffoods/photo").status_code == 404
    assert api.get("/meals", params={"day": "today"}).status_code == 422


CHICKEN = {"code": "V416100", "grams": 300, "portions": 3}


def with_pantry(foods, *numbers):
    return {**foods, "items": [{**i, "pantry": n} for i, n in zip(foods["items"], numbers)]}


def test_pantry_portion_replaces_the_guess(run):
    run.pantry = [CHICKEN]
    server = FakeServer(foods=with_pantry(one("chicken breast, fried", "Hähnchen Brustfilet, gebraten"), 1), second="broken")
    item = run(server)["result"]["items"][0]
    assert (item["code"], item["grams"], item["weight_source"]) == ("V416100", 100, "pantry") and item["pantry_id"]
    assert item["instead"]["grams"] == 100 and item["instead"]["code"] != "V416100"
    assert "Hähnchen Brustfilet, roh" in server.bodies[0]["messages"][1]["content"][1]["text"]


def test_invented_or_repeated_pantry_numbers_are_ignored(run):
    run.pantry = [CHICKEN]
    items = run(FakeServer(foods=with_pantry(FOODS, 7, 1, 1), second="broken"))["result"]["items"]
    assert [i.get("pantry_id") is not None for i in items] == [False, False, True]  # 7 is unknown, peas are not poultry
    items = run(FakeServer(foods=with_pantry({**FOODS, "items": FOODS["items"][2:] * 2}, 1, 1), second="broken"))["result"]["items"]
    assert [i.get("pantry_id") is not None for i in items] == [True, False]


def test_pantry_stock_follows_the_saved_meals(api):
    stock_id = api.post("/pantry", json=CHICKEN).json()["id"]
    left = lambda: (lambda p: (p["left"], p["portions_left"], p["portion"]))(api.get("/pantry").json()["items"][0])
    assert left() == (300, 3, 100)
    meal = {"eaten_at": "2026-12-24T18:30", "items": [{**ITEM, "code": "V416100", "grams": 120, "weight_source": "pantry", "pantry_id": stock_id}]}
    first = api.post("/meals", json=meal).json()["id"]
    assert left() == (180, 2, 90)
    meal["items"][0]["grams"] = 100
    api.put(f"/meals/{first}", json=meal)
    assert left() == (200, 2, 100)
    api.delete(f"/meals/{first}")
    assert left() == (300, 3, 100)
    assert api.put(f"/pantry/{stock_id}", json={**CHICKEN, "grams": 400, "portions": 4}).status_code == 200 and left() == (400, 4, 100)
    assert api.delete(f"/pantry/{stock_id}").status_code == 200 and api.get("/pantry").json()["items"] == []
    assert api.post("/pantry", json={**CHICKEN, "code": "NOPE"}).status_code == 422


def test_stats(api):
    for when, grams in (("2026-12-21T12:00", 100), ("2026-12-21T19:00", 100), ("2026-12-23T12:00", 400), ("2026-12-24T08:00", 10), ("2026-12-28T08:00", 900)):
        api.post("/meals", json={"eaten_at": when, "items": [{**ITEM, "grams": grams}]})
    get = lambda **p: api.get("/stats", params={"start": "2026-12-21", "end": "2026-12-27", "today": "2026-12-24", **p}).json()
    s = get()
    assert [(d["day"][-2:], d["meals"], d["kcal"]) for d in s["days"]] == [("21", 2, 234), ("23", 1, 468), ("24", 1, 11.7)]
    assert (s["average_days"], s["average"]["kcal"]["amount"], s["today_left_out"]) == (2, 351, True)  # not the 22nd, not today
    assert [(f["name_de"], f["grams"], f["kcal"], f["days"]) for f in s["foods"]] == [("Reis poliert, gekocht", 610, 714, 3)]
    only_today = get(start="2026-12-24", end="2026-12-24")
    assert only_today["average"]["kcal"]["amount"] == 11.7 and only_today["today_left_out"] is False
    assert get(start="2020-01-01", end="2020-01-31")["average"] is None
    assert api.get("/stats", params={"start": "2026-12-27", "end": "2026-12-21", "today": "2026-12-24"}).status_code == 422


def test_pantry_search_prefers_raw(api):
    first = lambda q: api.get("/foods/search", params={"q": q, "raw": True}).json()["results"][0]["code"]
    assert [first(q) for q in ("Reis", "Lachs", "Butter", "Gouda", "Haferflocken")] == ["C352000", "T410100", "Q611000", "M402600", "C133000"]


@pytest.mark.no_bls
@pytest.mark.parametrize("raw, expected", [
    ([500, 250], [0.5, 0.25]), ([0, 1000], [0.0, 1.0]), ([], None), (None, None), ([0, 0], None), ([1280, 960], None),
    ([-5, 10], None), ([1, 2, 3], None), (["1", "2"], None)])
def test_marker_position(raw, expected):
    assert clean_point(raw) == expected


def test_marker_is_saved_with_the_meal(run, api):
    foods = one("rice, boiled", "Reis, gekocht")
    foods["items"][0]["point_2d"] = [400, 600]
    assert run(FakeServer(foods=foods, second="broken"))["result"]["items"][0]["point"] == [0.4, 0.6]
    save = lambda point: api.post("/meals", json={"eaten_at": "2026-01-31T12:00", "items": [{**ITEM, "point": point}]}).status_code
    assert [save(p) for p in ([0.4, 0.6], None, [0.4], [0.4, 7])] == [201, 201, 422, 422]
    assert [m["items"][0]["point"] for m in api.get("/meals", params={"day": "2026-01-31"}).json()["meals"]] == [[0.4, 0.6], None]


@pytest.mark.no_bls
def test_markers_do_not_cover_each_other():
    items = [{"point": p} for p in ([0.5, 0.5], [0.51, 0.5], None, [0.5, 0.5], [0.99, 0.99], [0.99, 0.99])]
    spread_points(items)
    points = [i["point"] for i in items if i["point"]]
    assert points[0] == [0.5, 0.5] and all(0 <= v <= 1 for p in points for v in p)
    assert all(max(abs(a[0] - b[0]), abs(a[1] - b[1])) >= 0.08 for k, a in enumerate(points[:4]) for b in points[:k])
