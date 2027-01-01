"""Da dove arrivano i valori di un alimento nuovo.

- Alimenti semplici: Banca dati svizzera dei valori nutritivi, completata con quella americana (USDA) dove manca qualcosa.
  Sono file nel progetto, in src/data, creati dagli script import_swiss_foods.py e import_usda_foods.py.
- Prodotti confezionati: Open Food Facts, cercati con il codice a barre. Le risposte si conservano nella tabella
  barcode_products, che contiene SOLO dati di Open Food Facts (licenza ODbL): non va mai mescolata con le altre banche dati.
  Si possono anche cercare per nome (search_products): l'elenco serve solo a scegliere, i valori si rileggono dal codice.
"""
import json
import logging
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from functools import lru_cache

from src import config
from src.auth import RateLimiter
from src.database import get_connection
from src.nutrition import NUTRIENTS, NotFound, NutritionError
from src.portions import DATA, default_portions, extras

logger = logging.getLogger(__name__)
FILES = {"swiss": "swiss_foods.json", "usda": "usda_foods.json"}
MAX_RESULTS = 30

# --- Alimenti semplici -------------------------------------------------------

_SKIP = {"di", "d", "del", "della", "dei", "delle", "al", "all", "alla", "allo", "ai", "alle", "a", "da", "in", "con", "e", "il", "lo", "la", "i", "gli", "le", "l"}
_ALIASES = {"macinato": "macinata", "tritato": "tritata", "gamberetti": "gambero"}
_COOKED = re.compile(r"\b(cott[oaie]|arrostit[oaie]|arrosto|bollit[oaie]|al vapore|stufat[oaie]|brasat[oaie]|grigliat[oaie]|fritt[oaie])\b", re.I)
_RAW = re.compile(r"\b(crud[oaie]|secc[oa]|secchi|secche)\b", re.I)


def _words(text: str) -> list[str]:
    plain = "".join(c for c in unicodedata.normalize("NFD", text.lower()) if not unicodedata.combining(c))
    return re.findall(r"[a-z0-9]+", plain)


def _stem(word: str) -> str:
    """«mela» e «mele», «arancia» e «arance», «fungo» e «funghi» diventano uguali; «pesche» e «pesce» no (suono duro e dolce)."""
    if len(word) <= 3:
        return word
    hard = re.sub(r"([cg])(?:h[ei]|[ao])$", r"\1h", word)
    return hard if hard != word else re.sub(r"i?[aeio]$", "", word)


def _state(name: str) -> str | None:
    cooked, raw = _COOKED.search(name), _RAW.search(name)
    return "cotto" if cooked else ("secco" if raw.group()[0] in "sS" else "crudo") if raw else None


@lru_cache(maxsize=1)
def _foods() -> list[dict]:
    foods = []
    for origin, file in FILES.items():
        data = json.loads((DATA / file).read_text(encoding="utf-8"))
        for food_id, name, synonyms, category, values in data["foods"]:
            by_key, source = dict(zip(data["columns"], values)), f"{origin}:{food_id}"
            foods.append({
                "source": source, "name": name, "synonyms": synonyms.replace(";", ", ") if origin == "swiss" else "",
                "category": category, "state": _state(name), "portions": default_portions(source),
                "values": {key: by_key[key] for key in NUTRIENTS},
                "_name": _words(name), "_more": [w for w in _words(f"{synonyms} {extras()['words'].get(source, '')}") if w not in _SKIP],
            })
    return foods


def search_foods(text: str) -> list[dict]:
    """Tutte le parole devono esserci. Prima i nomi che iniziano con quello che si cerca, poi il crudo, poi i più corti."""
    query = [_ALIASES.get(w, w) for w in _words(text) if w not in _SKIP]
    if not query or len("".join(query)) < 2:
        return []
    found = []
    for food in _foods():
        penalty = 0
        for word in query:
            stem = _stem(word)
            for tokens, cost in ((food["_name"], 0), (food["_more"], 1)):
                if any(_stem(t) == stem for t in tokens):
                    penalty += cost
                    break
                if any(t.startswith(word) for t in tokens):
                    penalty += cost + 2
                    break
            else:
                break
        else:
            first = _stem(food["_name"][0])
            starts = min((i for i, w in enumerate(query) if first == _stem(w)), default=len(query))
            if f" {' '.join(query)} " in f" {' '.join(food['_more'])} ":      # è proprio un altro nome di questo alimento
                penalty = starts = 0
            found.append(((penalty, starts, food["state"] == "cotto", len(food["name"])), food))
    found.sort(key=lambda item: item[0])
    return [{k: v for k, v in food.items() if k[0] != "_"} for _, food in found[:MAX_RESULTS]]


