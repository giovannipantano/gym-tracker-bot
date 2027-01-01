"""Regole del coach (src/coach.py)."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from src import routines, users
from src.body import save_weight
from src.coach import (
    Coach, CoachError, auto_goal, build_plan, exercise_goal, parse_note, predict_reps, reset_goal, save_goal, strength_of,
    uses_body_weight,
)
from src.database import get_connection
from src.exercises import rename_exercise
from src.progress import home_data
from tests.test_progress import _workout

GOAL = {"rep_min": 6, "rep_max": 10, "back_min": 8, "back_max": 12, "rir": 1, "step": 5}


def S(weight, reps, rir=None, duration=None):
    return {"weight": weight, "reps": reps, "rir": rir, "duration": duration}


def _goal(low, high, step, rir=1):
    return {**GOAL, "rep_min": low, "rep_max": high, "step": step, "rir": rir}


def _targets(plan):
    return [(s["weight"], s["reps"]) for s in plan["sets"]]


def test_top_of_range_raises_weight():
    plan = build_plan("Panca", [[S(80, 10, 1)]], GOAL)
    assert _targets(plan) == [(85, 7)] and plan["action"] == "up" and plan["tag"] == "+5 kg"


def test_below_top_adds_one_rep():
    plan = build_plan("Panca", [[S(70, 8)]], _goal(8, 10, 5))
    assert _targets(plan) == [(70, 9)] and plan["tag"] == "+1 ripetizione"


def test_jump_too_big_keeps_adding_reps_until_it_fits():
    goal = _goal(10, 15, 2.5)
    assert _targets(build_plan("Alzate", [[S(10, 15, 1)]], goal)) == [(10, 16)]
    reps = 15
    while build_plan("Alzate", [[S(10, reps, 1)]], goal)["action"] != "up":
        reps += 1
    assert reps == 21


def test_without_rir_the_estimate_is_more_prudent():
    assert _targets(build_plan("Panca", [[S(80, 10)]], GOAL)) == [(85, 6)]


def test_rir_zero_is_failure_not_missing():
    assert strength_of(S(80, 10, 0)) == strength_of(S(80, 10)) < strength_of(S(80, 10, 1))


def test_every_heavy_set_must_reach_the_top():
    plan = build_plan("Panca", [[S(80, 10, 1), S(80, 9, 1), S(80, 8, 0)]], GOAL)
    assert _targets(plan) == [(80, 10), (80, 10), (80, 9)] and plan["tag"] == "+1 nelle altre serie"


def test_two_bad_sessions_lower_the_weight_once_is_not_enough():
    goal = _goal(8, 12, 2.5)
    assert _targets(build_plan("Push down", [[S(35, 9)], [S(35, 7)]], goal)) == [(35, 8)]
    plan = build_plan("Push down", [[S(35, 7)], [S(35, 7)]], goal)
    assert _targets(plan) == [(32.5, 8)] and plan["action"] == "down"
    # Pesi diversi: la seconda volta è già una prova con un carico nuovo
    assert build_plan("Push down", [[S(37.5, 7)], [S(35, 7)]], goal)["action"] == "reps"


def test_drop_is_limited():
    assert build_plan("Panca", [[S(100, 1)], [S(100, 1)]], _goal(6, 10, 2.5))["sets"][0]["weight"] == 90
    assert build_plan("Curl", [[S(2.5, 3)], [S(2.5, 3)]], _goal(8, 12, 2.5))["sets"][0]["weight"] == 2.5   # mai a zero


def test_back_off_and_warmup_are_judged_apart():
    plan = build_plan("Panca", [[S(60, 10), S(80, 8, 1), S(70, 12, 1), S(70, 12, 1)]], GOAL)
    assert [s["role"] for s in plan["sets"]] == ["warmup", "main", "back", "back"]
    assert _targets(plan) == [(60, 10), (80, 9), (75, 9), (75, 9)]
    assert plan["has_back"] and plan["back"]["action"] == "up"


def test_long_break_never_raises():
    plan = build_plan("Panca", [[S(80, 10, 1)]], GOAL, days_off=30)
    assert _targets(plan) == [(80, 10)] and plan["action"] == "hold"


def test_body_weight_and_timed_exercises():
    assert _targets(build_plan("Trazioni", [[S(0, 10)]], GOAL)) == [(0, 11)]
    timed = build_plan("Plank", [[S(0, 0, None, 40)]], GOAL)
    assert timed["sets"][0]["duration"] == 45 and timed["tag"] == "+5 secondi"
    assert build_plan("Plank", [[S(0, 0, None, 40), S(0, 10)]], GOAL) is None
    assert build_plan("Panca", [], GOAL) is None


def test_weighted_pull_ups_count_the_body():
    assert uses_body_weight("Trazioni zavorrate") and uses_body_weight("Dips zavorrati")
    assert not uses_body_weight("Lat machine") and not uses_body_weight("Trazioni assistite")
    goal = _goal(6, 8, 2.5)
    assert build_plan("Trazioni", [[S(10, 8, 1)]], goal, body=80)["sets"][0]["weight"] == 12.5
    # Senza peso corporeo valgono solo gli intervalli
    plan = build_plan("Trazioni", [[S(10, 8, 1)]], goal, body=None)
    assert _targets(plan) == [(12.5, 6)] and plan["sets"][0]["strength"] is None


@pytest.mark.parametrize("note, expected", [
    ("8-10 rep + 2 back off", {"range": (8, 10)}), ("6 rep + 2 back off", {"range": (6, 8)}), ("3x8", {"range": (8, 10)}),
    ("3x8-12", {"range": (8, 12)}), ("2xmax", {"rir": 0}), ("", {}), ("gomiti stretti", {}), ("3x30 sec", {}), ("0 rep", {}),
])
def test_notes(note, expected):
    assert parse_note(note) == expected


def test_auto_goal():
    history = [[S(27.5, 9), S(20, 13)], [S(27.5, 10), S(20, 12)]]
    assert auto_goal(history) == {"rep_min": 8, "rep_max": 12, "back_min": 10, "back_max": 15, "rir": 1, "step": 2.5}
    assert auto_goal(history, "6 rep")["rep_max"] == 8
    assert auto_goal([])["rep_min"] == 8
    assert auto_goal([[S(80, 8)]])["step"] == 5 and auto_goal([[S(10, 8)]])["step"] == 2.5


def test_prediction_matches_the_estimate():
    for reps in range(2, 20):
        assert predict_reps(strength_of(S(60, reps, 1)), 60, 1) == reps


def test_user_data_goals_and_isolation(make_user):
    a, b = make_user(), make_user()
    for uid in (a, b):
        push = routines.create_routine(uid, "Push", "", [{"name": "Panca", "note": "6-10 rep"}, {"name": "Dip"}])["id"]
        _workout(uid, 3, push, "Push", {"panca": [{"weight": 80, "reps": 10, "duration": None, "rir": 1}]})
    save_goal(a, "PANCA", _goal(3, 5, 2.5))
    assert exercise_goal(a, "Panca")["goal"]["saved"] and not exercise_goal(b, "Panca")["goal"]["saved"]
    assert Coach(a).plan("panca")["sets"][0]["weight"] == 82.5 and Coach(b).plan("panca")["sets"][0]["weight"] == 85
    line = home_data(b)["routines"][0]["exercises"]
    assert line[0]["coach"]["next"] == {"weight": 85, "reps": 7, "duration": None} and line[1]["coach"] is None

    rename_exercise(a, "Panca", "Panca piana")
    assert exercise_goal(a, "Panca piana")["goal"]["rep_max"] == 5 and not exercise_goal(a, "Panca")["goal"]["saved"]
    assert "panca piana" in json.dumps(users.export_user_data(a)["exercise_goals"])
    reset_goal(b, "Panca piana")                       # non tocca gli obiettivi di un altro utente
    assert exercise_goal(a, "Panca piana")["goal"]["saved"]
    users.delete_user(a)
    with get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM exercise_goals").fetchone()[0] == 0


def test_body_weight_is_read_from_the_app(make_user):
    uid = make_user()
    pull = routines.create_routine(uid, "Pull", "", [{"name": "Trazioni", "note": "6-8 rep"}])["id"]
    _workout(uid, 2, pull, "Pull", {"Trazioni": [{"weight": 10, "reps": 8, "duration": None, "rir": 1}]})
    save_weight(uid, 80)
    assert Coach(uid).plan("Trazioni")["body"] == 80


@pytest.mark.parametrize("change", [{"rep_min": 10}, {"back_max": 8}, {"step": 3}, {"rir": 5}, {"rep_max": 99}])
def test_invalid_goals(make_user, change):
    with pytest.raises(CoachError):
        save_goal(make_user(), "Panca", {**GOAL, **change})


# --- Riepilogo di fine allenamento ---

def _kg(weight, reps, rir=None):
    return {"weight": weight, "reps": reps, "duration": None, "rir": rir}


def test_recap_compares_with_the_plan_of_that_day(make_user):
    uid, other = make_user(), make_user()
    push = routines.create_routine(uid, "Push", "", [
        {"name": "Panca", "note": "6-10 rep"}, {"name": "Croci", "note": "10-15 rep"}, {"name": "Dip", "note": ""}])["id"]
    _workout(uid, 7, push, "Push", {"Panca": [_kg(80, 10, 1)], "Croci": [_kg(20, 11)]})
    done = _workout(uid, 0, push, "Push", {"Panca": [_kg(85, 7, 1)], "Croci": [_kg(20, 11)], "Dip": [_kg(0, 8)]})
    recap = Coach(uid).recap(done)
    panca, croci, dip = recap["exercises"]
    assert panca["hit"] and panca["goal"]["weight"] == 85 and panca["next"]["reps"] == 8
    assert croci["hit"] is False and croci["missing"] == 1 and croci["next"] == {"weight": 20, "reps": 12, "duration": None}
    assert dip["goal"] is None and dip["hit"] is None and dip["next"]["reps"] == 9
    assert recap["strength_change"] is None and recap["stalls"] == []
    assert Coach(uid).recap(done, held=True)["exercises"][1]["hit"] is True      # tenendo i pesi bastava ripetere
    assert Coach(other).recap(done) is None and Coach(uid).recap(done + 99) is None


def test_recap_accepts_an_equivalent_set_and_reports_the_month(make_user):
    uid = make_user()
    push = routines.create_routine(uid, "Push", "", [{"name": "Panca", "note": "6-10 rep"}, {"name": "Curl", "note": "8-12 rep"}])["id"]
    _workout(uid, 30, push, "Push", {"Panca": [_kg(80, 10, 1)], "Curl": [_kg(20, 8)]})
    _workout(uid, 7, push, "Push", {"Panca": [_kg(80, 10, 1)], "Curl": [_kg(20, 9)]})
    done = _workout(uid, 0, push, "Push", {"Panca": [_kg(80, 11, 0)], "Curl": [_kg(20, 10)]})
    recap = Coach(uid).recap(done)
    assert recap["exercises"][0]["hit"] is True                 # 80 × 11 vale più di 85 × 7
    assert recap["strength_change"] == 3.9                      # media di +2,5% e +5,3%


# --- Esercizio fermo ---

def _history(uid, sets_by_session, every=4, name="Squat", note=""):
    legs = routines.create_routine(uid, "Legs", "", [{"name": name, "note": note}])["id"]
    count = len(sets_by_session)
    for i, sets in enumerate(sets_by_session):
        _workout(uid, (count - 1 - i) * every, legs, "Legs", {name: sets if isinstance(sets, list) else [sets]})


FLAT = [_kg(90, 5, 1), _kg(95, 5, 1), _kg(100, 5, 1), _kg(100, 6, 1), _kg(100, 6, 1), _kg(100, 5, 1), _kg(100, 6, 1)]


def test_stall_needs_enough_flat_sessions(make_user):
    uid = make_user()
    _history(uid, FLAT)
    stall = Coach(uid).stall("squat")
    assert stall["sessions"] == 4 and stall["cause"] == "volume" and "le gambe" in stall["title"]
    assert [c["flag"] for c in stall["checks"]] == [False, True, False]
    growing = make_user()
    _history(growing, FLAT + [_kg(100, 8, 1)])
    assert Coach(growing).stall("Squat") is None
    few = make_user()
    _history(few, FLAT[3:])
    assert Coach(few).stall("Squat") is None
    quick = make_user()
    _history(quick, FLAT, every=1)
    assert Coach(quick).stall("Squat") is None


def test_stall_causes(make_user):
    losing = make_user()
    _history(losing, FLAT)
    today = datetime.now(timezone.utc).date()
    for age, kg in ((30, 82.4), (26, 82.0), (3, 80.0), (0, 79.8)):
        save_weight(losing, kg, (today - timedelta(days=age)).isoformat())
    stall = Coach(losing).stall("Squat")
    assert stall["cause"] == "weight" and stall["options"]["no"] and stall["checks"][0]["value"] == "−0,6 kg a settimana"

    easy = make_user()
    _history(easy, [{**s, "rir": 4} for s in FLAT])
    assert Coach(easy).stall("Squat")["cause"] == "easy"
    tired = make_user()
    _history(tired, [{**s, "rir": 0} for s in FLAT])
    assert Coach(tired).stall("Squat")["cause"] == "tired"
    enough = make_user()
    _history(enough, [[s] * 6 for s in FLAT])
    stall = Coach(enough).stall("Squat")
    assert stall["cause"] == "none" and stall["advice"] and not any(c["flag"] for c in stall["checks"])


def test_stall_ignores_rir_when_it_is_not_always_there(make_user):
    uid = make_user()
    # Senza questa regola il RIR segnato una volta sola sembrerebbe un record e nasconderebbe la crescita
    _history(uid, [_kg(90, 5), _kg(95, 5), _kg(100, 5, 3), _kg(100, 6), _kg(100, 7), _kg(100, 8), _kg(100, 9)])
    assert Coach(uid).stall("Squat") is None


def test_stall_disappears_after_a_long_break(make_user):
    uid = make_user()
    _history(uid, FLAT)
    with get_connection() as conn:
        conn.execute("UPDATE workouts SET start_time = datetime(start_time, '-30 days')")
    assert Coach(uid).stall("Squat") is None


HEAVY, LIGHT = _kg(80, 6), _kg(65, 10)


def _bench(make_user, sessions, note=""):
    uid = make_user()
    push = routines.create_routine(uid, "Push", "", [{"name": "Panca", "note": note}])["id"]
    for i, sets in enumerate(sessions):
        _workout(uid, 3 * (len(sessions) - i), push, "Push", {"Panca": sets})
    return uid


def _back(uid):
    data = exercise_goal(uid, "panca")
    return data["has_back"], data["back_why"]


def test_back_off_is_on_only_when_usual_or_in_the_note(make_user):
    with_back, without = [HEAVY, HEAVY, LIGHT], [HEAVY, HEAVY]
    assert _back(_bench(make_user, [without, without, with_back])) == (False, "none")          # una giornata storta non basta
    assert _back(_bench(make_user, [with_back, without, with_back])) == (True, "usual")
    assert _back(_bench(make_user, [with_back, with_back, without, without])) == (False, "none")
    assert _back(_bench(make_user, [], "6 rep + 2 back off")) == (True, "note")


def test_user_decides_on_back_off_and_can_go_back(make_user):
    uid, other = _bench(make_user, [[HEAVY, LIGHT]] * 3), _bench(make_user, [[HEAVY, LIGHT]] * 3)
    save_goal(uid, "Panca", GOAL)
    assert _back(uid) == (True, "usual")                                                      # cambiare altro non tocca l'interruttore
    save_goal(uid, "Panca", {**GOAL, "back_off": False})
    assert _back(uid) == (False, "you") and _back(other) == (True, "usual")
    plan = Coach(uid).plan("Panca")
    assert [s["role"] for s in plan["sets"]] == ["main", "light"] and plan["back"] is None and not plan["has_back"]
    assert _targets(plan) == [(80, 7), (65, 10)]                                               # la serie leggera resta com'era
    assert _targets(Coach(other).plan("Panca"))[1] == (65, 11)
    reset_goal(uid, "Panca")
    assert _back(uid) == (True, "usual")


def test_back_off_column_added_to_previous_version(make_user):
    from src.database import get_connection, init_db
    uid = make_user()
    save_goal(uid, "Panca", GOAL)
    with get_connection() as conn:
        conn.execute("ALTER TABLE exercise_goals DROP COLUMN back_off")
    init_db()
    goal = exercise_goal(uid, "Panca")["goal"]
    assert goal["saved"] and goal["back_off"] is None and goal["rep_max"] == 10
