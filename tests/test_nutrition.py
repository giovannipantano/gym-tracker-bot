from datetime import datetime, timedelta, timezone

import pytest

from src import nutrition as n
from src import users

RICE = {"kcal": 350, "protein": 7, "carbs": 78, "fat": 0.6, "fiber": 1.3, "iron": 0.8}
CHICKEN = {"kcal": 110, "protein": 23, "carbs": 0, "fat": 1.5}
MONDAY, SUNDAY = "2026-01-05", "2026-01-11"


@pytest.fixture
def pantry(make_user):
    """Utente con riso, pollo e un pasto già pronto."""
    uid = make_user()
    rice, chicken = n.save_food(uid, "Riso", RICE), n.save_food(uid, "Pollo", CHICKEN)
    meal = n.save_meal(uid, "Pollo e riso", [{"food_id": rice["id"], "grams": 90}, {"food_id": chicken["id"], "grams": 180}])
    return uid, rice, chicken, meal


def test_food_keeps_missing_values_distinct_from_zero(make_user):
    food = n.save_food(make_user(), "  Olio   extravergine ", {"kcal": 899, "protein": 0, "carbs": 0, "fat": 99.9, "salt": 0})
    assert food["name"] == "Olio extravergine"
    assert food["values"]["salt"] == 0 and food["values"]["iron"] is None


@pytest.mark.parametrize("change, text", [
    ({"kcal": None}, "le calorie"), ({"carbs": None}, "i carboidrati"), ({"kcal": 2000}, "950"), ({"protein": -1}, "negativi"),
    ({"protein": 60, "carbs": 60}, "100 g"), ({"carbs": 5, "sugars": 9}, "zuccheri"), ({"saturated": 9}, "saturi"),
    ({"fat": float("nan")}, "negativi"), ({"salt": 101}, "sale"),
])
def test_wrong_values_rejected(make_user, change, text):
    with pytest.raises(n.NutritionError, match=text):
        n.save_food(make_user(), "Riso", {**RICE, **change})


def test_same_name_rejected_also_with_accents(make_user):
    uid = make_user()
    food = n.save_food(uid, "Caffè", CHICKEN)
    with pytest.raises(n.NutritionError, match="Hai già"):
        n.save_food(uid, "CAFFÈ", CHICKEN)
    assert n.save_food(uid, "caffè", CHICKEN, food["id"])["name"] == "caffè"      # rinominare sé stesso si può
    n.save_food(make_user(), "Caffè", CHICKEN)                                    # un altro utente può averlo


def test_meal_in_diary_with_totals(pantry):
    uid, _, _, meal = pantry
    n.add_entry(uid, MONDAY, "lunch", meal_id=meal["id"])
    day = n.day_data(uid, MONDAY)
    entry = day["entries"][0]
    assert (entry["name"], entry["slot"]) == ("Pollo e riso", "lunch")
    assert [(i["name"], i["grams"]) for i in entry["items"]] == [("Riso", 90), ("Pollo", 180)]
    assert day["totals"]["kcal"] == 513 and day["totals"]["protein"] == 47.7
    assert day["totals"]["iron"] == 0.7 and day["totals"]["missing"]["iron"] == ["Pollo"]     # somma minima: manca il pollo


def test_changing_or_deleting_a_food_never_touches_the_past(pantry):
    uid, rice, chicken, meal = pantry
    n.add_entry(uid, MONDAY, "lunch", meal_id=meal["id"])
    n.save_food(uid, "Riso", {**RICE, "kcal": 100}, rice["id"])
    n.delete_meal(uid, meal["id"])
    n.delete_food(uid, chicken["id"])
    assert n.day_data(uid, MONDAY)["totals"]["kcal"] == 513


def test_food_used_in_a_meal_cannot_be_deleted(pantry):
    uid, rice, _, _ = pantry
    with pytest.raises(n.NutritionError, match="Pollo e riso"):
        n.delete_food(uid, rice["id"])
    assert len(n.list_foods(uid)) == 2


