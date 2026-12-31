"""Obiettivo alimentare: dati personali, stima del mantenimento, calorie e macronutrienti del giorno.

La stima è metabolismo basale (Mifflin-St Jeor) + vita quotidiana + passi + allenamenti registrati.
L'obiettivo ricorda il mantenimento con cui è nato, quindi non cambia mai da solo: quando la stima si sposta,
l'app propone di aggiornarlo (refresh_goal). C'è al massimo un obiettivo in corso (end_day NULL) per utente.
"""
from datetime import date, datetime, timedelta, timezone

from src.body import BodyWeightError, list_weights, save_weight
from src.database import MAX_PLAUSIBLE_WORKOUT_SECONDS, get_connection
from src.nutrition import NotFound, NutritionError, parse_day

KINDS = {"cut": -300, "maintain": 0, "bulk": 200}     # calorie proposte rispetto al mantenimento
MIN_DELTA, MAX_DELTA = 50, 500
MIN_AGE, MAX_AGE, ADULT_AGE = 14, 100, 18
MIN_BMI, REFERENCE_BMI = 18.5, 30.0                   # sotto il primo niente deficit; oltre il secondo i macro non crescono con il peso
KCAL_PER_KG = 7700                                    # energia di un kg di peso corporeo

DAILY_LIFE = 0.2                 # digestione e movimenti di tutti i giorni, in rapporto al metabolismo basale
KCAL_PER_STEP_KG = 0.00046       # prudente: una parte dei passi è già in «vita quotidiana»
TRAINING_KCAL_KG_HOUR = 3.5      # pesi, tolto quello che si consumerebbe comunque a riposo
TRAINING_DAYS = 28
DEFAULT_WORKOUT_SECONDS = 3600   # durata sconosciuta (allenamento dimenticato aperto)
STEPS_DAYS, STEPS_MIN_DAYS = 14, 7

PROTEIN_KG, FAT_KG = 1.8, 0.9    # grammi consigliati per kg
PROTEIN_RANGE, MIN_FAT_KG = (0.8, 3.0), 0.5


def _round_to(value: float, step: int) -> int:
    return int(value / step + 0.5) * step


def _today() -> date:
    return datetime.now(timezone.utc).date()


def _age(birth: date, today: date) -> int:
    return today.year - birth.year - ((today.month, today.day) < (birth.month, birth.day))


# --- Dati personali ----------------------------------------------------------

def get_profile(user_id: int) -> dict | None:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT sex, birth_date, height_cm, daily_steps FROM body_profiles WHERE user_id = ?", (user_id,)
        ).fetchone()
    return {"sex": row[0], "birth_date": row[1], "height_cm": row[2], "steps": row[3]} if row else None


def save_profile(user_id: int, sex: str, birth_date: str, height_cm: float, steps: int, consent: bool,
                 weight_kg: float | None = None, day: str | None = None) -> None:
    """Salva i dati personali. Serve il consenso, dato una volta sola: se ne conserva la data."""
    if sex not in ("m", "f"):
        raise NutritionError("Scegli uomo o donna: la formula è diversa")
    try:
        birth = date.fromisoformat(birth_date)
    except (TypeError, ValueError):
        raise NutritionError("Scrivi la data di nascita")
    age = _age(birth, _today())
    if age < MIN_AGE:
        raise NutritionError(f"Questa stima si può usare dai {MIN_AGE} anni")
    if age > MAX_AGE:
        raise NutritionError("Controlla la data di nascita")
    if not (120 <= height_cm <= 230):
        raise NutritionError("L'altezza deve essere tra 120 e 230 cm")
    if not (0 <= steps <= 60_000):
        raise NutritionError("I passi devono essere tra 0 e 60.000")
    if not consent and get_profile(user_id) is None:
        raise NutritionError("Serve il tuo consenso per usare questi dati")
    if weight_kg is not None:
        try:
            save_weight(user_id, weight_kg, day)
        except BodyWeightError as e:
            raise NutritionError(str(e))
    with get_connection() as conn:
        conn.execute(
            """INSERT INTO body_profiles (user_id, sex, birth_date, height_cm, daily_steps) VALUES (?, ?, ?, ?, ?)
               ON CONFLICT (user_id) DO UPDATE SET sex = excluded.sex, birth_date = excluded.birth_date,
                   height_cm = excluded.height_cm, daily_steps = excluded.daily_steps""",
            (user_id, sex, birth.isoformat(), round(float(height_cm), 1), int(steps))
        )


