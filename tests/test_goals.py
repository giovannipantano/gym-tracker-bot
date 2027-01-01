import sqlite3
from datetime import date, datetime, timedelta, timezone

import pytest

from src import body, goals, users
from src import nutrition as n
from src.database import get_connection

TODAY = datetime.now(timezone.utc).date()
DAY = TODAY.isoformat()


def years_ago(years):
    return date(TODAY.year - years, 1, 1).isoformat()


@pytest.fixture
def ready(make_user):
    """Uomo di 30 anni, 178 cm, 76,4 kg, 8.000 passi, senza allenamenti."""
    def _make(kg=76.4, age=30, sex="m", height=178, steps=8000):
        uid = make_user()
        goals.save_profile(uid, sex, years_ago(age), height, steps, True, kg, DAY)
        return uid
    return _make


def add_workout(uid, days_ago, minutes):
    with get_connection() as conn:
        w = conn.execute(
            """INSERT INTO workouts (user_id, start_time, end_time, split_name, is_active)
               VALUES (?, datetime('now', ?), datetime('now', ?, ?), 'Push', 0)""",
            (uid, f"-{days_ago} days", f"-{days_ago} days", f"+{minutes} minutes")).lastrowid
        conn.execute("INSERT INTO sets (workout_id, exercise_name, set_order, weight, reps) VALUES (?, 'Panca', 1, 80, 8)", (w,))


def test_estimate_for_man_and_woman(ready):
    est = goals.estimate(ready())
    # 10*76,4 + 6,25*178 - 5*30 + 5 = 1731,5; poi +20%, 8000 passi, nessun allenamento
    assert (est["bmr"], est["life"], est["walking"], est["training"]) == (1730, 350, 280, 0)
    assert est["total"] == 2360 and est["allowed"] == ["cut", "maintain", "bulk"]
    assert goals.estimate(ready(sex="f"))["bmr"] == 1570            # 166 in meno


def test_training_counts_only_recent_workouts_and_real_time(ready):
    uid = ready()
    for days in (1, 3, 5, 8, 10, 12, 15, 17, 19, 22, 24, 26):       # 3 a settimana per 4 settimane
        add_workout(uid, days, 65)
    add_workout(uid, 60, 65)
    est = goals.estimate(uid)
    assert (est["workouts"], est["training"]) == (3, 120)
    other = ready()
    add_workout(other, 2, 3000)                                     # dimenticato aperto: vale un'ora, non cinquanta
    assert goals.estimate(other)["training"] == 40


def test_steps_average_only_with_enough_days(ready):
    uid = ready()
    for i in range(6):
        n.set_day_steps(uid, (TODAY - timedelta(days=i)).isoformat(), 12000)
    assert (goals.estimate(uid)["steps"], goals.estimate(uid)["steps_measured"]) == (8000, False)
    n.set_day_steps(uid, (TODAY - timedelta(days=6)).isoformat(), 5000)
    assert (goals.estimate(uid)["steps"], goals.estimate(uid)["steps_measured"]) == (11000, True)
    n.set_day_complete(uid, DAY, True)                              # le due informazioni del giorno non si cancellano a vicenda
    assert n.day_data(uid, DAY)["steps"] == 12000 and n.day_data(uid, DAY)["complete"]
    n.set_day_steps(uid, DAY, None)
    assert n.day_data(uid, DAY)["steps"] is None and n.day_data(uid, DAY)["complete"]


@pytest.mark.parametrize("change, text", [
    ({"sex": "x"}, "uomo o donna"), ({"birth_date": ""}, "nascita"), ({"birth_date": years_ago(10)}, "14 anni"),
    ({"birth_date": years_ago(130)}, "nascita"), ({"height_cm": 17.8}, "altezza"), ({"steps": -1}, "passi"),
    ({"consent": False}, "consenso"), ({"weight_kg": 5}, "peso"),
])
def test_wrong_profile_rejected(make_user, change, text):
    uid = make_user()
    good = {"sex": "m", "birth_date": years_ago(30), "height_cm": 178, "steps": 8000, "consent": True, "weight_kg": 76}
    with pytest.raises(n.NutritionError, match=text):
        goals.save_profile(uid, **{**good, **change})
    assert goals.get_profile(uid) is None


def test_consent_asked_once(ready):
    uid = ready()
    goals.save_profile(uid, "m", years_ago(31), 179, 9000, False)
    assert goals.get_profile(uid)["height_cm"] == 179


def test_no_goal_without_data(make_user):
    with pytest.raises(n.NutritionError, match="dati personali"):
        goals.start_goal(make_user(), "maintain", DAY)


