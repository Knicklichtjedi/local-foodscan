"""German and English food search. The whole index (7,140 names) stays in memory."""
import difflib
import json
import re
import unicodedata
from pathlib import Path

SYNONYMS = json.loads((Path(__file__).parent / "synonyms.json").read_text(encoding="utf-8"))
# Staples whose plain name is ambiguous: "Butter" should not start with Butterzwieback.
FAVORITES = {word: code for code, words in json.loads(
    (Path(__file__).parent / "favorites.json").read_text(encoding="utf-8")).items() for word in words}
UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})
STOP = {"with", "im", "in", "aus", "dem", "of", "the", "and", "a", "mit", "und", "der", "die", "das", "von",
        # shapes a photo model likes to add, which are not in food names
        "strips", "slices", "sliced", "pieces", "florets", "diced", "chopped", "fresh", "frische", "frischer"}
SHAPES = re.compile(r"(?<=[a-z]{4})(streifen|stuecke|scheiben|roeschen)$")
ENDINGS = {"", "s", "es", "e", "n", "en", "er", "y", "ies"}
# Words that only say how a food was prepared, so "Tomate roh" still counts as plain tomato.
STATE = set("roh gekocht gegart gegrillt gebraten gebacken geduenstet gedaempft geschmort ohne fett pfanne ofen "
            "tiefgefroren raw cooked boiled grilled fried baked stewed steamed braised without fat pan oven "
            "deep frozen peeled geschaelt unpeeled ungeschaelt".split())
OFFAL = set("herz leber magen niere nieren zunge lunge hirn milz bries innereien".split())  # rarely meant by "chicken"
# Preparation words in a search are wishes: "chicken, smoked" should still find chicken.
SOFT = STATE | set("roasted roast seared sauteed breaded geroestet geraeuchert smoked paniert gebratene gebratenes "
                   "gegrillte gegrilltes gekochte gekochter gebackene gebackener oven pan ofengebacken ofengebackene".split())
RAW = {"raw", "roh"}
GROUP_PENALTY = {"X": 5, "Y": 5, "D": 2, "S": 2}  # dishes, menus, cakes and sweets go after basic foods


def fold(text, umlaut=True):
    """'Hähnchen' -> 'haehnchen', or 'hahnchen' with umlaut=False (umlaut typed without dots)."""
    text = unicodedata.normalize("NFC", text).lower()
    if umlaut:
        text = text.translate(UMLAUTS)
    text = text.replace("ß", "ss")
    text = "".join(c for c in unicodedata.normalize("NFD", text) if not unicodedata.combining(c))
    return " ".join(re.findall(r"[a-z0-9]+", text.replace("sosse", "sauce")))


def stem(word):
    """Drop a plural ending. Matching is by prefix, so this may be rough."""
    if len(word) > 5 and word.endswith("ies"):
        return word[:-3]
    if len(word) > 5 and word.endswith(("es", "en")):
        return word[:-2]
    if len(word) > 6 and word.endswith("e") or len(word) > 3 and word.endswith(("s", "n")):
        return word[:-1]
    return word


class Name:
    def __init__(self, name, umlaut=True):
        folded = fold(name, umlaut)
        # First words, also after a slash: both names count in "Karotte/Möhre"
        self.heads = {w[0] for w in (fold(p, umlaut).split() for p in name.split(",")[0].split("/")) if w}
        self.words = folded.split()
        self.text = folded
        self.joined = "".join(self.words)  # finds 'Hafer Flocken' for 'Haferflocken'

    def word_score(self, word):
        """How well one search word fits this name; 0 = not at all."""
        if word in self.words:
            return 10 + (4 if word in self.heads else 0)
        root = stem(word)
        best = 0
        for own in self.words:
            if own.startswith(root):
                near = own[len(root):] in ENDINGS  # singular or plural of the same word
                if not near and len(root) < 4:
                    continue  # "peas" must not find "pear"
                best = max(best, (9 if near else 6) + (4 if own in self.heads else 0))
            elif len(root) > 3 and own.endswith(root):
                best = max(best, 6)  # last part of a compound: Roggenvollkornbrot
            elif len(root) > 3 and root in own:
                best = max(best, 3)
        if not best and len(root) > 5 and root in self.joined:
            best = 11 if self.joined.startswith(root) else 5
        return best


