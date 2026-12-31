"""Alimentazione: alimenti dell'utente, pasti preimpostati e diario di ogni giorno.

I valori di un alimento sono sempre per 100 g. Quando qualcosa entra nel diario se ne salva una COPIA (food_entries.items):
così correggere o eliminare un alimento non cambia i giorni passati.
None = valore non indicato (è diverso da 0): vale per tutto tranne calorie, proteine, carboidrati e grassi, che servono sempre.
"""
import json
import math
import re
import statistics
from datetime import date, datetime, timedelta, timezone

from src.database import get_connection
from src.portions import default_portions

MACROS = ("kcal", "protein", "carbs", "fat")
OPTIONAL = ("sugars", "saturated", "fiber", "salt", "iron", "calcium", "potassium", "vitamin_c")
NUTRIENTS = MACROS + OPTIONAL
SLOTS = ("breakfast", "lunch", "snacks", "dinner")

MAX_FOODS = 1000
MAX_MEALS = 200
MAX_MEAL_ITEMS = 40
MAX_ENTRIES_PER_DAY = 100
MAX_GRAMS = 5000
MAX_PORTIONS = 8
HABIT_DAYS = 90
MAX_KCAL = 950            # l'olio, il più calorico, sta intorno a 900
EARLIEST_DATE = date(2000, 1, 1)

_LABELS = {"kcal": "le calorie", "protein": "le proteine", "carbs": "i carboidrati", "fat": "i grassi"}
_COLUMNS = ", ".join(NUTRIENTS)
_FOOD_SELECT = f"SELECT id, name, usual_grams, source, barcode, portions, {_COLUMNS} FROM foods"


class NutritionError(ValueError):
    """Dati non validi (messaggio in italiano, pronto da mostrare all'utente)."""


class NotFound(NutritionError):
    """L'elemento non esiste oppure è di un altro utente."""


# --- Controlli ---------------------------------------------------------------

def _clean_name(value, what: str) -> str:
    name = " ".join(str(value or "").split())
    if not name:
        raise NutritionError(f"Scrivi il nome {what}")
    if len(name) > 80:
        raise NutritionError("Il nome può avere al massimo 80 caratteri")
    return name


def _clean_grams(value) -> float:
    grams = round(float(value or 0), 1)
    if not (0 < grams <= MAX_GRAMS):
        raise NutritionError(f"I grammi devono essere tra 1 e {MAX_GRAMS}")
    return grams


def parse_day(value: str) -> date:
    try:
        day = date.fromisoformat(value)
    except (TypeError, ValueError):
        raise NutritionError("Data non valida")
    # Un giorno di margine: nei fusi orari davanti a UTC la data locale può essere già "domani"
    if day > datetime.now(timezone.utc).date() + timedelta(days=1):
        raise NutritionError("La data non può essere nel futuro")
    if day < EARLIEST_DATE:
        raise NutritionError("Data troppo lontana nel tempo")
    return day


def _clean_values(values: dict) -> dict:
    out = {}
    for key in NUTRIENTS:
        value = values.get(key)
        if value is None:
            if key in _LABELS:
                raise NutritionError(f"Scrivi {_LABELS[key]} (0 se non ce ne sono)")
            out[key] = None
            continue
        value = round(float(value), 2)
        if not math.isfinite(value) or value < 0:
            raise NutritionError("I valori non possono essere negativi")
        out[key] = value
    if out["kcal"] > MAX_KCAL:
        raise NutritionError(f"Le calorie per 100 g non possono superare {MAX_KCAL}")
    # Le etichette arrotondano: un po' di margine
    if out["protein"] + out["carbs"] + out["fat"] + (out["fiber"] or 0) > 102:
        raise NutritionError("In 100 g la somma di proteine, carboidrati, grassi e fibre non può superare 100 g")
    if (out["sugars"] or 0) > out["carbs"] + 0.5:
        raise NutritionError("Gli zuccheri non possono superare i carboidrati")
    if (out["saturated"] or 0) > out["fat"] + 0.5:
        raise NutritionError("I grassi saturi non possono superare i grassi")
    if (out["salt"] or 0) > 100:
        raise NutritionError("Il sale non può superare 100 g")
    if any((out[key] or 0) > 100_000 for key in ("iron", "calcium", "potassium", "vitamin_c")):
        raise NutritionError("Vitamine e minerali: valore troppo alto")
    return out


