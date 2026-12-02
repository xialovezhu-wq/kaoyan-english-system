"""The current forecast is lesson material. Earlier screenshot IDs keep their original meanings."""
from contextlib import closing
from datetime import date

from .exam_lexicon import LEXICON_DB, connect, key
from .util import load_json
from .writing_common import reading_counts
from .writing_materials import COURSE

CATALOG = COURSE / "27考研英语作文主题词预测.json"


def load(repo):
    path = repo / CATALOG
    return load_json(path) if path.is_file() else None


def assigned(catalog, day):
    if not catalog:
        return None
    offset = (day - date.fromisoformat(catalog["effective_from"])).days
    if offset < 0:
        return None
    rotation = catalog["rotation"]
    return rotation[offset % len(rotation)]


def vocabulary(catalog):
    return {ident: {**row, "kind": "forecast_word", "source_sha256": catalog["source"]["sha256"]}
            for ident, row in catalog["terms"].items()}


def selection(repo, catalog, ident, observed=None):
    angle = catalog["directions"][ident]
    rows = [catalog["terms"][tid] for tid in angle["term_ids"]]
    words = [key(form) for row in rows for form in row.get("production_forms", [row["en"]])]
    with closing(connect(repo / LEXICON_DB)) as corpus:
        frequencies = reading_counts(corpus, words, exact=True, by_year=True)
    terms = []
    for row in rows:
        forms = row.get("production_forms", [row["en"]])
        terms.append({**row, "reading_exact": {f: frequencies[key(f)] for f in forms},
                      "practice": (observed or {}).get(row["id"])})
    return {**angle, "theme_words": [term for term in terms if term["layer"] == "core"],
            "scene_words": [term for term in terms if term["layer"] == "scene"], "source": catalog["source"],
            "use": catalog["prompt"], "formats": catalog["formats"]}


def search(catalog, query):
    needle = query.casefold().strip()
    topical = {tid for angle in catalog["directions"].values() if needle in angle["title"].casefold()
               for tid in angle["term_ids"]}
    return [row for row in catalog["terms"].values()
            if row["id"] in topical or any(needle in row[k].casefold() for k in ("id","en","zh","group","category","layer"))
            or any(needle in f.casefold() for f in row.get("production_forms", []))]
