"""The current forecast is lesson material. Earlier screenshot IDs keep their original meanings."""
from contextlib import closing
from copy import deepcopy
from datetime import date

from .errors import ValidationError
from .exam_lexicon import LEXICON_DB, connect, key
from .util import load_json
from .writing_common import reading_counts
from .writing_materials import COURSE

CATALOG = COURSE / "27考研英语作文主题词预测.json"


def load(repo):
    path = repo / CATALOG
    if not path.is_file():
        return None
    catalog = load_json(path)
    _rotation(catalog)
    return catalog


def _rotation(catalog):
    """Repetition weights a topic. A new edition must still schedule every supplied angle."""
    rotation, directions = catalog.get("rotation"), catalog.get("directions")
    if (not isinstance(rotation, list) or not rotation or not isinstance(directions, dict)
            or not all(isinstance(k, str) and k.strip() for k in rotation)
            or set(rotation) != set(directions)
            or any(not isinstance(row, dict) or row.get("id") != k for k, row in directions.items())):
        raise ValidationError("现行预测轮换须覆盖本版全部方向，且编号须与原方向一致")
    return rotation


def assigned(catalog, day):
    if not catalog:
        return None
    offset = (day - date.fromisoformat(catalog["effective_from"])).days
    if offset < 0:
        return None
    rotation = _rotation(catalog)
    return rotation[offset % len(rotation)]


def vocabulary(catalog):
    return {ident: {**row, "kind": "forecast_word", "source_sha256": catalog["source"]["sha256"]}
            for ident, row in catalog["terms"].items()}


def selection(repo, catalog, ident, observed=None):
    return selections(repo, catalog, [ident], observed)[0]


def selections(repo, catalog, ids, observed=None):
    """Share one read across the requested angles while the corpus is unchanged."""
    requests = []
    try:
        for ident in ids:
            angle = catalog["directions"][ident]
            rows = [catalog["terms"][tid] for tid in angle["term_ids"]]
            words = {key(form) for row in rows for form in row.get("production_forms", [row["en"]])}
            requests.append((angle, rows, words))
    except (KeyError, TypeError, ValueError, AttributeError):
        # A malformed later angle must not mask an earlier corpus or projection error.
        if requests:
            _read_angles(repo, catalog, requests, observed)
        raise
    return _read_angles(repo, catalog, requests, observed)


def _corpus_stamp(path):
    try:
        stat = path.stat()
    except OSError:
        return None  # Let connect report missing or inaccessible indexes as usual.
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _counts(path, words):
    with closing(connect(path)) as corpus:
        return reading_counts(corpus, words, exact=True, by_year=True)


def _read_angles(repo, catalog, requests, observed):
    if not requests:
        return []
    path = repo / LEXICON_DB
    stamp = _corpus_stamp(path) if len(requests) > 1 else None
    counts = _counts(path, {word for _, _, words in requests for word in words})
    results = []
    for angle, rows, words in requests:
        if results and (stamp is None or _corpus_stamp(path) != stamp):
            # A replacement between angles must pass the normal schema and coverage checks.
            frequencies = _counts(path, words)
        elif len(requests) == 1:
            frequencies = counts
        else:
            # Aliases share evidence within an angle only, including years and examples.
            frequencies = deepcopy({word: counts[word] for word in words})
        results.append(_project(catalog, angle, rows, frequencies, observed))
    return results


def _project(catalog, angle, rows, frequencies, observed):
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
