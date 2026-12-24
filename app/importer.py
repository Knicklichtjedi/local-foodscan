"""Import the BLS 4.0 ZIP (from https://blsdb.de/download) into SQLite.

    python -m app.importer BLS_4_0_2025_DE.zip data/foods.db
"""
import os
import re
import sqlite3
import sys
import zipfile

import openpyxl

SCHEMA = """
CREATE TABLE nutrients (id TEXT PRIMARY KEY, name_de TEXT, unit TEXT, pos INTEGER);
CREATE TABLE foods (code TEXT PRIMARY KEY, name_de TEXT NOT NULL, name_en TEXT NOT NULL, note TEXT);
CREATE TABLE food_values (
    code TEXT REFERENCES foods(code), nutrient TEXT REFERENCES nutrients(id),
    value REAL,             -- per 100 g; NULL = no data, which is NOT zero
    status TEXT NOT NULL,   -- ok | trace | below_limit | missing
    origin TEXT,            -- Datenherkunft, e.g. Analyse, Rezeptberechnung
    PRIMARY KEY (code, nutrient)) WITHOUT ROWID;
"""
HEADER = re.compile(r"^(\S+) (.+) \[(.+)/100g\]$")


def parse_value(raw):
    """Return (value, status). The BLS manual says '-' must not be read as zero."""
    if isinstance(raw, (int, float)):
        return float(raw), "ok"
    text = (raw or "-").strip()
    if text == "-":
        return None, "missing"
    if text == "TR":
        return 0.0, "trace"
    if text.startswith("<LO"):
        return 0.0, "below_limit"
    raise ValueError(f"Unknown BLS value: {text!r}")


def run(zip_path, db_path):
    with zipfile.ZipFile(zip_path) as archive:
        name = next((n for n in archive.namelist() if re.search(r"BLS_4_0_Daten_.*\.xlsx$", n)), None)
        if not name:
            raise SystemExit("No BLS_4_0_Daten_*.xlsx in this ZIP")
        with archive.open(name) as file:
            sheet = openpyxl.load_workbook(file, read_only=True).worksheets[0]
            rows = sheet.iter_rows(values_only=True)
            header = next(rows)
            columns = []
            for i, title in enumerate(header):
                match = HEADER.match(title or "")
                if match:
                    columns.append((i, *match.groups()))
            if len(columns) != 138:
                raise SystemExit(f"Expected 138 nutrients, found {len(columns)}: has the file format changed?")
            foods, values = [], []
            for row in rows:
                if not row[0]:
                    continue
                code = row[0].strip()
                foods.append((code, row[1].strip(), row[2].strip(), row[417]))
                values.extend((code, nid, *parse_value(row[i]), row[i + 1]) for i, nid, _, _ in columns)

    # Build beside the old database and swap at the end, so a failed import breaks nothing.
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    temp = db_path + ".new"
    if os.path.exists(temp):
        os.remove(temp)
    db = sqlite3.connect(temp)
    db.executescript(SCHEMA)
    db.executemany("INSERT INTO nutrients VALUES (?,?,?,?)", [(n, d, u, k) for k, (_, n, d, u) in enumerate(columns)])
    db.executemany("INSERT INTO foods VALUES (?,?,?,?)", foods)
    db.executemany("INSERT INTO food_values VALUES (?,?,?,?,?)", values)
    db.commit()
    db.close()
    os.replace(temp, db_path)
    return len(foods), len(values)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    print("Imported %d foods, %d values" % run(sys.argv[1], sys.argv[2]))