def delete_profile(user_id: int) -> None:
    """Revoca del consenso: via i dati personali e tutto quello che ne deriva (obiettivi e passi)."""
    with get_connection() as conn:
        delete_goals(conn, user_id)
        conn.execute("UPDATE food_days SET steps = NULL WHERE user_id = ?", (user_id,))


# --- Stima del mantenimento --------------------------------------------------

def current_weight(user_id: int) -> dict | None:
    """Media dei 7 giorni che finiscono con l'ultima pesata, la stessa mostrata in Progressi."""
    weights = list_weights(user_id, limit=7)
    if not weights:
        return None
    last = date.fromisoformat(weights[-1]["date"])
    kilos = [w["weight_kg"] for w in weights if (last - date.fromisoformat(w["date"])).days < 7]
    return {"kg": round(sum(kilos) / len(kilos), 1), "date": weights[-1]["date"]}


def _training(user_id: int) -> dict:
    """Allenamenti e ore di allenamento a settimana nelle ultime quattro (meno, per chi ha iniziato da poco)."""
    with get_connection() as conn:
        rows = conn.execute(
            """SELECT CAST(strftime('%s', end_time) AS INTEGER) - CAST(strftime('%s', start_time) AS INTEGER),
                      julianday('now') - julianday(start_time)
               FROM workouts w WHERE user_id = ? AND is_active = 0
                 AND EXISTS (SELECT 1 FROM sets WHERE workout_id = w.id)""", (user_id,)
        ).fetchall()
    recent = [seconds for seconds, days_ago in rows if days_ago <= TRAINING_DAYS]
    if not recent:
        return {"per_week": 0, "hours": 0.0}
    weeks = min(TRAINING_DAYS, max(7.0, max(days_ago for _, days_ago in rows))) / 7
    seconds = sum(s if s is not None and 0 <= s <= MAX_PLAUSIBLE_WORKOUT_SECONDS else DEFAULT_WORKOUT_SECONDS for s in recent)
    return {"per_week": round(len(recent) / weeks), "hours": seconds / 3600 / weeks}


def _steps(user_id: int, typical: int) -> tuple[int, bool]:
    """La media dei passi scritti negli ultimi 14 giorni, se sono almeno 7; altrimenti quelli indicati nei dati personali."""
    since = (_today() - timedelta(days=STEPS_DAYS)).isoformat()
    with get_connection() as conn:
        steps = [r[0] for r in conn.execute(
            "SELECT steps FROM food_days WHERE user_id = ? AND steps IS NOT NULL AND day > ?", (user_id, since)
        ).fetchall()]
    return (_round_to(sum(steps) / len(steps), 100), True) if len(steps) >= STEPS_MIN_DAYS else (typical, False)


def _correction(user_id: int) -> int:
    """Quanto le verifiche hanno corretto la stima, nell'ultimo obiettivo (vale anche per il prossimo)."""
    with get_connection() as conn:
        row = conn.execute("SELECT correction FROM nutrition_goals WHERE user_id = ? ORDER BY id DESC LIMIT 1", (user_id,)).fetchone()
    return row[0] if row else 0