def test_edit_meal_replaces_items(pantry):
    uid, rice, _, meal = pantry
    n.save_meal(uid, "Solo riso", [{"food_id": rice["id"], "grams": 100.04}, {"food_id": rice["id"], "grams": 20}], meal["id"])
    assert n.list_meals(uid) == [{"id": meal["id"], "name": "Solo riso",
                                  "items": [{"food_id": rice["id"], "grams": 100}, {"food_id": rice["id"], "grams": 20}]}]
    with pytest.raises(n.NutritionError):
        n.save_meal(uid, "Vuoto", [])
    with pytest.raises(n.NutritionError, match="grammi"):
        n.save_meal(uid, "Zero", [{"food_id": rice["id"], "grams": 0}])


def test_single_food_remembers_grams_and_goes_first(pantry):
    uid, rice, _, _ = pantry
    assert [f["name"] for f in n.list_foods(uid)] == ["Pollo", "Riso"]
    n.add_entry(uid, MONDAY, "snacks", food_id=rice["id"], grams=60)
    first = n.list_foods(uid)[0]
    assert (first["name"], first["usual_grams"]) == ("Riso", 60)


def test_edit_entry_grams(pantry):
    uid, _, _, meal = pantry
    entry = n.add_entry(uid, MONDAY, "lunch", meal_id=meal["id"])
    assert n.update_entry(uid, entry, [100, 0]) == MONDAY          # 0 = via dal pasto, solo per quel giorno
    assert n.day_data(uid, MONDAY)["totals"]["kcal"] == 350
    assert len(n.list_meals(uid)[0]["items"]) == 2
    for wrong in ([100, 50], [0], [float("nan")], [99999]):
        with pytest.raises(n.NutritionError):
            n.update_entry(uid, entry, wrong)


def test_week_and_complete_day(pantry):
    uid, rice, _, _ = pantry
    n.add_entry(uid, MONDAY, "lunch", food_id=rice["id"], grams=100)
    n.add_entry(uid, SUNDAY, "lunch", food_id=rice["id"], grams=200)
    n.add_entry(uid, "2026-01-12", "lunch", food_id=rice["id"], grams=300)     # settimana dopo
    n.set_day_complete(uid, MONDAY, True)
    data = n.day_data(uid, "2026-01-07")
    assert data["entries"] == [] and data["complete"] is False
    assert [(w["kcal"], w["complete"]) for w in data["week"]] == [(350, True)] + [(0, False)] * 5 + [(700, False)]
    n.set_day_complete(uid, MONDAY, False)
    assert n.day_data(uid, MONDAY)["complete"] is False


def test_bad_day_or_slot(pantry):
    uid, rice, _, _ = pantry
    future = (datetime.now(timezone.utc).date() + timedelta(days=3)).isoformat()
    for day, slot in ((future, "lunch"), ("ieri", "lunch"), (MONDAY, "merenda")):
        with pytest.raises(n.NutritionError):
            n.add_entry(uid, day, slot, food_id=rice["id"], grams=10)
    with pytest.raises(n.NutritionError):
        n.add_entry(uid, MONDAY, "lunch")


def test_portions_come_from_the_source_until_changed(make_user):
    uid = make_user()
    food = n.save_food(uid, "Banana", CHICKEN, source="swiss:381")
    assert [p["name"] for p in food["portions"]] == ["Piccola", "Media", "Grande"]
    n.save_food(uid, "Banana", CHICKEN, food["id"])                                      # portions=None: non cambiano
    n.save_food(uid, "Banana", CHICKEN, food["id"], portions=food["portions"])           # uguali: restano quelle della banca dati
    from src.database import get_connection
    with get_connection() as conn:
        assert conn.execute("SELECT portions FROM foods").fetchone()[0] is None
    changed = n.save_food(uid, "Banana", CHICKEN, food["id"], portions=[{"name": "  La mia ", "grams": 130.04}])
    assert changed["portions"] == n.list_foods(uid)[0]["portions"] == [{"name": "La mia", "grams": 130}]
    assert n.save_food(uid, "Banana", CHICKEN, food["id"], portions=[])["portions"] == []        # tolte apposta: non tornano
    assert n.save_food(uid, "Pane", CHICKEN)["portions"] == []


