"""Progressi per scheda e per esercizio (src/progress.py)."""
from datetime import datetime, timedelta, timezone

from src import routines, users
from src.body import save_weight
from src.database import end_active_workout, get_connection, init_db, log_sets_batch, start_new_workout
from src.progress import (
    _trend,
    exercise_progress,
    home_data,
    personal_stats,
    routine_progress,
    routines_overview,
    set_strength_exercises,
)


def _routine(uid, name, *exercises):
    return routines.create_routine(uid, name, "", [{"name": e, "muscle_group": None, "note": ""} for e in exercises])["id"]


def _workout(uid, days_ago, routine_id, split, exercises, minutes=60):
    """exercises: {nome: [(peso, reps) | dizionario della serie, ...]}"""
    w = start_new_workout(uid, split, routine_id)
    for name, sets in exercises.items():
        entries = [s if isinstance(s, dict) else {"weight": s[0], "reps": s[1], "duration": None} for s in sets]
        log_sets_batch(uid, w, name, entries)
    end_active_workout(uid, w)
    with get_connection() as conn:
        conn.execute("UPDATE workouts SET start_time = datetime('now', ?) WHERE id = ?", (f"-{days_ago} days", w))
        conn.execute("UPDATE workouts SET end_time = datetime(start_time, ?) WHERE id = ?", (f"+{minutes} minutes", w))
    return w


def _by_name(items):
    return {e["name"]: e for e in items}


def _next(uid):
    planned = home_data(uid)["next"]
    return planned and planned["id"]


def test_inactive_routines_leave_the_rotation(make_user):
    uid = make_user()
    push, pull, legs = (_routine(uid, n, "Panca") for n in ("Push", "Pull", "Legs"))
    _workout(uid, 3, push, "Push", {"Panca": [(80, 5)]})
    routines.set_active(uid, pull, False)
    assert _next(uid) == legs
    routines.set_active(uid, push, False)               # l'ultima svolta: si riparte da quella che la segue
    assert _next(uid) == legs
    routines.set_active(uid, legs, False)
    assert _next(uid) is None
    for r in (push, pull, legs):
        routines.set_active(uid, r, True)
    assert _next(uid) == pull and [r["id"] for r in home_data(uid)["routines"]] == [push, pull, legs]


def test_one_off_with_an_inactive_routine_does_not_move_the_rotation(make_user):
    uid = make_user()
    push, pull, upper = (_routine(uid, n, "Panca") for n in ("Push", "Pull", "Upper"))
    _workout(uid, 5, push, "Push", {"Panca": [(80, 5)]})
    routines.set_active(uid, upper, False)
    with get_connection() as conn:
        conn.execute("UPDATE routines SET inactive_since = datetime('now', '-3 days') WHERE id = ?", (upper,))
    _workout(uid, 1, upper, "Upper", {"Panca": [(80, 5)]})
    assert _next(uid) == pull
    routines.set_active(uid, upper, False)              # spegnerla di nuovo non sposta la data
    assert _next(uid) == pull


def test_titular_and_extra_exercises_are_separated(make_user):
    uid = make_user()
    push = _routine(uid, "Push", "Panca", "Dip")
    _workout(uid, 10, push, "Push", {"Panca": [(80, 5)], "Croci": [(20, 10)]})
    _workout(uid, 3, push, "Push", {"panca": [(85, 5)], "Croci": [(20, 10)], "Face pull": [(30, 10)]})
    data = routine_progress(uid, push, 90)
    assert [e["name"] for e in data["exercises"]] == ["Panca", "Dip"]          # ordine della scheda
    assert [(e["name"], e["done"]) for e in data["extra"]] == [("Croci", 2), ("Face pull", 1)]
    main = _by_name(data["exercises"])
    assert main["Panca"]["done"] == 2 and main["Panca"]["value"] == 99.2       # 85 * (1 + 5/30)
    assert main["Dip"]["done"] == 0 and main["Dip"]["value"] is None and main["Dip"]["points"] == []