def estimate(user_id: int, profile: dict | None = None, weight: dict | None = None) -> dict | None:
    """None se mancano i dati personali o il peso."""
    profile, weight = profile or get_profile(user_id), weight or current_weight(user_id)
    if not profile or not weight:
        return None
    kg, height = weight["kg"], profile["height_cm"]
    age = _age(date.fromisoformat(profile["birth_date"]), _today())
    bmr = 10 * kg + 6.25 * height - 5 * age + (5 if profile["sex"] == "m" else -161)
    training, (steps, measured) = _training(user_id), _steps(user_id, profile["steps"])
    parts = {
        "bmr": _round_to(bmr, 10),
        "life": _round_to(bmr * DAILY_LIFE, 10),
        "walking": _round_to(steps * kg * KCAL_PER_STEP_KG, 10),
        "training": _round_to(training["hours"] * kg * TRAINING_KCAL_KG_HOUR / 7, 10),
        "correction": _correction(user_id),
    }
    healthy_kg = MIN_BMI * (height / 100) ** 2
    return {
        **parts, "total": sum(parts.values()),
        "kg": kg, "steps": steps, "steps_measured": measured, "workouts": training["per_week"],
        "reference_kg": round(min(kg, REFERENCE_BMI * (height / 100) ** 2), 1),
        "min_target": round(healthy_kg, 1),
        "allowed": [k for k in KINDS if k != "cut" or (age >= ADULT_AGE and kg > healthy_kg)],
        "adult": age >= ADULT_AGE,
    }


# --- Obiettivo ---------------------------------------------------------------

_GOAL_COLS = """id, kind, maintenance, delta, protein, fat, custom_macros, start_day, start_weight, target_weight,
                end_day, end_weight, correction, checks_from"""


def _goal_dict(row) -> dict:
    keys = ("id", "kind", "maintenance", "delta", "protein", "fat", "custom_macros", "start_day", "start_weight",
            "target_weight", "end_day", "end_weight", "correction", "checks_from")
    goal = dict(zip(keys, row))
    goal["custom_macros"] = bool(goal["custom_macros"])
    goal["kcal"] = goal["maintenance"] + goal["delta"]
    goal["carbs"] = max(0, _round_to((goal["kcal"] - goal["protein"] * 4 - goal["fat"] * 9) / 4, 5))
    return goal


def _active(conn, user_id: int) -> dict | None:
    row = conn.execute(f"SELECT {_GOAL_COLS} FROM nutrition_goals WHERE user_id = ? AND end_day IS NULL", (user_id,)).fetchone()
    return _goal_dict(row) if row else None


def active_goal(user_id: int) -> dict | None:
    with get_connection() as conn:
        return _active(conn, user_id)


def goals_by_day(user_id: int, days: list[str]) -> dict[str, dict]:
    """L'obiettivo in vigore in ciascun giorno (i giorni senza obiettivo mancano)."""
    with get_connection() as conn:
        rows = conn.execute(f"SELECT {_GOAL_COLS} FROM nutrition_goals WHERE user_id = ? ORDER BY id DESC", (user_id,)).fetchall()
    history = [_goal_dict(row) for row in rows]
    found = {day: next((g for g in history if g["start_day"] <= day and (g["end_day"] is None or g["end_day"] >= day)), None) for day in days}
    return {day: goal for day, goal in found.items() if goal}


def goal_for_day(user_id: int, day: str) -> dict | None:
    """L'obiettivo in vigore in un giorno (il più recente, se quel giorno è cambiato)."""
    with get_connection() as conn:
        row = conn.execute(
            f"""SELECT {_GOAL_COLS} FROM nutrition_goals
                WHERE user_id = ? AND start_day <= ? AND (end_day IS NULL OR end_day >= ?) ORDER BY id DESC LIMIT 1""",
            (user_id, day, day)
        ).fetchone()
    return _goal_dict(row) if row else None


def goal_data(user_id: int) -> dict:
    """Tutto quello che serve alla pagina dell'obiettivo."""
    profile, weight = get_profile(user_id), current_weight(user_id)
    with get_connection() as conn:
        goal = _active(conn, user_id)
        row = conn.execute(
            f"SELECT {_GOAL_COLS} FROM nutrition_goals WHERE user_id = ? AND end_day IS NOT NULL ORDER BY id DESC LIMIT 1", (user_id,)
        ).fetchone()
    return {"profile": profile, "weight": weight, "estimate": estimate(user_id, profile, weight),
            "goal": goal, "previous": _goal_dict(row) if row else None}


def _need_estimate(user_id: int) -> dict:
    est = estimate(user_id)
    if not est:
        raise NutritionError("Prima servono i dati personali e il peso")
    return est


