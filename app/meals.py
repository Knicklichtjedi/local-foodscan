"""Saved meals: data/meals.db and data/photos. Separate from foods.db, which an import replaces."""
import io
import json
import os
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

from PIL import Image

SCHEMA = """
CREATE TABLE IF NOT EXISTS meals (
    id TEXT PRIMARY KEY,
    eaten_at TEXT NOT NULL,     -- local time without zone, YYYY-MM-DDTHH:MM
    items TEXT NOT NULL,        -- JSON: what you confirmed
    totals TEXT NOT NULL,       -- JSON: calculated when saved, so a new BLS version doesn't change the past
    guess TEXT,                 -- JSON: the model's untouched answer, to compare with your corrections
    note TEXT NOT NULL DEFAULT '',
    has_photo INTEGER NOT NULL DEFAULT 0,
    saved_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE INDEX IF NOT EXISTS meals_by_time ON meals (eaten_at);
CREATE TABLE IF NOT EXISTS pantry (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL,         -- BLS code, usually the raw food as bought
    name_de TEXT NOT NULL, name_en TEXT NOT NULL,
    grams REAL NOT NULL,        -- as bought
    portions INTEGER NOT NULL,  -- for how many meals
    removed INTEGER NOT NULL DEFAULT 0,
    added_at TEXT NOT NULL DEFAULT (datetime('now')));
"""


class Meals:
    def __init__(self, folder=None):
        self.folder = Path(folder or os.environ.get("MEALS_DIR") or Path(os.environ.get("FOODS_DB", "data/foods.db")).parent)
        self.photos = self.folder / "photos"
        self.photos.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db:
            db.executescript(SCHEMA)

    def connect(self):
        db = sqlite3.connect(self.folder / "meals.db", timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def add(self, eaten_at, items, totals, guess=None, note="", photo=None):
        meal_id = uuid.uuid4().hex
        if photo:
            self.photo_path(meal_id).write_bytes(photo)
            small = Image.open(io.BytesIO(photo))
            small.thumbnail((360, 360))
            small.save(self.photo_path(meal_id, small=True), "JPEG", quality=82)
        with closing(self.connect()) as db, db:
            db.execute("INSERT INTO meals (id, eaten_at, items, totals, guess, note, has_photo) VALUES (?,?,?,?,?,?,?)",
                       (meal_id, eaten_at, dump(items), dump(totals), dump(guess) if guess else None, note, bool(photo)))
        return meal_id

    def update(self, meal_id, eaten_at, items, totals):
        with closing(self.connect()) as db, db:
            return db.execute("UPDATE meals SET eaten_at = ?, items = ?, totals = ? WHERE id = ?",
                              (eaten_at, dump(items), dump(totals), meal_id)).rowcount > 0

    def delete(self, meal_id):
        with closing(self.connect()) as db, db:
            found = db.execute("DELETE FROM meals WHERE id = ?", (meal_id,)).rowcount > 0
        if found:
            for small in (False, True):
                self.photo_path(meal_id, small).unlink(missing_ok=True)
        return found

    def day(self, day):
        with closing(self.connect()) as db:
            rows = db.execute("SELECT id, eaten_at, items, totals, note, has_photo FROM meals "
                              "WHERE substr(eaten_at, 1, 10) = ? ORDER BY eaten_at, saved_at", (day,)).fetchall()
        return [{**dict(r), "items": json.loads(r["items"]), "totals": json.loads(r["totals"]),
                 "has_photo": bool(r["has_photo"])} for r in rows]

    def between(self, start, end):
        """Meals from start to end, both days included."""
        with closing(self.connect()) as db:
            rows = db.execute("SELECT eaten_at, items, totals FROM meals WHERE substr(eaten_at, 1, 10) BETWEEN ? AND ? "
                              "ORDER BY eaten_at", (start, end)).fetchall()
        return [(r["eaten_at"][:10], json.loads(r["items"]), json.loads(r["totals"])) for r in rows]

    def pantry(self):
        """What is left is worked out from the saved meals, so changing or deleting a meal corrects it by itself."""
        with closing(self.connect()) as db:
            rows = db.execute("""
                SELECT p.*, COALESCE(u.grams, 0) AS used, COALESCE(u.meals, 0) AS used_meals FROM pantry p LEFT JOIN (
                    SELECT json_extract(i.value, '$.pantry_id') AS id, SUM(json_extract(i.value, '$.grams')) AS grams,
                           COUNT(DISTINCT m.id) AS meals
                    FROM meals m, json_each(m.items) i
                    WHERE json_extract(i.value, '$.pantry_id') IS NOT NULL GROUP BY 1) u ON u.id = p.id
                WHERE p.removed = 0 ORDER BY p.id DESC""").fetchall()
        result = []
        for r in rows:
            left = max(0, round(r["grams"] - r["used"], 1))
            portions_left = max(0, r["portions"] - r["used_meals"]) if left else 0
            result.append({"id": r["id"], "code": r["code"], "name_de": r["name_de"], "name_en": r["name_en"], "grams": r["grams"],
                           "portions": r["portions"], "left": left, "portions_left": portions_left,
                           "portion": round(left / max(1, portions_left))})
        return result

    def add_to_pantry(self, code, name_de, name_en, grams, portions):
        with closing(self.connect()) as db, db:
            return db.execute("INSERT INTO pantry (code, name_de, name_en, grams, portions) VALUES (?,?,?,?,?)",
                              (code, name_de, name_en, grams, portions)).lastrowid

    def change_pantry(self, item_id, grams, portions):
        with closing(self.connect()) as db, db:
            return db.execute("UPDATE pantry SET grams = ?, portions = ? WHERE id = ? AND removed = 0",
                              (grams, portions, item_id)).rowcount > 0

    def remove_from_pantry(self, item_id):  # kept in the table, because saved meals refer to it
        with closing(self.connect()) as db, db:
            return db.execute("UPDATE pantry SET removed = 1 WHERE id = ? AND removed = 0", (item_id,)).rowcount > 0

    def photo_path(self, meal_id, small=False):
        return self.photos / f"{meal_id}{'_small' if small else ''}.jpg"


def dump(value):
    return json.dumps(value, ensure_ascii=False)