def test_exercise_removed_from_routine_becomes_extra(make_user):
    uid = make_user()
    push = _routine(uid, "Push", "Panca", "Dip")
    _workout(uid, 3, push, "Push", {"Panca": [(80, 5)], "Dip": [(10, 8)]})
    assert routine_progress(uid, push, 90)["extra"] == []
    routines.update_routine(uid, push, "Push A", "", [{"name": "Panca", "muscle_group": None, "note": ""}])
    data = routine_progress(uid, push, 90)
    assert data["name"] == "Push A" and data["workouts"] == 1                  # rinominarla non perde lo storico
    assert [e["name"] for e in data["extra"]] == ["Dip"]


def test_exercise_shared_by_two_routines(make_user):
    uid = make_user()
    push, upper = _routine(uid, "Push", "Panca"), _routine(uid, "Upper", "Panca")
    _workout(uid, 9, push, "Push", {"Panca": [(80, 1)]})
    _workout(uid, 5, upper, "Upper", {"Panca": [(90, 1)]})
    row = routine_progress(uid, push, 90)["exercises"][0]
    assert row["done"] == 1 and row["value"] == 90 and row["points"] == [80, 90]
    data = exercise_progress(uid, "Panca", 90)
    assert [(p["routine"], p["value"]) for p in data["points"]] == [("Push", 80), ("Upper", 90)]
    assert data["recent"][0]["routine"] == "Upper"                             # dalla più recente


def test_old_workouts_are_matched_by_routine_name(make_user):
    uid = make_user()
    push = _routine(uid, "Push", "Panca")
    _workout(uid, 5, None, "push", {"Panca": [(80, 5)]})                       # importato: senza routine_id
    _workout(uid, 4, None, "Allenamento libero", {"Corsa": [{"weight": 0, "reps": 0, "duration": 600}]})
    data = routines_overview(uid, 90)
    assert data["routines"][0]["workouts"] == 1 and data["free"]["workouts"] == 1
    assert routine_progress(uid, push, 90)["exercises"][0]["done"] == 1
    free = routine_progress(uid, 0, 90)
    assert free["exercises"] == [] and [e["name"] for e in free["extra"]] == ["Corsa"]
    assert free["extra"][0]["kind"] == "time" and free["extra"][0]["suggested"] is False


def test_deleted_routine_goes_to_no_routine(make_user):
    uid = make_user()
    push = _routine(uid, "Push", "Panca")
    _workout(uid, 5, push, "Push", {"Panca": [(80, 5)]})
    routines.delete_routine(uid, push)
    assert routine_progress(uid, push, 90) is None
    assert routine_progress(uid, 0, 90)["workouts"] == 1


def test_overview_counts_and_period(make_user):
    uid = make_user()
    push = _routine(uid, "Push", "Panca", "Dip", "Military")
    _routine(uid, "Legs", "Squat")
    _workout(uid, 200, push, "Push", {"Panca": [(50, 1)]})                     # fuori dai 90 giorni
    _workout(uid, 20, push, "Push", {"Panca": [(80, 1)], "Dip": [(20, 1)]})
    _workout(uid, 10, push, "Push", {"Panca": [(85, 1)], "Dip": [(15, 1)], "Military": [(50, 1)]})
    first, legs = routines_overview(uid, 90)["routines"]
    assert first["workouts"] == 2 and first["points"] == [100, 150]
    assert first["improving"] == 1 and first["measured"] == 2                  # Military: una sola volta, non misurabile
    assert legs["workouts"] == 0 and legs["last_date"] is None and legs["measured"] == 0
    assert routines_overview(uid, 90)["free"] is None
    assert routines_overview(uid, 0)["routines"][0]["workouts"] == 3           # 0 = tutto