class FoodIndex:
    def __init__(self, rows):
        self.foods, vocabulary = [], set(SYNONYMS)
        for code, de, en in rows:
            names = [Name(de), Name(en)]
            plain = Name(de, umlaut=False)
            if plain.text != names[0].text:
                names.append(plain)
            for name in names:
                vocabulary.update(w for w in name.words if len(w) > 3)
            self.foods.append((code, de, en, names))
        self.vocabulary = sorted(vocabulary)

    def search(self, query, limit=20):
        text = fold(query).replace("marmelade", "konfituere")
        words = [SHAPES.sub("", w) for w in text.split() if w not in STOP][:8]
        if not words:
            return []
        hits = self._rank(words)
        if hits:
            return [self._row(h, "match") for h in hits[:limit]]
        fixed = [self._correct(w) for w in words]  # nothing found: assume a typo
        hits = self._rank(fixed)
        if hits:
            return [self._row(h, "similar") for h in hits[:limit]]
        # Still nothing: leave out one word, so "salmon fillet" finds salmon.
        for skip in reversed(range(len(fixed))) if len(fixed) > 1 else ():
            fewer = fixed[:skip] + fixed[skip + 1:]
            if any(w not in STATE for w in fewer):
                hits += self._rank(fewer)
        rows = {h[2]: h for h in sorted(hits, reverse=True)}  # keep each food's best score
        return [self._row(h, "partial") for h in sorted(rows.values())[:limit]]

    def _correct(self, word):
        if any(name.word_score(word) for food in self.foods for name in food[3]):
            return word
        return next(iter(difflib.get_close_matches(word, self.vocabulary, 1, 0.84)), word)

    def _rank(self, words):
        options = [[fold(s).split() for s in SYNONYMS.get(w, [w])] for w in words]
        hits = []
        # "rice, baked" should still mean plain rice, not rice flour: prefer the default food's relatives.
        core = " ".join(w for w in words if w not in SOFT)
        family = FAVORITES.get(core, "")[:4] or None
        for code, de, en, names in self.foods:
            # rows: search words, columns: names of this food
            table = [[max(self._phrase(n, c) for c in choices) for n in names] for choices in options]
            missing = [w for w, row in zip(words, table) if not any(row)]
            if any(w not in SOFT for w in missing) or len(missing) == len(words):
                continue
            if missing:
                table = [row for row in table if any(row)]
                if all(w in SOFT for w in words if w not in missing):
                    continue  # only the preparation fits, not the food
            best = -99
            for k, name in enumerate(names):
                column = [row[k] for row in table]
                if all(column):
                    best = max(best, sum(column) / len(column) - self._extra(name, options))
            if best == -99:  # words from both languages, such as "Haehnchen boiled"
                best = sum(max(row) for row in table) / len(table) - 4
            best -= 3 * len(missing)
            best += 7 if code[:4] == family else 0
            if RAW & set(names[1].words) and not RAW & set(words) and SOFT & set(words):
                best -= 2  # asked for something cooked
            best -= GROUP_PENALTY.get(code[0], 0) + (3 if OFFAL & set(names[0].words) - set(words) else 0)
            hits.append((-best, len(de), code, de, en))
        hits.sort()
        favorite = FAVORITES.get(" ".join(words))
        if favorite:
            by_code = {f[0]: f for f in self.foods}
            if favorite in by_code:
                code, de, en, _ = by_code[favorite]
                hits = [(-99, 0, code, de, en)] + [h for h in hits if h[2] != favorite]
        return hits

    @staticmethod
    def _extra(name, options):
        """Penalty for words nobody asked for: small for a preparation, larger for another food."""
        asked = [stem(w) for choices in options for choice in choices for w in choice]
        rest, compound = [], 0
        for w in name.words:
            if any(w in a or (w.startswith(a) and w[len(a):] in ENDINGS) for a in asked):
                continue
            # German compounds are named by their last part: a Roggenvollkornbrot is a Brot,
            # but a Milchschokolade is not a Milch.
            if any(w.endswith(a) and len(a) > 3 for a in asked):
                compound += 0.7
            elif any(a in w for a in asked):
                compound += 2.5
            else:
                rest.append(w)
        raw = "raw" in rest or "roh" in rest
        state = sum(w in STATE for w in rest)
        return compound + 1.5 * (len(rest) - state) + 0.4 * state - (0.5 if raw else 0)

    @staticmethod
    def _phrase(name, choice):
        scores = [name.word_score(w) for w in choice]
        return sum(scores) / len(scores) if all(scores) else 0

    @staticmethod
    def _row(hit, match):
        return {"code": hit[2], "name_de": hit[3], "name_en": hit[4], "match": match}