def test_cut_with_recommended_macros(ready):
    uid = ready()
    goals.start_goal(uid, "cut", DAY, 74)
    goal = goals.goal_data(uid)["goal"]
    assert (goal["maintenance"], goal["delta"], goal["kcal"]) == (2360, -300, 2060)
    assert (goal["protein"], goal["fat"], goal["carbs"]) == (140, 70, 220)       # 560 + 630 + 880 = 2070, arrotondati a 5 g
    assert (goal["start_weight"], goal["target_weight"], goal["custom_macros"]) == (76.4, 74, False)


def test_goal_never_changes_by_itself(ready):
    uid = ready()
    goals.start_goal(uid, "cut", DAY, 74)
    body.save_weight(uid, 90, DAY)
    data = goals.goal_data(uid)
    assert data["goal"]["kcal"] == 2060 and data["estimate"]["total"] > 2360
    goals.update_goal(uid, refresh=True)
    after = goals.goal_data(uid)["goal"]
    assert after["maintenance"] == data["estimate"]["total"] and after["delta"] == -300 and after["protein"] == 160


def test_never_below_basal_metabolism(ready):
    uid = ready(steps=0)                                            # mantenimento 2080, basale 1730
    goals.start_goal(uid, "cut", DAY, 74)
    goals.update_goal(uid, delta=-500)
    assert goals.goal_data(uid)["goal"]["kcal"] == 1730
    goals.update_goal(uid, delta=200)                               # il segno lo decide l'obiettivo
    assert goals.goal_data(uid)["goal"]["delta"] == -200


def test_no_deficit_for_minors_or_low_weight(ready):
    minor, thin = ready(age=16), ready(kg=57)
    assert goals.estimate(minor)["allowed"] == goals.estimate(thin)["allowed"] == ["maintain", "bulk"]
    with pytest.raises(n.NutritionError, match="maggiorenni"):
        goals.start_goal(minor, "cut", DAY, 70)
    with pytest.raises(n.NutritionError, match="medico"):
        goals.start_goal(thin, "cut", DAY, 55)
    with pytest.raises(n.NutritionError, match="58,6"):             # troppo basso per 178 cm
        goals.start_goal(ready(), "cut", DAY, 50)


@pytest.mark.parametrize("kind, target", [("cut", 80), ("cut", None), ("bulk", 70), ("bulk", 900), ("dieta", 70)])
def test_wrong_target(ready, kind, target):
    uid = ready()
    with pytest.raises(n.NutritionError):
        goals.start_goal(uid, kind, DAY, target)
    assert goals.goal_data(uid)["goal"] is None


def test_only_one_goal_at_a_time(ready):
    uid = ready()
    goals.start_goal(uid, "cut", (TODAY - timedelta(days=28)).isoformat(), 74)
    body.save_weight(uid, 75.9, DAY)
    goals.start_goal(uid, "bulk", DAY, 79)
    data = goals.goal_data(uid)
    assert data["goal"]["kind"] == "bulk" and data["goal"]["delta"] == 200
    assert (data["previous"]["kind"], data["previous"]["end_day"], data["previous"]["end_weight"]) == ("cut", DAY, 75.9)
    assert goals.goal_for_day(uid, (TODAY - timedelta(days=3)).isoformat())["kind"] == "cut"
    assert goals.goal_for_day(uid, DAY)["kind"] == "bulk"
    assert goals.goal_for_day(uid, (TODAY - timedelta(days=40)).isoformat()) is None
    with pytest.raises(sqlite3.IntegrityError), get_connection() as conn:       # lo garantisce anche il database
        conn.execute("""INSERT INTO nutrition_goals (user_id, kind, maintenance, delta, protein, fat, start_day, start_weight)
                        VALUES (?, 'cut', 1, 1, 1, 1, ?, 1)""", (uid, DAY))


def test_goal_changed_the_same_day_leaves_no_trace(ready):
    uid = ready()
    goals.start_goal(uid, "cut", DAY, 74)
    goals.start_goal(uid, "bulk", DAY, 79)
    data = goals.goal_data(uid)
    assert data["goal"]["kind"] == "bulk" and data["previous"] is None