def test_routine_stats(make_user):
    uid = make_user()
    push = _routine(uid, "Push", "Panca")
    _workout(uid, 40, push, "Push", {"Panca": [(100, 5)] * 2})                 # periodo precedente: 1000 kg
    _workout(uid, 9, push, "Push", {"Panca": [(100, 5)] * 2}, minutes=50)
    _workout(uid, 5, push, "Push", {"Panca": [(100, 5)] * 3}, minutes=70)
    _workout(uid, 2, push, "Push", {"Panca": [(100, 5)] * 4}, minutes=60 * 24)  # dimenticato aperto
    start_new_workout(uid, "Push", push)                                       # in corso: non conta
    data = routine_progress(uid, push, 30)
    assert data["workouts"] == 3 and data["avg_volume"] == 1500 and data["volume_change"] == 50
    assert data["avg_seconds"] == 3600
    assert routine_progress(uid, push, 0)["volume_change"] is None


def test_suggestion_needs_three_times_and_last_session(make_user):
    uid = make_user()
    push = _routine(uid, "Push", "Panca")
    for days in (20, 15):
        _workout(uid, days, push, "Push", {"Panca": [(80, 5)], "Croci": [(20, 10)]})
    assert routine_progress(uid, push, 90)["extra"][0]["suggested"] is False
    _workout(uid, 10, push, "Push", {"Croci": [(20, 10)]})
    assert routine_progress(uid, push, 90)["extra"][0]["suggested"] is True
    _workout(uid, 5, push, "Push", {"Panca": [(80, 5)]})
    assert routine_progress(uid, push, 90)["extra"][0]["suggested"] is False


def test_trend():
    assert _trend([]) == {"value": None, "delta": None, "direction": None}
    assert _trend([80]) == {"value": 80, "delta": None, "direction": None}
    assert _trend([80, 84]) == {"value": 84, "delta": 4, "direction": "up"}
    assert _trend([84, 80]) == {"value": 80, "delta": -4, "direction": "down"}
    assert _trend([90, 90, 90, 96, 96, 60]) == {"value": 96, "delta": 6, "direction": "up"}   # l'ultima era leggera
    assert _trend([90, 91, 90, 85, 84, 85]) == {"value": 85, "delta": -6, "direction": "down"}
    assert _trend([100, 100.5]) == {"value": 100.5, "delta": 0, "direction": "flat"}
    assert _trend([0, 0])["direction"] == "flat"


def test_mixed_units_are_not_compared(make_user):
    uid = make_user()
    _workout(uid, 9, None, "Libero", {"Trazioni": [(0, 10)]})
    _workout(uid, 5, None, "Libero", {"Trazioni": [(10, 6), (10, 5)]})
    data = exercise_progress(uid, "trazioni", 90)
    assert data["kind"] == "kg" and [p["value"] for p in data["points"]] == [12]
    assert len(data["recent"]) == 2 and data["recent"][1]["value"] is None     # nell'elenco però si vede


def test_exercise_record_and_rir(make_user):
    uid = make_user()
    _workout(uid, 120, None, "Libero", {"Squat": [(140, 1)]})
    _workout(uid, 5, None, "Libero", {"Squat": [
        {"weight": 100, "reps": 5, "duration": None, "rir": 0}, {"weight": 100, "reps": 6, "duration": None, "rir": 3},
        {"weight": 100, "reps": 4, "duration": None}]})
    data = exercise_progress(uid, "Squat", 30)
    assert data["record"]["value"] == 140 and data["max_weight"]["weight"] == 140     # di sempre
    assert data["avg_rir"] == 1.5                                              # 0 conta, le serie senza RIR no
    assert data["points"][0]["value"] == 120 and data["points"][0]["volume"] == 1500
    empty = exercise_progress(uid, "Mai fatto", 30)
    assert empty["points"] == [] and empty["record"] is None and empty["avg_rir"] is None


def test_progress_is_isolated_between_users(make_user):
    a, b = make_user(), make_user()
    push = _routine(a, "Push", "Panca")
    _workout(a, 3, push, "Push", {"Panca": [(80, 5)]})
    _workout(a, 2, None, "Libero", {"Curl": [(20, 5)]})
    assert routine_progress(b, push, 90) is None
    assert routines_overview(b, 90) == {"days": 90, "routines": [], "free": None}
    assert routine_progress(b, 0, 90)["workouts"] == 0
    assert exercise_progress(b, "Panca", 0)["recent"] == []


