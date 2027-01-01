"""
Storico: elenco degli allenamenti, dettaglio di un allenamento e riepilogo di un mese.

Ogni allenamento si confronta con quello precedente della STESSA scheda (scelta dell'utente). Gli allenamenti senza
scheda non hanno un precedente con cui confrontarsi.
"""
from collections import Counter

from src.database import get_connection
from src.progress import (
    NO_ROUTINE,
    NO_ROUTINE_NAME,
    _by_exercise,
    _load_workouts,
    _main_kind,
    _points,
    _set_kind,
    _summary,
    _workout_volume,
)
from src.routines import list_routines

GROWTH_COUNT = 3


def _top_set(sets: list[dict]) -> dict:
    return max(sets, key=lambda s: (s["weight"], s["reps"], s["duration"] or 0))


def _load(user_id: int) -> tuple[list[dict], dict[int, str], list[dict]]:
    routines = list_routines(user_id)
    # Anche gli allenamenti senza serie: qui l'utente deve poterli vedere ed eliminare
    return routines, {r["id"]: r["name"] for r in routines}, _load_workouts(user_id, routines, include_empty=True)


def _previous(workouts: list[dict], index: int) -> dict | None:
    """L'allenamento precedente della stessa scheda, con almeno una serie."""
    routine_id = workouts[index]["routine_id"]
    if routine_id == NO_ROUTINE:
        return None
    return next((w for w in reversed(workouts[:index]) if w["routine_id"] == routine_id and w["sets"]), None)


def _volume_change(workout: dict, previous: dict | None) -> int | None:
    """Variazione percentuale del volume; None se non c'è un confronto sensato."""
    before = _workout_volume(previous) if previous else 0
    if not before or not workout["sets"]:
        return None
    return round((_workout_volume(workout) - before) / before * 100)


def _header(workout: dict, names: dict[int, str]) -> dict:
    return {
        "id": workout["id"], "start": workout["start"], "end": workout["end"] if workout["seconds"] is not None else None,
        "routine_id": workout["routine_id"], "name": names.get(workout["routine_id"], workout["split"]),
        "seconds": workout["seconds"], "sets": len(workout["sets"]), "volume": round(_workout_volume(workout), 1),
    }


def history_list(user_id: int) -> dict:
    """Tutti gli allenamenti conclusi, dal più recente: una riga ciascuno, senza le singole serie."""
    routines, names, workouts = _load(user_id)
    items = []
    last_by_routine: dict[int, dict] = {}
    for workout in workouts:
        previous = last_by_routine.get(workout["routine_id"]) if workout["routine_id"] != NO_ROUTINE else None
        top = None
        if workout["sets"]:
            # Il primo esercizio della seduta è di norma quello principale: se ne mostra la serie migliore
            first = workout["sets"][0]["name"]
            best = _top_set([s for s in workout["sets"] if s["name"].casefold() == first.casefold()])
            top = {"name": first, **{k: best[k] for k in ("weight", "reps", "duration")}}
            last_by_routine[workout["routine_id"]] = workout
        items.append({**_header(workout, names), "volume_change": _volume_change(workout, previous), "top": top})
    items.reverse()
    return {"routines": [{"id": r["id"], "name": r["name"], "active": r["active"]} for r in routines], "workouts": items}


def _compare_sets(now: list[dict], before: list[dict]) -> dict | None:
    """
    Differenza tra due esecuzioni dello stesso esercizio: prima il peso più alto; a parità, le ripetizioni (o i secondi)
    di quella serie; se anche queste sono uguali e le serie hanno gli stessi pesi, il totale delle ripetizioni.
    """
    top, old = _top_set(now), _top_set(before)
    if (_set_kind(top) == "time") != (_set_kind(old) == "time"):
        return None                                    # a tempo contro a ripetizioni: non confrontabili
    if top["weight"] != old["weight"]:
        return {"unit": "kg", "value": round(top["weight"] - old["weight"], 2)}
    unit, field = ("time", "duration") if _set_kind(top) == "time" else ("reps", "reps")
    difference = (top[field] or 0) - (old[field] or 0)
    if difference == 0 and [s["weight"] for s in now] == [s["weight"] for s in before]:
        difference = sum(s[field] or 0 for s in now) - sum(s[field] or 0 for s in before)
    return {"unit": unit, "value": difference}


def workout_detail(user_id: int, workout_id: int) -> dict | None:
    """Un allenamento con le sue serie e, per ogni esercizio, quelle della volta prima. None se non è dell'utente."""
    _, names, workouts = _load(user_id)
    index = next((i for i, w in enumerate(workouts) if w["id"] == workout_id), None)
    if index is None:
        return None
    workout, previous = workouts[index], _previous(workouts, index)
    with get_connection() as conn:
        notes = conn.execute("SELECT notes FROM workouts WHERE id = ? AND user_id = ?", (workout_id, user_id)).fetchone()[0]

    mine = _by_exercise([workout])
    old = _by_exercise([previous]) if previous else {}
    fields = ("id", "weight", "reps", "duration", "rir")
    exercises = []
    for key, sessions in mine.items():
        sets = sessions[0][1]
        before = old[key][0][1] if key in old else None
        exercises.append({
            "name": sets[0]["name"],
            "sets": [{k: s[k] for k in fields} for s in sets],
            "previous": [{k: s[k] for k in fields} for s in before] if before else None,
            "change": _compare_sets(sets, before) if before else None,
        })
    return {
        **_header(workout, names), "notes": notes or "",
        "volume_change": _volume_change(workout, previous),
        "previous_start": previous["start"] if previous else None,
        "exercises": exercises,
        "skipped": [sessions[0][1][0]["name"] for key, sessions in old.items() if key not in mine],
    }


def month_recap(user_id: int, start: str, end: str, previous_start: str, previous_end: str) -> dict:
    """
    Riepilogo di un periodo [start, end) rispetto a [previous_start, previous_end), in UTC come nel database.
    I confini li calcola il browser, che conosce il fuso dell'utente e quindi quando inizia davvero il mese.
    """
    routines, names, workouts = _load(user_id)
    workouts = [w for w in workouts if w["sets"]]
    current = [w for w in workouts if start <= w["start"] < end]
    previous = [w for w in workouts if previous_start <= w["start"] < previous_end]

    counts = Counter(w["routine_id"] for w in current)
    done = [{"id": r["id"], "name": r["name"], "count": counts[r["id"]]} for r in routines if counts[r["id"]]]
    if counts[NO_ROUTINE]:
        done.append({"id": NO_ROUTINE, "name": NO_ROUTINE_NAME, "count": counts[NO_ROUTINE]})
    done.sort(key=lambda r: -r["count"])                       # a parità resta l'ordine delle schede

    now_by, before_by = _by_exercise(current), _by_exercise(previous)
    growth = []
    for key in now_by.keys() & before_by.keys():
        kind = _main_kind(now_by[key])
        now = max((p["value"] for p in _points(now_by[key], kind)), default=0)
        before = max((p["value"] for p in _points(before_by[key], kind)), default=0)
        if before and now > before:
            growth.append({"name": now_by[key][-1][1][-1]["name"], "kind": kind, "before": before, "now": now,
                           "delta": round(now - before, 1)})
    growth.sort(key=lambda g: (-(g["now"] / g["before"]), g["name"].casefold()))
    return {"current": _summary(current), "previous": _summary(previous), "routines": done, "growth": growth[:GROWTH_COUNT]}