def _safe_delta(kind: str, delta: int, maintenance: int, bmr: int) -> int:
    """Mai sotto il metabolismo basale, e mai oltre i limiti."""
    if kind == "maintain":
        return 0
    size = max(MIN_DELTA, min(MAX_DELTA, abs(delta)))
    return max(-size, bmr - maintenance) if kind == "cut" else size


def _recommended(est: dict) -> tuple[int, int]:
    return _round_to(PROTEIN_KG * est["reference_kg"], 5), _round_to(FAT_KG * est["reference_kg"], 5)


def _check_macros(protein: int, fat: int, kcal: int, est: dict) -> None:
    kg, (low, high) = est["reference_kg"], PROTEIN_RANGE
    if protein * 4 + fat * 9 > kcal:
        raise NutritionError("Proteine e grassi superano le calorie del giorno")
    if protein < low * kg or protein > high * kg:
        raise NutritionError(f"Le proteine devono essere tra {round(low * kg)} e {round(high * kg)} g")
    if fat < MIN_FAT_KG * kg:
        raise NutritionError(f"I grassi devono essere almeno {round(MIN_FAT_KG * kg)} g")


def _check_target(kind: str, target: float | None, est: dict) -> float | None:
    if kind == "maintain":
        return None
    if target is None:
        raise NutritionError("Scrivi il peso da raggiungere")
    target, kg, lowest = round(float(target), 1), est["kg"], est["min_target"]
    if kind == "cut" and not target < kg:
        raise NutritionError(f"Per la definizione il peso da raggiungere deve essere sotto {kg:g} kg".replace(".", ","))
    if kind == "bulk" and not target > kg:
        raise NutritionError(f"Per la massa il peso da raggiungere deve essere sopra {kg:g} kg".replace(".", ","))
    if kind == "cut" and target < lowest:
        raise NutritionError(f"Per la tua altezza non scendere sotto {lowest:g} kg".replace(".", ","))
    if target > 400:
        raise NutritionError("Il peso da raggiungere è troppo alto")
    return target