# --- Statistiche personali --------------------------------------------------------------
def _today():
    return datetime.now(timezone.utc).date()


def _weight(uid, days_ago, kg):
    save_weight(uid, kg, (_today() - timedelta(days=days_ago)).isoformat())


def test_personal_summary_and_previous_period(make_user):
    uid = make_user()
    _workout(uid, 40, None, "Libero", {"Panca": [(100, 5)]})
    _workout(uid, 5, None, "Libero", {"Panca": [(100, 5)] * 2}, minutes=30)
    _workout(uid, 2, None, "Libero", {"Panca": [(100, 5)] * 2}, minutes=60 * 24)      # dimenticato aperto
    data = personal_stats(uid, 30)
    assert data["current"] == {"workouts": 2, "seconds": 1800, "volume": 2000, "sets": 4}
    assert data["previous"]["workouts"] == 1 and data["previous"]["volume"] == 500
    everything = personal_stats(uid, 0)
    assert everything["previous"] is None and everything["current"]["workouts"] == 3


def test_personal_weeks(make_user):
    uid = make_user()
    _workout(uid, 8, None, "Libero", {"Panca": [(100, 1)]})
    _workout(uid, 1, None, "Libero", {"Panca": [(110, 1)]})
    _workout(uid, 200, None, "Libero", {"Panca": [(150, 1)]})                         # fuori dalle 12 settimane
    _weight(uid, 0, 80)
    _weight(uid, 6, 82)
    _weight(uid, -1, 81)                                                              # «domani» per il fuso orario
    weeks = personal_stats(uid, 30)["weeks"]
    assert len(weeks) == 12 and weeks[-1]["end"] == _today().isoformat()
    assert [w["volume"] for w in weeks[-3:]] == [0, 100, 110] and weeks[-1]["workouts"] == 1
    assert weeks[-1]["weight"] == 81 and weeks[-2]["weight"] is None
    assert [w["strength"] for w in weeks[-3:]] == [None, 100, 110]


def test_strength_index_ignores_new_exercises_and_light_days(make_user):
    uid = make_user()
    _workout(uid, 15, None, "Libero", {"Panca": [(100, 1)]})
    _workout(uid, 8, None, "Libero", {"Panca": [(60, 1)], "Curl": [(20, 1)]})         # seduta leggera + esercizio nuovo
    _workout(uid, 1, None, "Libero", {"Curl": [(22, 1)], "Plank": [{"weight": 0, "reps": 0, "duration": 60}]})
    assert [w["strength"] for w in personal_stats(uid, 30)["weeks"][-3:]] == [100, 100, 104.9]   # radice di 1,00 * 1,10


def test_relative_strength_automatic_and_custom(make_user):
    uid = make_user()
    _workout(uid, 200, None, "Libero", {"Stacco": [(200, 1)]})                        # vecchio: in fondo
    _workout(uid, 3, None, "Libero", {"Squat": [(120, 1)], "Panca": [(100, 1)], "Curl": [(20, 1)], "Military": [(60, 1)],
                                      "Plank": [{"weight": 0, "reps": 0, "duration": 60}]})
    before = personal_stats(uid, 30)["relative"]
    assert before["weight"] is None and before["exercises"][0]["ratio"] is None
    _weight(uid, 2, 79)
    _weight(uid, 0, 81)
    data = personal_stats(uid, 30)["relative"]
    assert data["weight"]["kg"] == 80 and data["custom"] is False
    assert [(e["name"], e["ratio"]) for e in data["exercises"]] == [("Squat", 1.5), ("Panca", 1.25), ("Military", 0.75)]
    assert [o["name"] for o in data["options"]] == ["Squat", "Panca", "Military", "Curl", "Stacco"]

    assert set_strength_exercises(uid, ["curl", "Stacco"]) is True
    data = personal_stats(uid, 30)["relative"]
    assert data["custom"] is True and [e["name"] for e in data["exercises"]] == ["Curl", "Stacco"]
    assert users.export_user_data(uid)["account"]["strength_exercises"] == ["curl", "Stacco"]
    assert set_strength_exercises(uid, ["Plank"]) is False and set_strength_exercises(uid, ["Mai fatto"]) is False
    assert set_strength_exercises(uid, []) is True
    assert personal_stats(uid, 30)["relative"]["custom"] is False


