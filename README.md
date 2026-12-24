# Local Foodscan

Take a photo of your meal and get its nutrients, using your own AI server.

A vision model behind [llama.cpp](https://github.com/ggml-org/llama.cpp) names the foods and estimates their
weight. You correct what is wrong. All nutrient values come from the Bundeslebensmittelschlüssel (BLS), the
German nutrient database, or from product labels, never from the model.

- **Scan:** foods, weights and BLS matches from one photo, with an optional note. Numbered markers show which
  food is where.
- **Barcode:** label values of packaged products from a local copy of Open Food Facts
- **Meals:** saved meals with photos and daily totals
- **Trends:** averages by week, month and year
- **Pantry:** weights you know, such as 300 g of chicken for three meals, replace guesses
- Search in German and English, light and dark mode, made for phones

Photos go only to your own model server. There is no login: whoever can open the page can use it, so keep it
in a private network. Weights estimated from photos are rough, and the app can't tell whether something is
safe to eat. It is not medical advice.

## What you need

- Docker with Compose
- A llama.cpp server with a vision model and its `mmproj` file. Developed with Qwen3.8-Flash-Next.
- A [Tailscale](https://tailscale.com) account. The app joins your tailnet as its own machine with HTTPS.
- The BLS data, see below

## The food database

**The BLS is not part of this repository.** Download it yourself, free of charge:

1. Open https://blsdb.de/download and download the BLS 4.0 data (`BLS_4_0_2025_DE.zip`).
2. Put the ZIP into the `data` folder, without unpacking it.

The first start turns it into `data/foods.db`, which takes about 20 seconds.

The data is published under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Source: Max Rubner-Institut
(2025): Bundeslebensmittelschlüssel (BLS), Version 4.0 — Deutsche Nährstoffdatenbank. Karlsruhe.
DOI: 10.25826/Data20251217-134202-0

## Packaged products (optional)

**This database is not part of the repository either.** Unlike the BLS, it is downloaded for you: on the first
start, the `products` service fetches the export of [Open Food Facts](https://world.openfoodfacts.org/data) and
turns it into `data/products.db`. It refreshes the data every month. Scanned barcodes are never sent anywhere.

| `PRODUCT_COUNTRIES` | Meaning |
|---|---|
| `all` | About 5 million products. Roughly 1 GB download, 1 GB on disk, 3 GB free space while importing. |
| `germany,austria` | Only products sold there. Same download, much smaller database. |
| `off` | No download. You can still enter labels yourself. |

`PRODUCT_COUNTRY_FIRST` decides which products come first in the search. `PRODUCT_DAYS` is the time between
updates, 0 means never. The app works while the download is running, only without products.

```bash
docker compose logs -f products                                   # watch the progress
docker compose run --rm products python -m app.products update    # refresh now
```

You can also download `en.openfoodfacts.org.products.csv.gz` yourself, put it into `data/` and run
`docker compose run --rm products python -m app.products import data/en.openfoodfacts.org.products.csv.gz`.

The data is entered by volunteers and available under the
[Open Database License](https://opendatacommons.org/licenses/odbl/1-0/). Compare the values with the pack. The
app points out numbers that contradict each other, and your corrections always win.

### Please contribute

This feature exists because volunteers photograph packs and enter labels. If a product is missing or wrong,
please add or correct it on Open Food Facts. Everyone benefits, and it comes back to you with a later monthly
update. The **Open Food Facts app** is the easiest way: scan the barcode and take a few photos of the pack.

- App: [Google Play](https://play.google.com/store/apps/details?id=org.openfoodfacts.scanner),
  [F-Droid](https://f-droid.org/packages/openfoodfacts.github.scrachx.openfood),
  [App Store](https://apps.apple.com/app/open-food-facts/id588797948)
- Website: [ways to contribute](https://world.openfoodfacts.org/contribute)

Labels you enter in Local Foodscan stay on your server. The app never uploads anything by itself.

## Install

```bash
git clone <this repository>
cd local-foodscan
cp .env.example .env
```

1. Put the BLS ZIP into `data/`.
2. Fill in `.env`:

   | Setting | Meaning |
   |---|---|
   | `TS_AUTH_KEY` | Tailscale auth key, needed only for the first login |
   | `LLM_URL` | Address of your llama.cpp server, ending in `/v1` |
   | `LLM_MODEL` | Exact model ID, see below |

   If the server is behind Tailscale Serve, use `https://` and the full `.ts.net` name.
3. In the Tailscale admin console under DNS, turn on MagicDNS and HTTPS Certificates.
4. Start it:

   ```bash
   docker compose up -d --build
   docker compose logs -f api
   ```

Then open `https://foodscan.<your-tailnet>.ts.net`.

To list the model IDs your server offers:

```bash
docker compose exec -T api python - <<'E'
import os, httpx
for m in httpx.get(os.environ["LLM_URL"] + "/models", timeout=10).json()["data"]:
    print(m["id"])
E
```

Run `docker compose up -d` after changing `.env`. A plain `restart` doesn't pick up changes.

## Update

```bash
git pull
docker compose up -d --build
```

## Your data and backups

Everything personal stays in files that Git ignores: `.env` and the `data` folder.

| File | Contents |
|---|---|
| `data/meals.db`, `data/photos/` | Your meals, pantry, product labels and photos. **Back these up.** |
| `data/foods.db` | Can be rebuilt from the BLS ZIP |
| `data/products.db` | Is downloaded again |

```bash
docker compose stop api
tar czf ~/foodscan-backup-$(date +%F).tar.gz data/meals.db data/photos
docker compose start api
```

Photos are reduced to 1280 px and stripped of metadata such as GPS. They are stored only when you save the
meal. Each meal also keeps the model's untouched first answer, to compare it with your corrections.

## How an analysis works

1. The model lists the foods it sees, with weights or a number of pieces.
2. The app searches the BLS. The model picks an entry or asks for another search, at most twice.
3. The model checks the calculated meal once and can correct clear mistakes.
4. Known pantry portions replace guesses.

The model can only choose existing BLS codes. Weights from your note are never changed.
`docker compose logs api` shows each search, match and correction.

## Endpoints

The interactive documentation is at `/docs`.

| Endpoint | What it does |
|---|---|
| `POST /analyses`, `GET /analyses/{id}` | Start a photo analysis, then ask for progress and result |
| `GET /foods/search?q=Hähnchen` | Search German and English names (`&raw=true` for raw food first) |
| `GET /foods/{code}` | All 138 nutrients, plus related forms (raw, boiled, grilled) |
| `POST /meals/calculate` | Totals and % of daily reference |
| `POST /meals`, `PUT` and `DELETE /meals/{id}` | Save, change or delete a meal |
| `GET /meals?day=2026-01-31` | One day's meals and totals |
| `GET /meals/{id}/photo` | The photo (`?small=true` for a thumbnail) |
| `GET /stats?start=…&end=…&today=…` | Totals per day, average day, top foods |
| `GET /pantry`, `POST`, `PUT` and `DELETE /pantry/{id}` | Purchases, and what is left of them |
| `POST /barcode` | Reads the barcode in a picture, which is not stored |
| `GET /products/{barcode}`, `GET /products/search?q=…` | Packaged products |
| `POST /products` | Enter or correct a label |
| `GET /about` | Source credits required by the licenses |

`missing_for` in a total lists foods without data for that nutrient. In the BLS, a missing value is not zero.

## Tuning the search

- `app/synonyms.json`: words the BLS spells differently, such as Brokkoli and Broccoli
- `app/favorites.json`: which food comes first for a plain word such as "Butter"

Write the words in lower case, with ae, oe, ue and ss.

## Development

```bash
pip install -r requirements.txt pytest
python -m app.importer BLS_4_0_2025_DE.zip data/foods.db
python -m pytest
```

The tests use a fake model server, so no GPU is needed. Without `data/foods.db`, those that need the BLS are
skipped, which is also the case on GitHub.

Never commit databases, photos, `.env`, real host names or keys. `tests/test_repo.py` checks for this.