def _clean_portions(portions: list[dict]) -> list[dict]:
    out = []
    for portion in portions:
        name = " ".join(str(portion["name"] or "").split())
        if not name or len(name) > 30:
            raise NutritionError("Dai un nome alla porzione, al massimo 30 caratteri")
        if any(p["name"].casefold() == name.casefold() for p in out):
            raise NutritionError(f"Hai scritto due volte la porzione {name}")
        out.append({"name": name, "grams": _clean_grams(portion["grams"])})
    if len(out) > MAX_PORTIONS:
        raise NutritionError(f"Un alimento può avere al massimo {MAX_PORTIONS} porzioni")
    return out


def totals(items: list[dict]) -> dict:
    """Somma dei nutrienti. `missing`: per i nutrienti facoltativi, gli alimenti che non li indicano (la somma è un minimo)."""
    result = {key: 0.0 for key in NUTRIENTS}
    missing = {}
    for item in items:
        for key in NUTRIENTS:
            value = item["values"].get(key)
            if value is None:
                missing.setdefault(key, []).append(item["name"])
            else:
                result[key] += value * item["grams"] / 100
    return {**{key: round(value, 1) for key, value in result.items()}, "missing": missing}


# --- Alimenti ----------------------------------------------------------------

def _food_dict(row) -> dict:
    return {"id": row[0], "name": row[1], "usual_grams": row[2], "source": row[3], "barcode": row[4],
            "portions": default_portions(row[3]) if row[5] is None else json.loads(row[5]),
            "values": dict(zip(NUTRIENTS, row[6:]))}


def _name_taken(conn, table: str, user_id: int, name: str, except_id: int | None) -> bool:
    # Il confronto è in Python: SQLite ignora maiuscole e minuscole solo per le lettere senza accento
    rows = conn.execute(f"SELECT id, name FROM {table} WHERE user_id = ?", (user_id,)).fetchall()
    return any(r[1].casefold() == name.casefold() and r[0] != except_id for r in rows)


def list_foods(user_id: int) -> list[dict]:
    """Prima quelli usati di recente, poi gli altri in ordine alfabetico."""
    with get_connection() as conn:
        rows = conn.execute(
            f"{_FOOD_SELECT} WHERE user_id = ? ORDER BY last_used IS NULL, last_used DESC, name COLLATE NOCASE", (user_id,)
        ).fetchall()
    return [_food_dict(r) for r in rows]


def food_habits(user_id: int) -> dict[int, dict]:
    """Quanto se ne mangia di solito (la mediana) e l'ultima volta, dal diario degli ultimi 90 giorni, pasti compresi.
    Il diario conserva i nomi: un alimento rinominato riparte da zero."""
    since = (datetime.now(timezone.utc).date() - timedelta(days=HABIT_DAYS)).isoformat()
    with get_connection() as conn:
        ids = {r[1].casefold(): r[0] for r in conn.execute("SELECT id, name FROM foods WHERE user_id = ?", (user_id,)).fetchall()}
        rows = conn.execute("SELECT items, day FROM food_entries WHERE user_id = ? AND day >= ? ORDER BY day, id", (user_id, since)).fetchall()
    grams, last = {}, {}
    for items, day in rows:
        for item in json.loads(items):
            food_id = ids.get(item["name"].casefold())
            if food_id is not None:
                grams.setdefault(food_id, []).append(item["grams"])
                last[food_id] = day
    return {food_id: {"grams": round(statistics.median(values), 1), "day": last[food_id]} for food_id, values in grams.items()}


def save_food(user_id: int, name: str, values: dict, food_id: int | None = None, source: str | None = None,
              barcode: str | None = None, portions: list[dict] | None = None) -> dict:
    """Crea un alimento, o aggiorna quello indicato (la provenienza si scrive solo alla creazione).
    source: "swiss:<id>" o "usda:<id>" (banche dati), "off" (Open Food Facts) o None (scritto a mano).
    portions: pesi per pezzo, [{name, grams}]; None = lascia quelli che ci sono."""
    name, values = _clean_name(name, "dell'alimento"), _clean_values(values)
    if source is not None and not re.fullmatch(r"off|(swiss|usda):\d{1,7}", source):
        raise NutritionError("Provenienza non valida")
    if barcode is not None and not re.fullmatch(r"\d{8}|\d{13}", barcode):
        raise NutritionError("Codice a barre non valido")
    if portions is not None:
        portions = _clean_portions(portions)
    with get_connection() as conn:
        if _name_taken(conn, "foods", user_id, name, food_id):
            raise NutritionError(f"Hai già un alimento che si chiama {name}")
        if food_id is None:
            if conn.execute("SELECT COUNT(*) FROM foods WHERE user_id = ?", (user_id,)).fetchone()[0] >= MAX_FOODS:
                raise NutritionError(f"Puoi avere al massimo {MAX_FOODS} alimenti")
            food_id = conn.execute(
                f"INSERT INTO foods (user_id, name, source, barcode, {_COLUMNS}) VALUES (?, ?, ?, ?, {', '.join('?' * len(NUTRIENTS))})",
                (user_id, name, source, barcode, *values.values())
            ).lastrowid
        elif conn.execute(
            f"UPDATE foods SET name = ?, {', '.join(f'{key} = ?' for key in NUTRIENTS)} WHERE id = ? AND user_id = ?",
            (name, *values.values(), food_id, user_id)
        ).rowcount == 0:
            raise NotFound("Alimento non trovato")
        row = conn.execute(f"{_FOOD_SELECT} WHERE id = ? AND user_id = ?", (food_id, user_id)).fetchone()
        if portions is not None:
            # Uguali a quelle proposte: resta NULL, così seguono gli aggiornamenti della banca dati
            text = None if portions == default_portions(row[3]) else json.dumps(portions, ensure_ascii=False)
            conn.execute("UPDATE foods SET portions = ? WHERE id = ? AND user_id = ?", (text, food_id, user_id))
            row = (*row[:5], text, *row[6:])
    return _food_dict(row)