def test_personal_stats_are_isolated(make_user):
    a, b = make_user(), make_user()
    _workout(a, 3, None, "Libero", {"Panca": [(100, 1)]})
    _weight(a, 0, 80)
    assert set_strength_exercises(a, ["Panca"]) is True and set_strength_exercises(b, ["Panca"]) is False
    data = personal_stats(b, 30)
    assert data["current"]["workouts"] == 0 and data["relative"]["options"] == [] and data["relative"]["weight"] is None
    assert all(w["weight"] is None and w["strength"] is None and w["volume"] == 0 for w in data["weeks"])


def test_migration_adds_strength_exercises(make_user):
    uid = make_user()
    with get_connection() as conn:
        conn.execute("ALTER TABLE users DROP COLUMN strength_exercises")
    init_db()
    assert personal_stats(uid, 30)["relative"]["custom"] is False


# --- Schermata iniziale -------------------------------------------------------------------
def test_home_next_routine_follows_the_order(make_user):
    uid = make_user()
    assert home_data(uid) == {"routines": [], "next": None, "workouts": []}
    push, pull, legs = _routine(uid, "Push", "Panca"), _routine(uid, "Pull", "Trazioni"), _routine(uid, "Legs", "Squat")
    assert home_data(uid)["next"] == {"id": push, "after": None}
    _workout(uid, 9, push, "Push", {"Panca": [(80, 5)]})
    assert home_data(uid)["next"] == {"id": pull, "after": "Push"}
    _workout(uid, 5, None, "Allenamento libero", {"Corsa": [(0, 10)]})               # non sposta il giro
    assert home_data(uid)["next"]["id"] == pull
    _workout(uid, 3, legs, "Legs", {"Squat": [(100, 5)]})
    assert home_data(uid)["next"] == {"id": push, "after": "Legs"}                   # dopo l'ultima si ricomincia
    assert routines.reorder_routines(uid, [legs, pull, push]) is True
    assert home_data(uid)["next"] == {"id": pull, "after": "Legs"}


def test_home_routines_and_calendar(make_user):
    uid = make_user()
    push = _routine(uid, "Push", "Panca", "Plank", "Dip")
    plank = [{"weight": 0, "reps": 0, "duration": d} for d in (60, 45)]
    _workout(uid, 500, None, "Vecchio", {"Panca": [(100, 5)]})                        # fuori dal calendario
    _workout(uid, 9, push, "Push", {"Panca": [(90, 5)]}, minutes=40)
    _workout(uid, 2, push, "Push", {"Panca": [(80, 6), (70, 9)], "Plank": plank}, minutes=60)
    _workout(uid, 1, None, "Allenamento libero", {"Curl": [(20, 10)]}, minutes=60 * 24)
    data = home_data(uid)
    routine = data["routines"][0]
    assert routine["minutes"] == 50 and routine["last_start"] is not None
    assert [e["last"] for e in routine["exercises"]] == [
        {"weight": 80, "reps": 6, "duration": None}, {"weight": 0, "reps": 0, "duration": 60}, None]
    assert [(w["name"], w["routine_id"], w["minutes"], w["sets"]) for w in data["workouts"]] == [
        ("Push", push, 40, 1), ("Push", push, 60, 4), ("Allenamento libero", 0, None, 1)]


def test_home_is_isolated(make_user):
    a, b = make_user(), make_user()
    _workout(a, 1, _routine(a, "Push", "Panca"), "Push", {"Panca": [(80, 5)]})
    assert home_data(b) == {"routines": [], "next": None, "workouts": []}