def start_goal(user_id: int, kind: str, day: str, target_weight: float | None = None) -> None:
    """Inizia un obiettivo; quello in corso si chiude lo stesso giorno."""
    if kind not in KINDS:
        raise NutritionError("Obiettivo non valido")
    current, est = parse_day(day).isoformat(), _need_estimate(user_id)
    kg = est["kg"]
    if kind not in est["allowed"]:
        raise NutritionError("La definizione è solo per maggiorenni" if not est["adult"]
                             else "Il tuo peso è già basso per la tua altezza: per scendere parlane con un medico")
    target_weight = _check_target(kind, target_weight, est)
    delta = _safe_delta(kind, KINDS[kind], est["total"], est["bmr"])
    with get_connection() as conn:
        before = _active(conn, user_id)
        if before and before["start_day"] >= current:       # cambiato il giorno stesso: era un ripensamento, non resta nello storico
            conn.execute("DELETE FROM nutrition_goals WHERE id = ? AND user_id = ?", (before["id"], user_id))
        elif before:
            conn.execute("UPDATE nutrition_goals SET end_day = ?, end_weight = ? WHERE id = ? AND user_id = ?",
                         (current, kg, before["id"], user_id))
        protein, fat = _recommended(est)
        custom = bool(before and before["custom_macros"])
        if custom:      # chi ha scelto i suoi macronutrienti li ritrova, se con le nuove calorie hanno ancora senso
            try:
                _check_macros(before["protein"], before["fat"], est["total"] + delta, est)
                protein, fat = before["protein"], before["fat"]
            except NutritionError:
                custom = False
        conn.execute(
            """INSERT INTO nutrition_goals (user_id, kind, maintenance, delta, protein, fat, custom_macros, start_day,
                                            start_weight, target_weight, correction) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (user_id, kind, est["total"], delta, protein, fat, int(custom), current, kg, target_weight, est["correction"])
        )


def update_goal(user_id: int, delta: int | None = None, protein: int | None = None, fat: int | None = None,
                recommended: bool = False, refresh: bool = False, target_weight: float | None = None) -> None:
    """delta: calorie rispetto al mantenimento. refresh: riparte dalla stima di adesso. recommended: macro consigliati."""
    est = _need_estimate(user_id)
    with get_connection() as conn:
        goal = _active(conn, user_id)
        if not goal:
            raise NotFound("Nessun obiettivo in corso")
        maintenance = est["total"] if refresh else goal["maintenance"]
        new_delta = _safe_delta(goal["kind"], goal["delta"] if delta is None else delta, maintenance, est["bmr"])
        custom = goal["custom_macros"]
        new_protein, new_fat = goal["protein"], goal["fat"]
        if protein is not None and fat is not None:
            new_protein, new_fat, custom = protein, fat, (protein, fat) != _recommended(est)
        elif recommended or (refresh and not custom):
            (new_protein, new_fat), custom = _recommended(est), False
        if (new_protein, new_fat) != (goal["protein"], goal["fat"]) or maintenance + new_delta < goal["kcal"]:
            _check_macros(new_protein, new_fat, maintenance + new_delta, est)
        target = goal["target_weight"] if target_weight is None else _check_target(goal["kind"], target_weight, est)
        conn.execute(
            """UPDATE nutrition_goals SET maintenance = ?, delta = ?, protein = ?, fat = ?, custom_macros = ?, target_weight = ?,
                                          checks_from = ?
               WHERE id = ? AND user_id = ?""",
            (maintenance, new_delta, new_protein, new_fat, int(custom), target,
             # Con calorie diverse le verifiche ripartono da oggi
             goal["checks_from"] if maintenance + new_delta == goal["kcal"] else _today().isoformat(), goal["id"], user_id)
        )


def correct_maintenance(user_id: int, shift: int) -> None:
    """Sposta il mantenimento (e quindi le calorie) di quanto ha proposto una verifica, che poi ripartono da oggi."""
    with get_connection() as conn:
        conn.execute(
            """UPDATE nutrition_goals SET maintenance = maintenance + ?, correction = correction + ?, checks_from = ?
               WHERE user_id = ? AND end_day IS NULL""", (shift, shift, _today().isoformat(), user_id)
        )


def end_goal(user_id: int, day: str) -> None:
    current, weight = parse_day(day), current_weight(user_id)
    with get_connection() as conn:
        goal = _active(conn, user_id)
        if not goal:
            raise NotFound("Nessun obiettivo in corso")
        # Da oggi non vale più: l'ultimo giorno è ieri (o quello di inizio, se era cominciato oggi: allora si cancella)
        last = (current - timedelta(days=1)).isoformat()
        if last < goal["start_day"]:
            conn.execute("DELETE FROM nutrition_goals WHERE id = ? AND user_id = ?", (goal["id"], user_id))
        else:
            conn.execute("UPDATE nutrition_goals SET end_day = ?, end_weight = ? WHERE id = ? AND user_id = ?",
                         (last, weight["kg"] if weight else None, goal["id"], user_id))


# --- Esportazione ed eliminazione dell'account ---------------------------------

def export_goals(user_id: int) -> dict:
    with get_connection() as conn:
        rows = conn.execute(f"SELECT {_GOAL_COLS} FROM nutrition_goals WHERE user_id = ? ORDER BY id", (user_id,)).fetchall()
        consent = conn.execute("SELECT consent_at FROM body_profiles WHERE user_id = ?", (user_id,)).fetchone()
        steps = conn.execute(
            "SELECT day, steps FROM food_days WHERE user_id = ? AND steps IS NOT NULL ORDER BY day", (user_id,)
        ).fetchall()
    return {
        "personal_data": {**get_profile(user_id), "consent_at": consent[0]} if consent else None,
        "nutrition_goals": [{k: v for k, v in _goal_dict(r).items() if k != "id"} for r in rows],
        "daily_steps": [{"date": r[0], "steps": r[1]} for r in steps],
    }


def delete_goals(conn, user_id: int) -> None:
    conn.execute("DELETE FROM nutrition_goals WHERE user_id = ?", (user_id,))
    conn.execute("DELETE FROM body_profiles WHERE user_id = ?", (user_id,))
