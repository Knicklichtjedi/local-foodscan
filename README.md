# Local Foodscan

Take a photo of your meal and get its nutrients, using your own AI server.

A vision model behind [llama.cpp](https://github.com/ggml-org/llama.cpp) names the foods and estimates their
weight. You correct what is wrong. All nutrient values come from the Bundeslebensmittelschlüssel (BLS), the
German nutrient database, never from the model.

- **Scan:** foods, weights and BLS matches from one photo, with an optional note. Numbered markers show which
  food is where.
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
| `data/meals.db`, `data/photos/` | Your meals, pantry and photos. **Back these up.** |
| `data/foods.db` | Can be rebuilt from the BLS ZIP |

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
| `GET /about` | Source credit required by CC BY 4.0 |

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