# Alimenti comuni e semplici, proposti in «Per finire la giornata» a chi non ne ha di adatti nella sua lista
_BASICS = ("swiss:22", "swiss:417", "swiss:290", "swiss:800", "swiss:427", "swiss:823", "swiss:591", "swiss:273")


def basic_foods() -> list[dict]:
    by_source = {food["source"]: food for food in _foods()}
    return [{key: by_source[source][key] for key in ("source", "name", "values", "portions")} for source in _BASICS]


# --- Codice a barre ----------------------------------------------------------

OFF_URL = "https://world.openfoodfacts.org/api/v3.6/product/{code}?fields=product_name,product_name_it,brands,nutrition.aggregated_set"
OFF_TIMEOUT = 8
KEEP_FOUND, KEEP_MISSING = timedelta(days=60), timedelta(days=1)
_off_limit = RateLimiter(max_attempts=14, window_seconds=60)       # Open Food Facts ne ammette 15 al minuto per indirizzo

_OFF_KEYS = {"kcal": "energy-kcal", "protein": "proteins", "carbs": "carbohydrates", "sugars": "sugars", "fat": "fat",
             "saturated": "saturated-fat", "fiber": "fiber", "salt": "salt", "iron": "iron", "calcium": "calcium",
             "potassium": "potassium", "vitamin_c": "vitamin-c"}
_MILLIGRAMS = {"iron", "calcium", "potassium", "vitamin_c"}
_TO_GRAMS = {"g": 1, "mg": 1e-3, "µg": 1e-6, "μg": 1e-6, "mcg": 1e-6}


class Unavailable(NutritionError):
    """Open Food Facts non risponde, o si è chiesto troppo in fretta."""


def clean_barcode(code: str) -> str:
    code = re.sub(r"\D", "", str(code or ""))
    if len(code) == 12:
        code = "0" + code                     # UPC-A americano: è un EAN-13 che inizia per zero
    digits = [int(c) for c in code]
    if len(code) not in (8, 13) or (sum(d * (3 if i % 2 else 1) for i, d in enumerate(reversed(digits)))) % 10:
        raise NutritionError("Codice non valido: ricontrolla le cifre")
    if len(code) == 13 and code[0] == "2":
        raise NutritionError("È un codice interno del supermercato (prodotti pesati al banco): cerca l'alimento per nome")
    return code


