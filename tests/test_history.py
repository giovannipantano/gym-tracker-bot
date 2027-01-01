"""Storico: elenco, dettaglio con il confronto e riepilogo del mese (src/history.py)."""
from datetime import datetime, timedelta, timezone

from src import routines
from src.database import end_active_workout, get_connection, log_sets_batch, set_workout_notes, start_new_workout
from src.history import history_list, month_recap, workout_detail
from src.progress import exercise_progress


def _routine(uid, name="Push"):
    return routines.create_routine(uid, name, "", [{"name": "Panca", "muscle_group": None, "note": ""}])["id"]


def _workout(uid, days_ago, routine_id, exercises, split="Push", minutes=60):
    w = start_new_workout(uid, split, routine_id)
    for name, sets in exercises.items():
        log_sets_batch(uid, w, name, [s if isinstance(s, dict) else {"weight": s[0], "reps": s[1]} for s in sets])
    end_active_workout(uid, w)
    with get_connection() as conn:
        conn.execute("UPDATE workouts SET start_time = datetime('now', ?) WHERE id = ?", (f"-{days_ago} days", w))
        conn.execute("UPDATE workouts SET end_time = datetime(start_time, ?) WHERE id = ?", (f"+{minutes} minutes", w))
    return w


def _change(uid, workout_id):
    return {e["name"]: e["change"] for e in workout_detail(uid, workout_id)["exercises"]}


def test_list_compares_with_the_same_routine(make_user):
    uid = make_user()
    push, pull = _routine(uid), _routine(uid, "Pull")
    first = _workout(uid, 9, push, {"Panca": [(100, 5)] * 2})
    _workout(uid, 6, pull, {"Panca": [(10, 5)]}, "Pull")
    empty = _workout(uid, 5, push, {})                                    # non fa da confronto, ma si vede
    last = _workout(uid, 3, push, {"Panca": [(100, 5), (110, 5)], "Croci": [(20, 10)]})
    free = _workout(uid, 1, None, {"Curl": [(20, 10)]}, "Allenamento libero")
    start_new_workout(uid, "Push", push)                                 # in corso: non compare
    data = history_list(uid)
    assert [w["id"] for w in data["workouts"]][:3] == [free, last, empty]
    by_id = {w["id"]: w for w in data["workouts"]}
    assert len(by_id) == 5 and by_id[last]["volume"] == 1250 and by_id[last]["volume_change"] == 25
    assert by_id[last]["top"] == {"name": "Panca", "weight": 110, "reps": 5, "duration": None}
    assert by_id[first]["volume_change"] is None and by_id[free]["volume_change"] is None
    assert by_id[empty]["volume_change"] is None and by_id[empty]["top"] is None and by_id[empty]["sets"] == 0
    assert by_id[free]["name"] == "Allenamento libero" and by_id[free]["routine_id"] == 0


def test_detail_with_previous(make_user):
    uid = make_user()
    push = _routine(uid)
    _workout(uid, 9, push, {"Panca": [(80, 6), (70, 9)], "Dip": [(0, 8)]})
    wid = _workout(uid, 2, push, {"panca": [(82.5, 6), (70, 9)], "Croci": [(20, 12)]})
    set_workout_notes(uid, wid, "bene")
    data = workout_detail(uid, wid)
    assert data["notes"] == "bene" and data["previous_start"] is not None and data["skipped"] == ["Dip"]
    panca, croci = data["exercises"]
    assert panca["change"] == {"unit": "kg", "value": 2.5} and [s["weight"] for s in panca["previous"]] == [80, 70]
    assert panca["sets"][0]["id"] and croci["previous"] is None and croci["change"] is None
    assert workout_detail(uid, 9999) is None


def test_change_between_two_sessions(make_user):
    uid = make_user()
    push = _routine(uid)
    plank = lambda *seconds: [{"weight": 0, "reps": 0, "duration": s} for s in seconds]
    _workout(uid, 9, push, {"A": [(80, 6), (80, 5)], "B": [(20, 10), (20, 8)], "C": [(30, 5)], "D": plank(60), "E": [(0, 10)]})
    wid = _workout(uid, 2, push, {"A": [(80, 8), (80, 5)], "B": [(20, 10), (20, 9)], "C": [(30, 5)], "D": plank(45), "E": plank(30)})
    assert _change(uid, wid) == {
        "A": {"unit": "reps", "value": 2}, "B": {"unit": "reps", "value": 1}, "C": {"unit": "reps", "value": 0},
        "D": {"unit": "time", "value": -15}, "E": None,
    }


def test_month_recap(make_user):
    uid = make_user()
    push, pull = _routine(uid), _routine(uid, "Pull")
    _workout(uid, 40, push, {"Panca": [(80, 1)], "Squat": [(100, 1)], "Dip": [(20, 1)]})
    _workout(uid, 12, pull, {"Panca": [(90, 1)], "Squat": [(105, 1)]}, "Pull")
    _workout(uid, 10, push, {"Panca": [(85, 1)], "Dip": [(10, 1)], "Nuovo": [(50, 1)]})
    _workout(uid, 8, push, {"Panca": [(85, 1)]})
    _workout(uid, 7, None, {"Curl": [(20, 1)]}, "Allenamento libero")
    at = lambda days: (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    data = month_recap(uid, at(30), at(0), at(60), at(30))
    assert data["current"]["workouts"] == 4 and data["previous"]["workouts"] == 1
    assert [(r["name"], r["count"]) for r in data["routines"]] == [("Push", 2), ("Pull", 1), ("Senza scheda", 1)]
    assert [(g["name"], g["delta"]) for g in data["growth"]] == [("Panca", 10), ("Squat", 5)]     # in proporzione


def test_history_is_isolated(make_user):
    a, b = make_user(), make_user()
    wid = _workout(a, 2, _routine(a), {"Panca": [(80, 5)]})
    assert history_list(b) == {"routines": [], "workouts": []} and workout_detail(b, wid) is None
    data = month_recap(b, "2000-01-01 00:00:00", "2100-01-01 00:00:00", "1999-01-01 00:00:00", "2000-01-01 00:00:00")
    assert data["current"]["workouts"] == 0 and data["routines"] == [] and data["growth"] == []


def test_exercise_page_lists_every_time(make_user):
    uid = make_user()
    for days in range(200, 0, -20):
        _workout(uid, days, None, {"Panca": [(80, 5)]}, "Allenamento libero")
    data = exercise_progress(uid, "Panca", 30)
    assert len(data["points"]) == 1 and len(data["recent"]) == 10         # il grafico segue il periodo, l'elenco no


def test_list_says_which_routines_are_active(make_user):
    uid = make_user()
    push, old = _routine(uid, "Push"), _routine(uid, "Vecchia")
    routines.set_active(uid, old, False)
    assert {r["id"]: r["active"] for r in history_list(uid)["routines"]} == {push: True, old: False}
