"""
Progressi per scheda e per esercizio, statistiche personali (tab Progressi) e schermata iniziale.

Come leggere i dati:
- «titolari» sono gli esercizi che la scheda contiene ADESSO; tutto il resto che è stato registrato durante
  gli allenamenti di quella scheda è «fuori scheda» (anche un esercizio tolto dalla scheda in seguito).
- valore e andamento di un esercizio tengono conto di TUTTE le schede in cui viene svolto.
- contano solo gli allenamenti conclusi e con almeno una serie.
"""
import json
import math
from collections import Counter
from datetime import date, datetime, timedelta, timezone

from src import goals, nutrition
from src.body import list_weights
from src.database import MAX_PLAUSIBLE_WORKOUT_SECONDS, get_connection
from src.routines import list_routines

NO_ROUTINE = 0                    # id convenzionale degli allenamenti senza scheda (liberi o di schede eliminate)
NO_ROUTINE_NAME = "Senza scheda"
SPARK_POINTS = 12                 # punti dei mini grafici
RECENT_SESSIONS = 5               # sedute usate per la durata media di una scheda
MAX_LISTED_SESSIONS = 200         # volte elencate nella pagina di un esercizio
SUGGEST_AFTER = 3                 # volte dopo le quali un esercizio fuori scheda viene proposto come titolare
FLAT_THRESHOLD = 0.01             # sotto l'1% di variazione l'andamento è «stabile»
WEEKS = 12                        # settimane del grafico peso + allenamento
STRENGTH_WINDOW_DAYS = 21         # finestra del livello di forza di un esercizio
FOOD_MIN_DAYS = 3                 # giorni completi necessari perché la media di una settimana conti
RELATIVE_COUNT = 3                # esercizi mostrati in «forza rispetto al peso»
RELATIVE_WINDOW_DAYS = 90
CALENDAR_DAYS = 400               # calendario della schermata iniziale: un anno abbondante


def _key(name: str) -> str:
    """Stesso esercizio anche se cambiano maiuscole o spazi."""
    return " ".join(name.split()).casefold()


