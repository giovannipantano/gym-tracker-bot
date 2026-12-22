"""Progressi per scheda e per esercizio (src/progress.py)."""
from src import routines
from src.database import end_active_workout, get_connection, log_sets_batch, start_new_workout
from src.progress import _trend, exercise_progress, routine_progress, routines_overview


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
