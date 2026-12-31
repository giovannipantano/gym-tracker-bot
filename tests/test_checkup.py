"""Verifica dell'obiettivo ogni 2 settimane e mantenimento misurato (src/checkup.py)."""
import sqlite3
from datetime import date, timedelta

import pytest

from src import body, checkup, goals
from src import nutrition as n
from src.database import get_connection
from src.progress import personal_stats

TODAY = goals._today()
FOOD = {"kcal": 100, "protein": 5, "carbs": 10, "fat": 4}      # 1 g = 1 kcal e 0,1 g di carboidrati


def ago(days):
    return (TODAY - timedelta(days=days)).isoformat()


@pytest.fixture
def follow(make_user):
    """Obiettivo iniziato `since` giorni fa, una pesata al giorno (`kilos(giorni_fa)`) e `eat` kcal al giorno (None = niente diario)."""
    def _make(kind="cut", since=28, kilos=lambda d: 80, eat=None, birth="1996-01-01", weigh=lambda d: True):
        uid = make_user()
        goals.save_profile(uid, "m", birth, 180, 8000, True, 80, ago(0))
        goals.start_goal(uid, kind, ago(0), {"cut": 70, "bulk": 90}.get(kind))
        with get_connection() as conn:
            conn.execute("UPDATE nutrition_goals SET start_day = ? WHERE user_id = ?", (ago(since), uid))
            conn.execute("DELETE FROM body_weights WHERE user_id = ?", (uid,))
        for d in range(since + 10):
            if weigh(d):
                body.save_weight(uid, kilos(d), ago(d))
        if eat is not None:
            food = n.save_food(uid, "Misto", FOOD)["id"]
            target = goals.active_goal(uid)["kcal"]
            for d in range(since + 1):
                n.add_entry(uid, ago(d), "lunch", food_id=food, grams=target + eat)
                n.set_day_complete(uid, ago(d), True)
        return uid
    return _make


def test_nothing_without_a_goal_and_wait_before_two_weeks(make_user, follow):
    assert checkup.goal_check(make_user()) is None
    check = checkup.goal_check(follow(since=13))
    assert (check["status"], check["next"]) == ("waiting", ago(-1))


def test_on_track(follow):
    uid = follow(since=14, kilos=lambda d: 78 + d * 300 / 7700, eat=0)
    check = checkup.goal_check(uid)
    assert (check["status"], check["proposal"]) == ("ok", None)
    assert check["weight"]["expected"] == -0.5 and -0.7 <= check["weight"]["change"] <= -0.4
    assert checkup.home_check(uid) is None


def test_first_time_only_warns_second_time_proposes(follow):
    first = checkup.goal_check(follow(since=14, eat=0))
    assert (first["status"], first["streak"], first["proposal"]) == ("slow", 1, None)
    assert first["title"] == "Il peso è fermo da 2 settimane" and "1 kg" in " ".join(first["why"])

    uid = follow(since=28, eat=0)
    before = goals.active_goal(uid)
    second = checkup.home_check(uid)
    assert second["title"] == "Il peso è fermo da 4 settimane"
    assert second["proposal"] == {"shift": -100, "from": before["kcal"], "kcal": before["kcal"] - 100}
    checkup.apply_proposal(uid)
    after = goals.active_goal(uid)
    assert (after["kcal"], after["delta"], after["correction"]) == (before["kcal"] - 100, before["delta"], -100)
    assert goals.estimate(uid)["total"] == after["maintenance"]               # la stima ricorda la correzione
    assert checkup.goal_check(uid)["status"] == "waiting"                     # si riparte da oggi
    with pytest.raises(n.NutritionError, match="nessuna modifica"):
        checkup.apply_proposal(uid)


def test_no_proposal_when_calories_explain_it_or_are_unknown(follow):
    more = checkup.goal_check(follow(eat=200))
    assert more["streak"] == 2 and more["proposal"] is None and "torna a" in more["todo"] and "200 kcal" in more["why"][0]
    unknown = checkup.goal_check(follow())
    assert unknown["streak"] == 2 and unknown["proposal"] is None and "Segna come completi" in unknown["todo"]


