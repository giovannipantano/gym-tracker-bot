"""Rinomina di un esercizio in tutti i dati dell'utente (src/exercises.py)."""
import pytest

from src import routines, users
from src.database import end_active_workout, log_sets_batch, start_new_workout
from src.exercises import ExerciseError, rename_exercise, rename_preview
from src.progress import exercise_progress, personal_stats, set_strength_exercises


def _routine(uid, name, *exercises):
    return routines.create_routine(uid, name, "", [{"name": e, "muscle_group": None, "note": ""} for e in exercises])["id"]


def _workout(uid, *exercises):
    w = start_new_workout(uid, "Libero")
    for name in exercises:
        log_sets_batch(uid, w, name, [{"weight": 80, "reps": 5}] * 2)
    end_active_workout(uid, w)


def _names(uid):
    return {r["name"]: [e["name"] for e in r["exercises"]] for r in routines.list_routines(uid)}


def test_rename_updates_history_routines_and_favourites(make_user):
    uid = make_user()
    _workout(uid, "panca", "Squat")                  # grafia diversa, registrata prima di creare la scheda
    _routine(uid, "Push", "Panca", "Dip")
    _routine(uid, "Upper", "Trazioni", "Panca")
    _workout(uid, "Panca")
    set_strength_exercises(uid, ["Panca", "Squat"])
    assert rename_preview(uid, "Panca", "Panca piana") == {"sets": 4, "workouts": 2, "routines": ["Push", "Upper"], "merges": False}
    assert rename_exercise(uid, " PANCA ", "  Panca   piana ") == {"name": "Panca piana", "sets": 4}
    assert _names(uid) == {"Push": ["Panca piana", "Dip"], "Upper": ["Trazioni", "Panca piana"]}
    assert len(exercise_progress(uid, "Panca piana", 0)["recent"]) == 2 and exercise_progress(uid, "Panca", 0)["recent"] == []
    assert [e["name"] for e in personal_stats(uid, 30)["relative"]["exercises"]] == ["Panca piana", "Squat"]


def test_rename_into_an_existing_exercise_merges(make_user):
    uid = make_user()
    _routine(uid, "Push", "Panca", "Panca piana")
    _workout(uid, "Panca", "Panca piana")
    set_strength_exercises(uid, ["Panca", "Panca piana"])
    assert rename_preview(uid, "Panca", "panca PIANA")["merges"] is True
    rename_exercise(uid, "Panca", "Panca piana")
    assert _names(uid) == {"Push": ["Panca piana"]}                             # nessun doppione nella scheda
    assert len(exercise_progress(uid, "Panca piana", 0)["recent"][0]["sets"]) == 4
    assert users.export_user_data(uid)["account"]["strength_exercises"] == ["Panca piana"]


def test_rename_never_logged_and_invalid(make_user):
    uid = make_user()
    _routine(uid, "Push", "Dip")
    assert rename_preview(uid, "Dip", "Dips") == {"sets": 0, "workouts": 0, "routines": ["Push"], "merges": False}
    for wrong in ("   ", "x" * 61):
        with pytest.raises(ExerciseError):
            rename_exercise(uid, "Dip", wrong)
    assert rename_exercise(uid, "Dip", "DIP") == {"name": "DIP", "sets": 0} and _names(uid) == {"Push": ["DIP"]}


def test_rename_is_isolated(make_user):
    a, b = make_user(), make_user()
    for uid in (a, b):
        _routine(uid, "Push", "Panca")
        _workout(uid, "Panca")
    rename_exercise(a, "Panca", "Panca piana")
    assert _names(b) == {"Push": ["Panca"]} and len(exercise_progress(b, "Panca", 0)["recent"]) == 1
    assert rename_preview(b, "Panca piana", "X")["sets"] == 0