def delete_food(user_id: int, food_id: int) -> None:
    with get_connection() as conn:
        used = [r[0] for r in conn.execute(
            """SELECT DISTINCT m.name FROM meal_items i JOIN meals m ON m.id = i.meal_id
               WHERE i.food_id = ? AND m.user_id = ? ORDER BY m.name""", (food_id, user_id)
        ).fetchall()]
        if used:
            raise NutritionError(f"È usato in {', '.join(used[:3])}: prima toglilo da lì")
        if conn.execute("DELETE FROM foods WHERE id = ? AND user_id = ?", (food_id, user_id)).rowcount == 0:
            raise NotFound("Alimento non trovato")


# --- Pasti preimpostati ------------------------------------------------------

def list_meals(user_id: int) -> list[dict]:
    """Ogni pasto elenca gli alimenti con i loro grammi: i valori si leggono dagli alimenti, quindi restano aggiornati."""
    with get_connection() as conn:
        meals = conn.execute(
            """SELECT id, name FROM meals WHERE user_id = ?
               ORDER BY last_used IS NULL, last_used DESC, name COLLATE NOCASE""", (user_id,)
        ).fetchall()
        items = conn.execute(
            """SELECT i.meal_id, i.food_id, i.grams FROM meal_items i JOIN meals m ON m.id = i.meal_id
               WHERE m.user_id = ? ORDER BY i.meal_id, i.position""", (user_id,)
        ).fetchall()
    by_meal = {}
    for meal_id, food_id, grams in items:
        by_meal.setdefault(meal_id, []).append({"food_id": food_id, "grams": grams})
    return [{"id": m[0], "name": m[1], "items": by_meal.get(m[0], [])} for m in meals]


def save_meal(user_id: int, name: str, items: list[dict], meal_id: int | None = None) -> dict:
    name = _clean_name(name, "del pasto")
    if not items:
        raise NutritionError("Aggiungi almeno un alimento")
    if len(items) > MAX_MEAL_ITEMS:
        raise NutritionError(f"Un pasto può avere al massimo {MAX_MEAL_ITEMS} alimenti")
    cleaned = [(int(item["food_id"]), _clean_grams(item["grams"])) for item in items]
    with get_connection() as conn:
        if _name_taken(conn, "meals", user_id, name, meal_id):
            raise NutritionError(f"Hai già un pasto che si chiama {name}")
        mine = {r[0] for r in conn.execute("SELECT id FROM foods WHERE user_id = ?", (user_id,)).fetchall()}
        if any(food_id not in mine for food_id, _ in cleaned):
            raise NotFound("Alimento non trovato")
        if meal_id is None:
            if conn.execute("SELECT COUNT(*) FROM meals WHERE user_id = ?", (user_id,)).fetchone()[0] >= MAX_MEALS:
                raise NutritionError(f"Puoi avere al massimo {MAX_MEALS} pasti")
            meal_id = conn.execute("INSERT INTO meals (user_id, name) VALUES (?, ?)", (user_id, name)).lastrowid
        elif conn.execute("UPDATE meals SET name = ? WHERE id = ? AND user_id = ?", (name, meal_id, user_id)).rowcount == 0:
            raise NotFound("Pasto non trovato")
        conn.execute("DELETE FROM meal_items WHERE meal_id = ?", (meal_id,))
        conn.executemany(
            "INSERT INTO meal_items (meal_id, food_id, grams, position) VALUES (?, ?, ?, ?)",
            [(meal_id, food_id, grams, i) for i, (food_id, grams) in enumerate(cleaned)]
        )
    return {"id": meal_id, "name": name, "items": [{"food_id": f, "grams": g} for f, g in cleaned]}