def _fetch(code: str) -> dict | None:
    """La risposta di Open Food Facts; None se il prodotto non c'è."""
    request = urllib.request.Request(OFF_URL.format(code=code), headers={
        "User-Agent": f"GymTracker/1.0 ({config.BASE_URL})", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=OFF_TIMEOUT) as response:
            return json.loads(response.read(2_000_000))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def _parse(reply: dict | None) -> dict | None:
    product = (reply or {}).get("product")
    if not isinstance(product, dict):
        return None
    name = " ".join(str(product.get("product_name_it") or product.get("product_name") or "").split())
    brand = " ".join(str(product.get("brands") or "").split(",")[0].split())
    if brand and brand.casefold() not in name.casefold():
        name = f"{name} {brand}".strip()
    facts = (product.get("nutrition") or {}).get("aggregated_set") or {}
    nutrients = facts.get("nutrients") if facts.get("per") in ("100g", "100ml") else None

    def read(key: str, unit: dict) -> float | None:
        item = (nutrients or {}).get(key)
        # I valori stimati dagli ingredienti non sono quelli dell'etichetta: meglio lasciarli vuoti
        if not isinstance(item, dict) or item.get("modifier") == "~" or item.get("source") == "estimate":
            return None
        value, factor = item.get("value", item.get("value_computed")), unit.get(item.get("unit"))
        return round(float(value) * factor, 2) if isinstance(value, (int, float)) and factor and value >= 0 else None

    values = {}
    for ours, theirs in _OFF_KEYS.items():
        scale = 1000 if ours in _MILLIGRAMS else 1
        values[ours] = read(theirs, {"kcal": 1}) if ours == "kcal" else read(theirs, {u: f * scale for u, f in _TO_GRAMS.items()})
    if values["kcal"] is None:
        kj = {"kJ": 1 / 4.184, "kj": 1 / 4.184}
        values["kcal"] = read("energy-kj", kj)
    if values["kcal"] is not None:
        values["kcal"] = round(values["kcal"])
    if not name and not any(v is not None for v in values.values()):
        return None
    return {"name": name[:80], "values": values}


def lookup_barcode(user_id: int, code: str) -> dict:
    """{"food_id"} se l'utente ha già quel prodotto; altrimenti nome e valori da controllare. NotFound se non si trova."""
    code = clean_barcode(code)
    now = datetime.now(timezone.utc)
    with get_connection() as conn:
        own = conn.execute("SELECT id FROM foods WHERE user_id = ? AND barcode = ? ORDER BY id DESC", (user_id, code)).fetchone()
        saved = conn.execute("SELECT data, fetched_at FROM barcode_products WHERE code = ?", (code,)).fetchone()
    if own:
        return {"code": code, "food_id": own[0]}
    product, known = (json.loads(saved[0]), True) if saved else (None, False)
    age = now - datetime.fromisoformat(saved[1]) if saved else None
    if not known or age > (KEEP_FOUND if product else KEEP_MISSING):
        wait = _off_limit.blocked("off")
        try:
            if wait:
                raise Unavailable(f"Troppi codici in poco tempo: riprova tra {wait} secondi")
            _off_limit.add("off")
            product = _parse(_fetch(code))
        except (Unavailable, OSError, ValueError) as e:       # OSError comprende rete assente, tempo scaduto e risposte 5xx
            if not known:
                logger.warning("Open Food Facts non disponibile: %s", type(e).__name__)
                raise e if isinstance(e, Unavailable) else Unavailable("Open Food Facts non risponde: riprova tra poco, oppure inserisci i valori a mano")
        else:
            with get_connection() as conn:
                conn.execute(
                    """INSERT INTO barcode_products (code, data, fetched_at) VALUES (?, ?, ?)
                       ON CONFLICT (code) DO UPDATE SET data = excluded.data, fetched_at = excluded.fetched_at""",
                    (code, json.dumps(product, ensure_ascii=False), now.isoformat())
                )
    if not product:
        raise NotFound("Prodotto non trovato")
    return {"code": code, "source": "off", **product}


# --- Prodotti confezionati per nome ------------------------------------------
# Il motore di ricerca di Open Food Facts (Search-a-licious) è un servizio a parte. Chiedono di non usarlo a ogni lettera:
# parte solo quando l'utente tocca il pulsante, e le risposte si tengono in memoria per un giorno.

SEARCH_URL = "https://search.openfoodfacts.org/search"
SEARCH_TIMEOUT = 7
SEARCH_FIELDS = "code,product_name,product_name_it,brands,quantity,nutriments"
SEARCH_ASKED, MAX_PRODUCTS = 50, 25
SEARCH_KEEP_SECONDS, SEARCH_KEEP_MAX = 24 * 3600, 300
_search_limit = RateLimiter(max_attempts=9, window_seconds=60)     # ne ammettono 10 al minuto per indirizzo, e il server ne ha uno solo
_searched: dict[str, tuple[float, dict]] = {}
# Il campo del paese ha cambiato nome tra una versione e l'altra del servizio: si prova, e si ricorda quello che funziona
_country_fields = ["countries", "countries_tags"]


def _query_words(text: str) -> list[str]:
    """Solo lettere e cifre, minuscole: gli altri segni (e AND, OR, NOT) per il motore di ricerca sono comandi.
    Via anche articoli e preposizioni: ogni parola è obbligatoria, e quelle nei nomi indicizzati non ci sono."""
    return [w for w in re.findall(r"[^\W_]+", text.lower()) if w not in _SKIP][:8]


def _fetch_search(query: str) -> dict:
    url = f"{SEARCH_URL}?" + urllib.parse.urlencode({"q": query, "langs": "it,main", "page_size": SEARCH_ASKED, "fields": SEARCH_FIELDS})
    request = urllib.request.Request(url, headers={"User-Agent": f"GymTracker/1.0 ({config.BASE_URL})", "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=SEARCH_TIMEOUT) as response:
        return json.loads(response.read(4_000_000))


def _ask(query: str) -> list[dict]:
    wait = _search_limit.blocked("search")
    if wait:
        raise Unavailable(f"Troppe ricerche in poco tempo: riprova tra {wait} secondi")
    _search_limit.add("search")
    try:
        reply = _fetch_search(query)
    except urllib.error.HTTPError as e:
        if e.code in (400, 422):        # domanda non capita, per esempio un campo che non esiste
            return []
        raise
    hits = reply.get("hits") if isinstance(reply, dict) else None
    return [h for h in hits if isinstance(h, dict)] if isinstance(hits, list) else []


def _text(value) -> str:
    return " ".join(str(value or "").split())


def _product(hit: dict) -> dict | None:
    try:
        code = clean_barcode(_text(hit.get("code")))
    except NutritionError:
        return None
    name, brands = _text(hit.get("product_name_it") or hit.get("product_name")), hit.get("brands")
    if not name:
        return None
    brand = _text((brands[0] if brands else "") if isinstance(brands, list) else str(brands or "").split(",")[0])
    brand = re.sub(r"^[a-z]{2}:", "", brand)
    facts = hit.get("nutriments") if isinstance(hit.get("nutriments"), dict) else {}

    def read(key: str) -> float | None:
        value = facts.get(f"{key}_100g")
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0 else None

    values = {ours: read(_OFF_KEYS[ours]) for ours in ("kcal", "protein", "carbs", "fat")}
    if values["kcal"] is None and read("energy-kj") is not None:
        values["kcal"] = read("energy-kj") / 4.184
    return {"code": code, "name": name[:80], "brand": brand[:60], "quantity": _text(hit.get("quantity"))[:30],
            "values": {k: None if v is None else round(v, 1) for k, v in values.items()},
            "complete": all(v is not None for v in values.values())}


def search_products(text: str) -> dict:
    """Prodotti confezionati con tutte le parole, prima quelli venduti in Italia. italy: False = se ne sono trovati solo di altri paesi."""
    words = _query_words(text)
    if len("".join(words)) < 3:
        raise NutritionError("Scrivi almeno 3 lettere")
    key = " ".join(words)
    kept = _searched.get(key)
    if kept and time.monotonic() - kept[0] < SEARCH_KEEP_SECONDS:
        return kept[1]
    try:
        hits, italy = [], False
        for field in list(_country_fields):
            hits = _ask(f'{key} {field}:"en:italy"')
            if hits:
                italy, _country_fields[:] = True, [field]
                break
        hits = hits or _ask(key)
    except (OSError, ValueError) as e:
        if isinstance(e, NutritionError):
            raise
        logger.warning("Ricerca di Open Food Facts non disponibile: %s %s", type(e).__name__, getattr(e, "code", ""))
        raise Unavailable("Open Food Facts non risponde: riprova tra poco, oppure usa il codice a barre")
    products, seen = [], set()
    for product in filter(None, map(_product, hits)):
        same = (product["name"].casefold(), product["brand"].casefold(), product["values"]["kcal"])     # lo stesso prodotto in più formati
        if same not in seen:
            seen.add(same)
            products.append(product)
    products.sort(key=lambda p: not p["complete"])        # a parità resta l'ordine del motore di ricerca
    result = {"italy": italy, "products": products[:MAX_PRODUCTS]}
    if len(_searched) >= SEARCH_KEEP_MAX:
        _searched.pop(next(iter(_searched)))
    _searched[key] = (time.monotonic(), result)
    return result