def test_too_fast_and_other_goals(follow):
    fast = checkup.goal_check(follow(kilos=lambda d: 76 + d * .15, eat=0))
    assert fast["status"] == "fast" and fast["proposal"]["shift"] == 100
    bulk = checkup.goal_check(follow("bulk", kilos=lambda d: 84 - d * .1, eat=0))
    assert bulk["status"] == "fast" and bulk["proposal"]["shift"] == -100
    still = checkup.goal_check(follow("maintain", eat=0))
    assert still["status"] == "ok" and still["weight"]["expected"] == 0
    up = checkup.goal_check(follow("maintain", kilos=lambda d: 82 - d * .06, eat=0))
    assert (up["status"], up["title"]) == ("up", "Il peso sta salendo")


def test_never_proposes_less_food_to_minors_or_below_basal(follow):
    young = follow("maintain", kilos=lambda d: 82 - d * .06, eat=0, birth=f"{TODAY.year - 16}-01-01")
    assert checkup.goal_check(young)["streak"] == 2 and checkup.goal_check(young)["proposal"] is None
    uid = follow(eat=0)
    bmr = goals.estimate(uid)["bmr"]
    with get_connection() as conn:
        conn.execute("UPDATE nutrition_goals SET maintenance = ? - delta + 50 WHERE user_id = ?", (bmr, uid))
        conn.execute("UPDATE food_days SET complete = 0 WHERE user_id = ?", (uid,))
    assert checkup._proposal(goals.active_goal(uid), goals.estimate(uid), higher=False) is None


def test_missing_weights(follow):
    check = checkup.goal_check(follow(since=14, weigh=lambda d: d % 4 == 0))
    assert check["status"] == "missing" and "3 pesate" in check["text"]


def test_changing_calories_restarts_the_checks(follow):
    uid = follow(eat=0)
    goals.update_goal(uid, target_weight=72)
    assert checkup.goal_check(uid)["status"] == "slow"
    goals.update_goal(uid, delta=-400)
    assert checkup.goal_check(uid)["status"] == "waiting"


def test_measured_maintenance(follow, make_user):
    uid = follow(since=40, kilos=lambda d: 78 + d * .05, eat=0)                # −0,05 kg al giorno = 385 kcal in meno
    eaten = goals.active_goal(uid)["kcal"]
    data = checkup.maintenance(uid)
    assert abs(data["measured"] - (eaten + 385)) <= 30 and data["days"] == 28
    assert checkup.maintenance(follow(since=10, eat=0))["measured"] is None    # pochi giorni
    assert checkup.maintenance(make_user())["estimated"] is None


def test_weeks_have_food_with_its_goal_only_from_complete_days(follow, make_user):
    uid = follow(since=20, eat=50)
    goal = goals.active_goal(uid)
    week = personal_stats(uid, 30)["weeks"][-1]
    assert (week["kcal"], week["kcal_goal"], week["carbs_goal"], week["days"]) == (goal["kcal"] + 50, goal["kcal"], goal["carbs"], 7)
    for d in range(5):
        n.set_day_complete(uid, ago(d), False)
    week = personal_stats(uid, 30)["weeks"][-1]
    assert (week["kcal"], week["kcal_goal"], week["days"]) == (None, None, 2)
    assert all(w["kcal"] is None for w in personal_stats(make_user(), 30)["weeks"])


def test_columns_added_to_previous_version(make_user):
    from src.database import init_db
    uid = make_user()
    with get_connection() as conn:
        for column in ("correction", "checks_from"):
            conn.execute(f"ALTER TABLE nutrition_goals DROP COLUMN {column}")
        conn.execute("""INSERT INTO nutrition_goals (user_id, kind, maintenance, delta, protein, fat, start_day, start_weight)
                        VALUES (?, 'cut', 2500, -300, 140, 70, ?, 80)""", (uid, ago(3)))
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("SELECT correction FROM nutrition_goals")
    init_db()
    goal = goals.active_goal(uid)
    assert (goal["correction"], goal["checks_from"], goal["kcal"]) == (0, None, 2200)