def delete_meal(user_id: int, meal_id: int) -> None:
    with get_connection() as conn:
        if conn.execute("DELETE FROM meals WHERE id = ? AND user_id = ?", (meal_id, user_id)).rowcount == 0:
            raise NotFound("Pasto non trovato")


# --- Diario ------------------------------------------------------------------

def _entry_dict(row) -> dict:
    items = json.loads(row[3])
    return {"id": row[0], "slot": row[1], "name": row[2], "items": items, "totals": totals(items)}


def day_data(user_id: int, day: str) -> dict:
    """Quello che si è mangiato in un giorno, con le calorie della sua settimana (da lunedì a domenica)."""
    current = parse_day(day)
    monday = current - timedelta(days=current.weekday())
    week = [(monday + timedelta(days=i)).isoformat() for i in range(7)]
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT id, slot, name, items, day FROM food_entries WHERE user_id = ? AND day BETWEEN ? AND ? ORDER BY id",
            (user_id, week[0], week[-1])
        ).fetchall()
        complete = {r[0] for r in conn.execute(
            "SELECT day FROM food_days WHERE user_id = ? AND complete = 1 AND day BETWEEN ? AND ?", (user_id, week[0], week[-1])
        ).fetchall()}
        steps = conn.execute(
            "SELECT steps FROM food_days WHERE user_id = ? AND day = ?", (user_id, current.isoformat())
        ).fetchone()
    entries = [(r[4], _entry_dict(r)) for r in rows]
    today = [e for d, e in entries if d == current.isoformat()]
    return {
        "day": current.isoformat(),
        "complete": current.isoformat() in complete,
        "steps": steps[0] if steps else None,
        "entries": today,
        "totals": totals([item for e in today for item in e["items"]]),
        "week": [
            {"day": d, "kcal": round(sum(e["totals"]["kcal"] for x, e in entries if x == d)), "complete": d in complete}
            for d in week
        ],
    }


def complete_days(user_id: int, since: str) -> dict[str, dict]:
    """Calorie e carboidrati dei giorni segnati come completi, da `since` in poi: {giorno: {kcal, carbs}}."""
    with get_connection() as conn:
        rows = conn.execute(
            """SELECT e.day, e.items FROM food_entries e JOIN food_days d ON d.user_id = e.user_id AND d.day = e.day
               WHERE e.user_id = ? AND d.complete = 1 AND e.day >= ?""", (user_id, since)
        ).fetchall()
    result = {}
    for day, items in rows:
        total = result.setdefault(day, {"kcal": 0.0, "carbs": 0.0})
        for item in json.loads(items):
            for key in total:
                total[key] += (item["values"].get(key) or 0) * item["grams"] / 100
    return result


def add_entry(user_id: int, day: str, slot: str, meal_id: int | None = None, food_id: int | None = None,
              grams: float | None = None) -> int:
    """Segna nel diario un pasto preimpostato, oppure un alimento con i suoi grammi. Restituisce l'id."""
    current = parse_day(day).isoformat()
    if slot not in SLOTS:
        raise NutritionError("Momento della giornata non valido")
    if (meal_id is None) == (food_id is None):
        raise NutritionError("Scegli un pasto oppure un alimento")
    with get_connection() as conn:
        if conn.execute(
            "SELECT COUNT(*) FROM food_entries WHERE user_id = ? AND day = ?", (user_id, current)
        ).fetchone()[0] >= MAX_ENTRIES_PER_DAY:
            raise NutritionError("Hai già aggiunto troppe cose in questo giorno")
        if meal_id is not None:
            meal = conn.execute("SELECT name FROM meals WHERE id = ? AND user_id = ?", (meal_id, user_id)).fetchone()
            if not meal:
                raise NotFound("Pasto non trovato")
            name = meal[0]
            parts = conn.execute(
                "SELECT food_id, grams FROM meal_items WHERE meal_id = ? ORDER BY position", (meal_id,)
            ).fetchall()
        else:
            name, parts = None, [(food_id, _clean_grams(grams))]
        items = []
        for part_id, part_grams in parts:
            row = conn.execute(f"{_FOOD_SELECT} WHERE id = ? AND user_id = ?", (part_id, user_id)).fetchone()
            if not row:
                raise NotFound("Alimento non trovato")
            food = _food_dict(row)
            items.append({"name": food["name"], "grams": part_grams, "values": food["values"]})
        entry_id = conn.execute(
            "INSERT INTO food_entries (user_id, day, slot, name, items) VALUES (?, ?, ?, ?, ?)",
            (user_id, current, slot, name or items[0]["name"], json.dumps(items, ensure_ascii=False))
        ).lastrowid
        # Gli usati di recente salgono in cima agli elenchi; l'alimento ricorda anche i grammi
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")
        if meal_id is not None:
            conn.execute("UPDATE meals SET last_used = ? WHERE id = ? AND user_id = ?", (now, meal_id, user_id))
        else:
            conn.execute("UPDATE foods SET last_used = ?, usual_grams = ? WHERE id = ? AND user_id = ?",
                         (now, parts[0][1], food_id, user_id))
    return entry_id