def test_custom_macros_survive_and_have_limits(ready):
    uid = ready()
    goals.start_goal(uid, "cut", DAY, 74)
    goals.update_goal(uid, protein=160, fat=60)
    goal = goals.goal_data(uid)["goal"]
    assert (goal["protein"], goal["fat"], goal["carbs"], goal["custom_macros"]) == (160, 60, 220, True)
    goals.update_goal(uid, delta=-200)
    assert goals.goal_data(uid)["goal"]["carbs"] == 245             # si adattano solo i carboidrati
    for protein, fat in ((40, 70), (300, 70), (140, 20), (200, 200)):
        with pytest.raises(n.NutritionError):
            goals.update_goal(uid, protein=protein, fat=fat)
    goals.start_goal(uid, "maintain", DAY)
    assert goals.goal_data(uid)["goal"]["protein"] == 160
    goals.update_goal(uid, recommended=True)
    assert goals.goal_data(uid)["goal"]["protein"] == 140


def test_macros_do_not_grow_without_limit(ready):
    uid = ready(kg=200, height=170)
    goals.start_goal(uid, "cut", DAY, 150)
    goal = goals.goal_data(uid)["goal"]
    assert goal["protein"] == 155 and goal["protein"] * 4 + goal["fat"] * 9 < goal["kcal"]
    goals.update_goal(uid, protein=goal["protein"], fat=goal["fat"] + 5)          # i limiti seguono lo stesso peso di riferimento


def test_change_target_without_restarting(ready):
    uid = ready()
    goals.start_goal(uid, "cut", DAY, 74)
    goals.update_goal(uid, target_weight=72.5)
    goal = goals.goal_data(uid)["goal"]
    assert (goal["target_weight"], goal["kcal"]) == (72.5, 2060) and goals.goal_data(uid)["previous"] is None
    for wrong in (80, 50):
        with pytest.raises(n.NutritionError):
            goals.update_goal(uid, target_weight=wrong)


def test_end_goal(ready):
    uid = ready()
    goals.start_goal(uid, "maintain", DAY)
    goals.end_goal(uid, DAY)                                        # iniziato oggi: come se non ci fosse stato
    assert goals.goal_data(uid)["goal"] is None and goals.goal_data(uid)["previous"] is None
    goals.start_goal(uid, "maintain", (TODAY - timedelta(days=5)).isoformat())
    goals.end_goal(uid, DAY)
    assert goals.goal_for_day(uid, DAY) is None and goals.goal_for_day(uid, (TODAY - timedelta(days=1)).isoformat())
    with pytest.raises(n.NotFound):
        goals.end_goal(uid, DAY)


def test_delete_profile_removes_derived_data(ready):
    uid = ready()
    goals.start_goal(uid, "cut", DAY, 74)
    n.set_day_steps(uid, DAY, 9000)
    n.set_day_complete(uid, DAY, True)
    goals.delete_profile(uid)
    data = goals.goal_data(uid)
    assert data["profile"] is data["goal"] is data["previous"] is data["estimate"] is None
    assert data["weight"]["kg"] == 76.4                             # il peso è dei Progressi: resta
    assert n.day_data(uid, DAY)["steps"] is None and n.day_data(uid, DAY)["complete"]


def test_users_are_isolated_export_and_delete(ready, make_user):
    a, b = ready(), make_user()
    goals.start_goal(a, "cut", DAY, 74)
    n.set_day_steps(a, DAY, 9000)
    empty = goals.goal_data(b)
    assert all(empty[k] is None for k in ("profile", "weight", "estimate", "goal", "previous"))
    assert goals.goal_for_day(b, DAY) is None and n.day_data(b, DAY)["steps"] is None
    with pytest.raises(n.NutritionError):
        goals.update_goal(b, delta=-100)
    with pytest.raises(n.NotFound):
        goals.end_goal(b, DAY)
    goals.delete_profile(b)
    assert users.delete_user(b) and goals.goal_data(a)["goal"]["kind"] == "cut"

    data = users.export_user_data(a)["nutrition"]
    assert data["personal_data"]["height_cm"] == 178 and data["personal_data"]["consent_at"]
    assert data["nutrition_goals"][0]["target_weight"] == 74 and data["daily_steps"] == [{"date": DAY, "steps": 9000}]
    assert users.delete_user(a)
    with get_connection() as conn:
        assert [conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("body_profiles", "nutrition_goals", "food_days")] == [0, 0, 0]


def test_steps_column_added_to_previous_version():
    from src.database import init_db
    with get_connection() as conn:
        conn.execute("DROP TABLE food_days")
        conn.execute("""CREATE TABLE food_days (user_id INTEGER NOT NULL, day TEXT NOT NULL, complete INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (user_id, day))""")
        conn.execute("INSERT INTO food_days VALUES (1, '2026-01-05', 1)")
    init_db()
    with get_connection() as conn:
        assert conn.execute("SELECT * FROM food_days").fetchall() == [(1, "2026-01-05", 1, None)]