@pytest.mark.parametrize("portions", [
    [{"name": "", "grams": 10}], [{"name": "x" * 31, "grams": 10}], [{"name": "Fetta", "grams": 0}],
    [{"name": "Fetta", "grams": 10}, {"name": "fetta", "grams": 20}], [{"name": str(i), "grams": 1} for i in range(9)],
])
def test_wrong_portions(make_user, portions):
    uid = make_user()
    with pytest.raises(n.NutritionError):
        n.save_food(uid, "Pane", CHICKEN, portions=portions)
    assert n.list_foods(uid) == []


def test_users_are_isolated(pantry, make_user):
    uid, rice, _, meal = pantry
    entry = n.add_entry(uid, MONDAY, "lunch", meal_id=meal["id"])
    n.set_day_complete(uid, MONDAY, True)
    other = make_user()
    own = n.save_food(other, "Pane", CHICKEN)
    assert [f["name"] for f in n.list_foods(other)] == ["Pane"] and n.list_meals(other) == []
    empty = n.day_data(other, MONDAY)
    assert empty["entries"] == [] and not empty["complete"] and not any(w["kcal"] for w in empty["week"])
    for call in (
        lambda: n.save_food(other, "Mio", RICE, rice["id"]), lambda: n.delete_food(other, rice["id"]),
        lambda: n.save_meal(other, "Mio", [{"food_id": own["id"], "grams": 1}], meal["id"]),
        lambda: n.save_meal(other, "Mio", [{"food_id": rice["id"], "grams": 1}]), lambda: n.delete_meal(other, meal["id"]),
        lambda: n.add_entry(other, MONDAY, "lunch", meal_id=meal["id"]),
        lambda: n.add_entry(other, MONDAY, "lunch", food_id=rice["id"], grams=10),
        lambda: n.update_entry(other, entry, [1, 1]), lambda: n.delete_entry(other, entry),
    ):
        with pytest.raises(n.NotFound):
            call()
    assert n.day_data(uid, MONDAY)["totals"]["kcal"] == 513 and len(n.list_meals(uid)[0]["items"]) == 2


def test_export_and_account_deletion(pantry, make_user):
    uid, _, _, meal = pantry
    n.add_entry(uid, MONDAY, "dinner", meal_id=meal["id"])
    n.set_day_complete(uid, MONDAY, True)
    other = make_user()
    n.save_food(other, "Pane", CHICKEN)
    data = users.export_user_data(uid)["nutrition"]
    assert [f["name"] for f in data["foods_per_100g"]] == ["Pollo", "Riso"]
    assert data["meals"][0]["items"][0] == {"food": "Riso", "grams": 90}
    assert data["diary"][0]["date"] == MONDAY and data["complete_days"] == [MONDAY]
    assert users.delete_user(uid)
    from src.database import get_connection
    with get_connection() as conn:
        for table in ("foods", "meals", "food_entries", "food_days"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table} WHERE user_id = ?", (uid,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM meal_items").fetchone()[0] == 0
    assert len(n.list_foods(other)) == 1


def test_habits_are_the_median_of_the_diary_including_meals(pantry, make_user):
    uid, rice, chicken, meal = pantry
    today = datetime.now(timezone.utc).date()
    for ago, grams in ((3, 60), (2, 80), (200, 500)):        # 200 giorni fa non conta più
        n.add_entry(uid, (today - timedelta(days=ago)).isoformat(), "lunch", food_id=rice["id"], grams=grams)
    n.add_entry(uid, today.isoformat(), "lunch", meal_id=meal["id"])                       # riso 90 g, pollo 180 g
    assert n.food_habits(uid) == {rice["id"]: {"grams": 80, "day": today.isoformat()},
                                  chicken["id"]: {"grams": 180, "day": today.isoformat()}}
    assert n.food_habits(make_user()) == {}