def update_entry(user_id: int, entry_id: int, grams: list[float]) -> str:
    """Cambia i grammi degli alimenti di una voce del diario (0 = toglilo). Restituisce il giorno."""
    with get_connection() as conn:
        row = conn.execute("SELECT items, day FROM food_entries WHERE id = ? AND user_id = ?", (entry_id, user_id)).fetchone()
        if not row:
            raise NotFound("Voce non trovata")
        items = json.loads(row[0])
        if len(grams) != len(items):
            raise NutritionError("Gli alimenti sono cambiati: riapri la voce e riprova")
        items = [{**item, "grams": _clean_grams(g)} for item, g in zip(items, grams) if g]
        if not items:
            raise NutritionError("Lascia almeno un alimento, oppure elimina la voce")
        conn.execute("UPDATE food_entries SET items = ? WHERE id = ? AND user_id = ?",
                     (json.dumps(items, ensure_ascii=False), entry_id, user_id))
    return row[1]


def delete_entry(user_id: int, entry_id: int) -> None:
    with get_connection() as conn:
        if conn.execute("DELETE FROM food_entries WHERE id = ? AND user_id = ?", (entry_id, user_id)).rowcount == 0:
            raise NotFound("Voce non trovata")


def set_day_complete(user_id: int, day: str, complete: bool) -> None:
    """«Giornata completa»: ho segnato tutto quello che ho mangiato, quindi il totale è affidabile."""
    current = parse_day(day).isoformat()
    with get_connection() as conn:
        conn.execute(
            """INSERT INTO food_days (user_id, day, complete) VALUES (?, ?, ?)
               ON CONFLICT (user_id, day) DO UPDATE SET complete = excluded.complete""",
            (user_id, current, int(complete))
        )


def set_day_steps(user_id: int, day: str, steps: int | None) -> None:
    """Passi del giorno; None = togli."""
    current = parse_day(day).isoformat()
    if steps is not None and not (0 <= steps <= 200_000):
        raise NutritionError("Controlla il numero di passi")
    with get_connection() as conn:
        conn.execute(
            """INSERT INTO food_days (user_id, day, steps) VALUES (?, ?, ?)
               ON CONFLICT (user_id, day) DO UPDATE SET steps = excluded.steps""",
            (user_id, current, steps)
        )


# --- Esportazione ed eliminazione dell'account ---------------------------------

def export_nutrition(user_id: int) -> dict:
    foods = list_foods(user_id)
    names = {f["id"]: f["name"] for f in foods}
    with get_connection() as conn:
        entries = conn.execute(
            "SELECT day, slot, name, items FROM food_entries WHERE user_id = ? ORDER BY day, id", (user_id,)
        ).fetchall()
        complete = conn.execute(
            "SELECT day FROM food_days WHERE user_id = ? AND complete = 1 ORDER BY day", (user_id,)
        ).fetchall()
    return {
        "foods_per_100g": [{"name": f["name"], "source": f["source"], "barcode": f["barcode"], "portions": f["portions"], **f["values"]} for f in foods],
        "meals": [{"name": m["name"], "items": [{"food": names[i["food_id"]], "grams": i["grams"]} for i in m["items"]]}
                  for m in list_meals(user_id)],
        "diary": [{"date": e[0], "meal": e[1], "name": e[2],
                   "items": [{"food": i["name"], "grams": i["grams"], "per_100g": i["values"]} for i in json.loads(e[3])]}
                  for e in entries],
        "complete_days": [r[0] for r in complete],
    }


def delete_nutrition(conn, user_id: int) -> None:
    """Cancella tutto, dentro la transazione di chi chiama (eliminazione dell'account)."""
    conn.execute("DELETE FROM meal_items WHERE meal_id IN (SELECT id FROM meals WHERE user_id = ?)", (user_id,))
    for table in ("meals", "foods", "food_entries", "food_days"):
        conn.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