def _load_workouts(user_id: int, routines: list[dict], include_empty: bool = False) -> list[dict]:
    """Allenamenti conclusi dell'utente, dal più vecchio, ciascuno con le sue serie e la sua scheda.
    Quelli senza serie servono solo allo storico: le statistiche li ignorano."""
    ids = {r["id"] for r in routines}
    by_name = {_key(r["name"]): r["id"] for r in routines}
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT id, start_time, end_time, routine_id, split_name,
                   CAST(strftime('%s', end_time) AS INTEGER) - CAST(strftime('%s', start_time) AS INTEGER)
            FROM workouts
            WHERE user_id = ? AND is_active = 0
            ORDER BY start_time, id
        """, (user_id,)).fetchall()
        set_rows = conn.execute("""
            SELECT s.workout_id, s.id, s.exercise_name, s.weight, s.reps, s.duration_seconds, s.rir
            FROM sets s JOIN workouts w ON w.id = s.workout_id
            WHERE w.user_id = ? AND w.is_active = 0
            ORDER BY s.id
        """, (user_id,)).fetchall()

    sets_by_workout: dict[int, list[dict]] = {}
    for workout_id, set_id, name, weight, reps, duration, rir in set_rows:
        sets_by_workout.setdefault(workout_id, []).append({
            "id": set_id, "name": " ".join(name.split()), "weight": weight or 0, "reps": reps or 0,
            "duration": duration, "rir": rir,
        })

    workouts = []
    for workout_id, start, end, routine_id, split, seconds in rows:
        if workout_id not in sets_by_workout and not include_empty:
            continue
        if routine_id not in ids:
            # Allenamenti della vecchia versione (o di una scheda poi ricreata): vale il nome della scheda
            routine_id = by_name.get(_key(split), NO_ROUTINE)
        if seconds is not None and not 0 <= seconds <= MAX_PLAUSIBLE_WORKOUT_SECONDS:
            seconds = None        # allenamento dimenticato aperto: durata senza significato
        workouts.append({
            "id": workout_id, "start": start, "end": end, "routine_id": routine_id, "split": split, "seconds": seconds,
            "sets": sets_by_workout.get(workout_id, []),
        })
    return workouts


def _between(workouts: list[dict], days: int, offset_days: int = 0) -> list[dict]:
    """Allenamenti nella finestra (adesso - offset - days, adesso - offset]. days = 0: tutti."""
    if not days:
        return workouts
    now = datetime.now(timezone.utc)
    start, end = ((now - timedelta(days=d)).strftime("%Y-%m-%d %H:%M:%S") for d in (days + offset_days, offset_days))
    return [w for w in workouts if start < w["start"] <= end]


def _by_exercise(workouts: list[dict]) -> dict[str, list[tuple[dict, list[dict]]]]:
    """Per ogni esercizio, le coppie (allenamento, serie di quell'esercizio) in ordine cronologico."""
    result: dict[str, list] = {}
    for workout in workouts:
        grouped: dict[str, list[dict]] = {}
        for s in workout["sets"]:
            grouped.setdefault(_key(s["name"]), []).append(s)
        for key, sets in grouped.items():
            result.setdefault(key, []).append((workout, sets))
    return result


def _set_kind(s: dict) -> str:
    if s["duration"] is not None:
        return "time"
    return "kg" if s["weight"] > 0 else "reps"


def _main_kind(sessions: list) -> str:
    """
    Unità dell'esercizio: kg (1RM stimato), secondi o ripetizioni. Chi mescola serie a corpo libero e zavorrate
    ha due unità non confrontabili: si usa quella con più serie e le altre restano fuori dal grafico.
    """
    counts = Counter(_set_kind(s) for _, sets in sessions for s in sets)
    return max(("kg", "time", "reps"), key=lambda kind: counts[kind])   # a parità vince la prima


def _set_value(s: dict, kind: str) -> float:
    if kind == "time":
        return s["duration"]
    if kind == "reps":
        return s["reps"]
    # Epley, come nel resto dell'app: a 1 ripetizione il massimale coincide con il carico
    return s["weight"] if s["reps"] <= 1 else round(s["weight"] * (1 + s["reps"] / 30), 1)


def _points(sessions: list, kind: str) -> list[dict]:
    points = []
    for workout, sets in sessions:
        useful = [s for s in sets if _set_kind(s) == kind]
        if not useful:
            continue
        points.append({
            "date": workout["start"][:10],
            "routine_id": workout["routine_id"],
            "value": max(_set_value(s, kind) for s in useful),
            "volume": round(sum(s["weight"] * s["reps"] for s in useful), 1),
            "max_weight": max(s["weight"] for s in useful),
        })
    return points


def _trend(values: list[float]) -> dict:
    """
    Livello attuale e variazione nel periodo. Il livello è il MIGLIORE delle ultime 3 volte e si confronta con il
    migliore delle prime 3 (meno, se le volte sono poche): una seduta leggera o storta non sembra così un calo.
    """
    if len(values) < 2:
        return {"value": values[-1] if values else None, "delta": None, "direction": None}
    n = min(3, len(values) // 2)
    before, now = max(values[:n]), max(values[-n:])
    delta = round(now - before, 1)
    if delta == 0 or abs(delta) < FLAT_THRESHOLD * before:
        return {"value": now, "delta": 0, "direction": "flat"}
    return {"value": now, "delta": delta, "direction": "up" if delta > 0 else "down"}


def _exercise_summary(name: str, sessions: list) -> dict:
    kind = _main_kind(sessions)
    values = [p["value"] for p in _points(sessions, kind)]
    return {
        "name": name, "kind": kind, "points": values[-SPARK_POINTS:], **_trend(values),
    }


def _workout_volume(workout: dict) -> float:
    return sum(s["weight"] * s["reps"] for s in workout["sets"])


def _titular(routine: dict) -> dict[str, str]:
    """Esercizi della scheda, senza doppioni e nell'ordine della scheda: chiave -> nome."""
    result: dict[str, str] = {}
    for exercise in routine["exercises"]:
        result.setdefault(_key(exercise["name"]), exercise["name"])
    return result


def routines_overview(user_id: int, days: int) -> dict:
    """Una riga per scheda (nell'ordine delle schede) più, se esistono, gli allenamenti senza scheda."""
    routines = list_routines(user_id)
    everything = _load_workouts(user_id, routines)
    period = _between(everything, days)
    exercises = _by_exercise(period)

    result = []
    for routine in routines:
        directions = [
            _exercise_summary(name, exercises[key])["direction"]
            for key, name in _titular(routine).items() if key in exercises
        ]
        measured = [d for d in directions if d is not None]
        ever = [w for w in everything if w["routine_id"] == routine["id"]]
        mine = [w for w in period if w["routine_id"] == routine["id"]]
        result.append({
            "id": routine["id"], "name": routine["name"], "active": routine["active"], "workouts": len(mine),
            "last_date": ever[-1]["start"][:10] if ever else None,
            "improving": measured.count("up"), "measured": len(measured),
            "points": [round(_workout_volume(w), 1) for w in mine][-SPARK_POINTS:],
        })

    free_ever = [w for w in everything if w["routine_id"] == NO_ROUTINE]
    free = None
    if free_ever:
        free = {
            "id": NO_ROUTINE, "name": NO_ROUTINE_NAME, "last_date": free_ever[-1]["start"][:10],
            "workouts": sum(w["routine_id"] == NO_ROUTINE for w in period),
        }
    return {"days": days, "routines": result, "free": free}


def routine_progress(user_id: int, routine_id: int, days: int) -> dict | None:
    """Statistiche di una scheda e dei suoi esercizi. None se la scheda non è dell'utente."""
    routines = list_routines(user_id)
    routine = next((r for r in routines if r["id"] == routine_id), None)
    if routine is None and routine_id != NO_ROUTINE:
        return None

    everything = _load_workouts(user_id, routines)
    period = _between(everything, days)
    mine = [w for w in period if w["routine_id"] == routine_id]
    exercises = _by_exercise(period)          # tutte le schede: per valori e andamento
    here = _by_exercise(mine)                 # solo questa scheda: per «fatto N su M»
    last = _by_exercise(mine[-1:])

    titular = _titular(routine) if routine else {}
    main = [
        {**_exercise_summary(name, exercises.get(key, [])), "done": len(here.get(key, []))}
        for key, name in titular.items()
    ]
    extra = [
        {
            **_exercise_summary(sessions[-1][1][-1]["name"], exercises[key]), "done": len(sessions),
            "suggested": routine is not None and len(sessions) >= SUGGEST_AFTER and key in last,
        }
        for key, sessions in here.items() if key not in titular
    ]
    extra.sort(key=lambda e: (-e["done"], e["name"].casefold()))

    def average_volume(workouts):
        return sum(map(_workout_volume, workouts)) / len(workouts) if workouts else 0

    before = [w for w in _between(everything, days, offset_days=days) if w["routine_id"] == routine_id] if days else []
    volume, volume_before = average_volume(mine), average_volume(before)
    durations = [w["seconds"] for w in mine if w["seconds"] is not None]
    return {
        "id": routine_id, "name": routine["name"] if routine else NO_ROUTINE_NAME, "days": days,
        "workouts": len(mine),
        "avg_volume": round(volume),
        "volume_change": round((volume - volume_before) / volume_before * 100) if mine and volume_before else None,
        "avg_seconds": round(sum(durations) / len(durations)) if durations else None,
        "exercises": main, "extra": extra,
    }


def exercise_progress(user_id: int, name: str, days: int) -> dict:
    """Andamento di un esercizio in tutte le schede nel periodo; record ed elenco delle volte sono di sempre."""
    routines = list_routines(user_id)
    names = {r["id"]: r["name"] for r in routines}
    everything = _load_workouts(user_id, routines)
    key = _key(name)
    ever = _by_exercise(everything).get(key, [])
    sessions = _by_exercise(_between(everything, days)).get(key, [])
    kind = _main_kind(sessions or ever)

    points = [{**p, "routine": names.get(p["routine_id"], NO_ROUTINE_NAME)} for p in _points(sessions, kind)]
    ever_points = _points(ever, kind)
    record = max(ever_points, key=lambda p: p["value"], default=None)       # a parità, la prima volta
    heaviest = max((s for _, sets in ever for s in sets if s["weight"] > 0),
                   key=lambda s: (s["weight"], s["reps"]), default=None)
    rirs = [s["rir"] for _, sets in sessions for s in sets if s["rir"] is not None]   # 0 è un valore valido

    recent = []
    for workout, sets in reversed(ever[-MAX_LISTED_SESSIONS:]):
        values = [_set_value(s, kind) for s in sets if _set_kind(s) == kind]
        recent.append({
            "date": workout["start"][:10], "routine": names.get(workout["routine_id"], NO_ROUTINE_NAME),
            "value": max(values) if values else None,
            "sets": [{k: s[k] for k in ("weight", "reps", "duration", "rir")} for s in sets],
        })
    return {
        "name": " ".join(name.split()), "kind": kind, "days": days, "points": points,
        **_trend([p["value"] for p in points]),
        "record": {"value": record["value"], "date": record["date"]} if record else None,
        "max_weight": {k: heaviest[k] for k in ("weight", "reps", "duration")} if heaviest else None,
        "avg_rir": round(sum(rirs) / len(rirs), 1) if rirs else None,
        "recent": recent,
    }

# ---------------------------------------------------------------------------
# Statistiche personali: riepilogo, ultime 12 settimane con il peso corporeo, forza rispetto al peso
# ---------------------------------------------------------------------------

def _summary(workouts: list[dict]) -> dict:
    return {
        "workouts": len(workouts),
        "seconds": sum(w["seconds"] or 0 for w in workouts),
        "volume": round(sum(map(_workout_volume, workouts)), 1),
        "sets": sum(len(w["sets"]) for w in workouts),
    }


def _days_ago(iso: str, today: date) -> int:
    # Mai negativo: nei fusi orari davanti a UTC la data di una pesata può essere già «domani»
    return max(0, (today - date.fromisoformat(iso[:10])).days)


def _strength_index(workouts: list[dict], today: date) -> list[float | None]:
    """
    Forza media settimana per settimana, con la prima settimana disponibile = 100.
    Il livello di un esercizio in una settimana è il miglior 1RM stimato dei 21 giorni che finiscono in quella
    settimana (una seduta leggera non conta come un calo). Tra una settimana e l'altra si fa la media (geometrica)
    delle variazioni dei soli esercizi presenti in entrambe: aggiungerne uno nuovo non sposta l'indice.
    """
    window = WEEKS * 7 + STRENGTH_WINDOW_DAYS
    recent = [w for w in workouts if _days_ago(w["start"], today) < window]
    levels: list[dict[str, float]] = [{} for _ in range(WEEKS)]                 # indice 0 = settimana più vecchia
    for key, sessions in _by_exercise(recent).items():
        if _main_kind(sessions) != "kg":
            continue
        for point in _points(sessions, "kg"):
            ago = _days_ago(point["date"], today)
            for week in range(WEEKS):
                end = (WEEKS - 1 - week) * 7
                if end <= ago < end + STRENGTH_WINDOW_DAYS:
                    levels[week][key] = max(levels[week].get(key, 0), point["value"])

    index: list[float | None] = []
    current = None
    for week, level in enumerate(levels):
        if current is None:
            current = 100.0 if level else None
        else:
            common = [k for k in level if k in levels[week - 1]]
            if common:
                current *= math.exp(sum(math.log(level[k] / levels[week - 1][k]) for k in common) / len(common))
        index.append(None if current is None else round(current, 1))
    return index


def _strength_changes(workouts: list[dict], today: date) -> list[float | None]:
    """
    Di quanto è cambiata la forza (%) in ogni singola settimana: ogni esercizio si confronta con la volta prima, se era
    nelle 3 settimane precedenti. A differenza dell'indice reagisce subito: serve per il confronto con quello che si è mangiato.
    """
    levels: dict[str, dict[int, float]] = {}                                     # esercizio -> {settimana: livello}
    for key, sessions in _by_exercise(workouts).items():
        if _main_kind(sessions) != "kg":
            continue
        for point in _points(sessions, "kg"):
            week = WEEKS - 1 - _days_ago(point["date"], today) // 7               # negativo: prima delle 12 settimane
            if week >= -3:
                own = levels.setdefault(key, {})
                own[week] = max(own.get(week, 0), point["value"])
    result: list[float | None] = []
    for week in range(WEEKS):
        changes = []
        for own in levels.values():
            before = next((own[w] for w in range(week - 1, week - 4, -1) if w in own), None)
            if week in own and before:
                changes.append(math.log(own[week] / before))
        result.append(round((math.exp(sum(changes) / len(changes)) - 1) * 100, 2) if changes else None)
    return result


def _weekly_food(user_id: int, today: date) -> list[dict]:
    """Calorie e carboidrati al giorno di ogni settimana, dai soli giorni completi, con l'obiettivo di quegli stessi giorni."""
    first = today - timedelta(days=WEEKS * 7 - 1)
    days = nutrition.complete_days(user_id, first.isoformat())
    planned = goals.goals_by_day(user_id, list(days))
    result = []
    for week in range(WEEKS):
        end = (WEEKS - 1 - week) * 7
        mine = [d for d in days if end <= _days_ago(d, today) < end + 7]
        enough, aims = len(mine) >= FOOD_MIN_DAYS, [planned[d] for d in mine if d in planned]
        goal = enough and len(aims) == len(mine)
        result.append({
            "days": len(mine),
            **{key: round(sum(days[d][key] for d in mine) / len(mine)) if enough else None for key in ("kcal", "carbs")},
            **{f"{key}_goal": round(sum(g[key] for g in aims) / len(aims)) if goal else None for key in ("kcal", "carbs")},
        })
    return result


def _weekly(user_id: int, workouts: list[dict], weights: list[dict], today: date) -> list[dict]:
    """Ultime 12 settimane, dalla più vecchia. Ogni «settimana» sono 7 giorni e l'ultima finisce oggi (è sempre intera)."""
    strength, changes, food = _strength_index(workouts, today), _strength_changes(workouts, today), _weekly_food(user_id, today)
    result = []
    for week in range(WEEKS):
        end = (WEEKS - 1 - week) * 7
        mine = [w for w in workouts if end <= _days_ago(w["start"], today) < end + 7]
        kilos = [w["weight_kg"] for w in weights if end <= _days_ago(w["date"], today) < end + 7]
        result.append({
            "end": (today - timedelta(days=end)).isoformat(),
            "volume": round(sum(map(_workout_volume, mine))),
            "workouts": len(mine),
            "strength": strength[week],
            "strength_change": changes[week],
            "weight": round(sum(kilos) / len(kilos), 1) if kilos else None,
            **food[week],
        })
    return result


def _saved_strength_exercises(user_id: int) -> list[str]:
    with get_connection() as conn:
        row = conn.execute("SELECT strength_exercises FROM users WHERE id = ?", (user_id,)).fetchone()
    return json.loads(row[0]) if row and row[0] else []


def _relative_strength(user_id: int, workouts: list[dict], weights: list[dict], today: date) -> dict:
    """1RM stimato diviso il peso corporeo, per i tre esercizi scelti dall'utente o, se non ha scelto, per i più pesanti."""
    levels = {}
    for key, sessions in _by_exercise(workouts).items():
        if _main_kind(sessions) != "kg":
            continue
        points = _points(sessions, "kg")
        recent = [p for p in points if _days_ago(p["date"], today) < RELATIVE_WINDOW_DAYS]
        levels[key] = {
            "name": sessions[-1][1][-1]["name"], "recent": bool(recent),
            "value": _trend([p["value"] for p in recent or points])["value"],
        }
    # Prima gli esercizi svolti di recente: un massimale di un anno fa non descrive la forza di oggi
    options = sorted(levels.items(), key=lambda item: (not item[1]["recent"], -item[1]["value"]))
    chosen = [_key(name) for name in _saved_strength_exercises(user_id)]
    chosen = [key for key in chosen if key in levels]        # un esercizio può sparire (serie eliminate)
    keys = chosen or [key for key, _ in options[:RELATIVE_COUNT]]

    weight = None
    if weights:
        last = date.fromisoformat(weights[-1]["date"])
        kilos = [w["weight_kg"] for w in weights if (last - date.fromisoformat(w["date"])).days < 7]
        weight = {"kg": round(sum(kilos) / len(kilos), 1), "date": weights[-1]["date"]}
    return {
        "custom": bool(chosen),
        "weight": weight,
        "exercises": [
            {"name": levels[k]["name"], "value": levels[k]["value"],
             "ratio": round(levels[k]["value"] / weight["kg"], 2) if weight else None}
            for k in keys
        ],
        "options": [{"name": o["name"], "value": o["value"]} for _, o in options],
    }


def personal_stats(user_id: int, days: int) -> dict:
    everything = _load_workouts(user_id, list_routines(user_id))
    weights = list_weights(user_id)
    today = datetime.now(timezone.utc).date()
    return {
        "days": days,
        "current": _summary(_between(everything, days)),
        "previous": _summary(_between(everything, days, offset_days=days)) if days else None,
        "weeks": _weekly(user_id, everything, weights, today),
        "relative": _relative_strength(user_id, everything, weights, today),
    }


def set_strength_exercises(user_id: int, names: list[str]) -> bool:
    """Salva gli esercizi della «forza rispetto al peso»; lista vuota = scelta automatica. False se uno non è valido."""
    everything = _load_workouts(user_id, list_routines(user_id))
    valid = {key for key, sessions in _by_exercise(everything).items() if _main_kind(sessions) == "kg"}
    unique = {_key(name): " ".join(name.split()) for name in names}
    if len(unique) > RELATIVE_COUNT or not unique.keys() <= valid:
        return False
    with get_connection() as conn:
        conn.execute(
            "UPDATE users SET strength_exercises = ? WHERE id = ?",
            (json.dumps(list(unique.values()), ensure_ascii=False) if unique else None, user_id)
        )
    return True

# ---------------------------------------------------------------------------
# Schermata iniziale
# ---------------------------------------------------------------------------

def _next_routine(routines: list[dict], workouts: list[dict]) -> dict | None:
    """
    La prima scheda attiva che segue, nell'ordine dell'utente, l'ultima svolta. Non spostano il giro gli allenamenti liberi
    e quelli fatti «solo per oggi» con una scheda già disattivata.
    """
    active = [r for r in routines if r["active"]]
    if not active:
        return None
    since = {r["id"]: r["inactive_since"] for r in routines}
    order = [r["id"] for r in routines]
    last = next((w["routine_id"] for w in reversed(workouts) if w["routine_id"] in since
                 and not (since[w["routine_id"]] and w["start"] > since[w["routine_id"]])), None)
    if last is None:
        return {"id": active[0]["id"], "after": None}
    index = order.index(last)
    following = routines[index + 1:] + routines[:index + 1]
    return {"id": next(r["id"] for r in following if r["active"]), "after": routines[index]["name"]}


def _coach_line(plan: dict | None) -> dict | None:
    """Il consiglio in breve: la prima serie pesante, prima e adesso."""
    if plan is None:
        return None
    first = next(s for s in plan["sets"] if s["role"] == "main")
    return {
        "last": {k: first["last"][k] for k in ("weight", "reps", "duration")},
        "next": {k: first[k] for k in ("weight", "reps", "duration")},
        **{k: plan[k] for k in ("action", "tag", "why", "detail")},
    }


def home_data(user_id: int) -> dict:
    """Schede con i carichi dell'ultima volta, scheda in programma e allenamenti dell'ultimo anno per il calendario."""
    from src.coach import Coach     # qui e non in alto: coach.py usa le funzioni di questo file

    routines = list_routines(user_id)
    names = {r["id"]: r["name"] for r in routines}
    workouts = _load_workouts(user_id, routines)
    by_exercise = _by_exercise(workouts)
    coach = Coach(user_id, routines, by_exercise)

    result = []
    for routine in routines:
        mine = [w for w in workouts if w["routine_id"] == routine["id"]]
        seconds = [w["seconds"] for w in mine[-RECENT_SESSIONS:] if w["seconds"]]
        exercises = []
        for key, name in _titular(routine).items():
            sessions = by_exercise.get(key)
            top = max(sessions[-1][1], key=lambda s: (s["weight"], s["reps"], s["duration"] or 0)) if sessions else None
            exercises.append({
                "name": name, "last": {k: top[k] for k in ("weight", "reps", "duration")} if top else None,
                "coach": _coach_line(coach.plan(name)),
            })
        result.append({
            "id": routine["id"], "name": routine["name"], "active": routine["active"], "exercises": exercises,
            "minutes": max(1, round(sum(seconds) / len(seconds) / 60)) if seconds else None,
            "last_start": mine[-1]["start"] if mine else None,
        })

    return {
        "routines": result,
        "next": _next_routine(routines, workouts),
        "workouts": [
            {
                "start": w["start"], "routine_id": w["routine_id"], "name": names.get(w["routine_id"], w["split"]),
                "minutes": None if w["seconds"] is None else max(1, round(w["seconds"] / 60)),
                "sets": len(w["sets"]), "volume": round(_workout_volume(w), 1),
            }
            for w in _between(workouts, CALENDAR_DAYS)
        ],
    }
