import json
import urllib.error
from datetime import datetime, timedelta, timezone

import pytest

from src import food_search as fs
from src import nutrition as n
from src.database import get_connection, init_db

NUTELLA = "3017620422003"          # codice valido qualunque: le risposte sono finte
VALUES = {"kcal": 350, "protein": 7, "carbs": 78, "fat": 0.6}


def nutrient(value, unit="g", **more):
    return {"value": value, "unit": unit, "source": "packaging", **more}


def reply(name="Riso Arborio", brands="Marca, Altra", per="100g", **nutrients):
    base = {"energy-kcal": nutrient(350, "kcal"), "proteins": nutrient(7), "carbohydrates": nutrient(78.123), "fat": nutrient(0.6)}
    return {"product": {"product_name": "Rice", "product_name_it": name, "brands": brands,
                        "nutrition": {"aggregated_set": {"per": per, "nutrients": {**base, **nutrients}}}}}


@pytest.fixture
def off(monkeypatch):
    """Open Food Facts finto: `answer` è la risposta (o l'errore), `calls` i codici chiesti."""
    class Off:
        answer, calls = reply(), []
    state = Off()
    state.calls = []

    def fetch(code):
        state.calls.append(code)
        if isinstance(state.answer, Exception):
            raise state.answer
        return state.answer
    monkeypatch.setattr(fs, "_fetch", fetch)
    monkeypatch.setattr(fs, "_off_limit", fs.RateLimiter(14, 60))
    return state


# --- Banca dati svizzera ---

def test_every_simple_food_can_be_saved(make_user):
    foods = fs._foods()
    assert len(foods) > 1100 and len({f["source"] for f in foods}) == len(foods)
    assert [f["name"] for f in foods if n._clean_values(f["values"]) is None] == []


@pytest.mark.parametrize("text, first", [
    ("riso", "Riso integrale, secco"), ("PÀTATE crude", "Patata dolce, cruda"), ("zucchine", "Zucchina, cruda"), ("olio evo", "Olio d'oliva"),
    ("banan", "Banana, cruda"), ("manzo macinato", "Manzo, carne macinata, cruda"), ("feta", "Formaggio in salamoia (di latte di mucca)"),
])
def test_search(text, first):
    assert fs.search_foods(text)[0]["name"] == first


def test_search_tells_raw_from_cooked():
    rice = {f["name"]: f for f in fs.search_foods("riso raffinato")}
    raw, cooked = rice["Riso raffinato, secco"], rice["Riso raffinato, bollito in acqua salata"]
    assert (raw["state"], cooked["state"]) == ("secco", "cotto") and raw["values"]["kcal"] > 2.5 * cooked["values"]["kcal"]
    assert raw["source"].startswith("swiss:") and "_name" not in raw


def test_search_needs_every_word():
    assert fs.search_foods("riso xyz") == fs.search_foods("") == fs.search_foods("a") == fs.search_foods("di") == []
    assert len(fs.search_foods("pa")) == fs.MAX_RESULTS


@pytest.mark.parametrize("text, first", [
    ("farina di riso", "Farina di riso"), ("yogurt greco", "Yogurt greco 0%"), ("bulgur", "Bulgur, secco"), ("branzino", "Spigola, cruda"),
    ("latte di soia", "Bevanda a base di soia, naturale"), ("grana padano", "Parmigiano"), ("olio extravergine di oliva", "Olio d'oliva"),
    ("pesche", "Pesca noce, cruda"), ("arance", "Arancia, cruda"), ("fichi", "Fico, crudo"),
])
def test_foods_added_from_usda_and_other_names(text, first):
    assert fs.search_foods(text)[0]["name"] == first


def test_similar_words_are_not_confused():
    assert not any("Pesce" in f["name"] for f in fs.search_foods("pesche"))
    assert not any("salamoia" in f["name"] for f in fs.search_foods("salame"))


def test_american_carbohydrates_do_not_include_fibre():
    v = fs.search_foods("farina di ceci")[0]["values"]
    assert v["carbs"] < 50 and v["fiber"] > 10 and abs(v["protein"] * 4 + v["carbs"] * 4 + v["fat"] * 9 + v["fiber"] * 2 - v["kcal"]) < 40


def test_extras_refer_to_existing_foods():
    from src.portions import extras
    known = {f["source"] for f in fs._foods()}
    assert set(extras()["words"]) | set(extras()["portions"]) <= known
    banana = fs.search_foods("banana")[0]
    assert banana["portions"][1] == {"name": "Media", "grams": 118}


# --- Codice a barre ---

@pytest.mark.parametrize("code, text", [("3017620422004", "cifre"), ("123", "cifre"), ("abc", "cifre"), ("2012345000001", "interno")])
def test_wrong_barcode(code, text):
    with pytest.raises(n.NutritionError, match=text):
        fs.clean_barcode(code)


def test_american_code_becomes_european():
    assert fs.clean_barcode("036000291452") == fs.clean_barcode("0036000291452") == "0036000291452"
    assert fs.clean_barcode("9638-5074") == "96385074"


def test_product_is_read_once_for_everyone(off, make_user):
    a, b = make_user(), make_user()
    found = fs.lookup_barcode(a, NUTELLA)
    assert (found["name"], found["source"], found["code"]) == ("Riso Arborio Marca", "off", NUTELLA)
    assert found["values"]["carbs"] == 78.12 and found["values"]["fiber"] is None
    assert fs.lookup_barcode(b, NUTELLA) == found and off.calls == [NUTELLA]


def test_units_and_estimates(off, make_user):
    off.answer = reply(**{"energy-kcal": nutrient(1, "kcal", modifier="~"), "energy-kj": nutrient(1464, "kJ"), "calcium": nutrient(0.12),
                          "iron": nutrient(2.5, "mg"), "vitamin-c": nutrient(80, "µg"), "fiber": {**nutrient(3), "source": "estimate"},
                          "salt": nutrient("tanto"), "sugars": nutrient(3, "tazze")})
    v = fs.lookup_barcode(make_user(), NUTELLA)["values"]
    assert (v["kcal"], v["calcium"], v["iron"], v["vitamin_c"]) == (350, 120, 2.5, 0.08)
    assert v["fiber"] is v["salt"] is v["sugars"] is None          # stimati o illeggibili: meglio vuoti


def test_values_per_serving_are_not_used(off, make_user):
    off.answer = reply(per="serving")
    found = fs.lookup_barcode(make_user(), NUTELLA)
    assert found["name"] and not any(v is not None for v in found["values"].values())


@pytest.mark.parametrize("answer", [None, {}, {"product": None}, {"product": {"brands": ""}}])
def test_missing_product_asked_again_only_after_a_day(off, make_user, answer):
    uid = make_user()
    off.answer = answer
    for _ in range(2):
        with pytest.raises(n.NotFound):
            fs.lookup_barcode(uid, NUTELLA)
    assert len(off.calls) == 1
    old = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    with get_connection() as conn:
        conn.execute("UPDATE barcode_products SET fetched_at = ?", (old,))
    off.answer = reply()
    assert fs.lookup_barcode(uid, NUTELLA)["name"]


def test_network_problems(off, make_user):
    uid = make_user()
    for error in (urllib.error.URLError("rete"), TimeoutError(), urllib.error.HTTPError("u", 503, "x", {}, None), json.JSONDecodeError("x", "", 0)):
        off.answer = error
        with pytest.raises(fs.Unavailable):
            fs.lookup_barcode(uid, NUTELLA)
    off.answer = reply()
    fs.lookup_barcode(uid, NUTELLA)
    with get_connection() as conn:         # copia vecchia: se il sito non risponde si usa lo stesso
        conn.execute("UPDATE barcode_products SET fetched_at = '2020-01-01T00:00:00+00:00'")
    off.answer = TimeoutError()
    assert fs.lookup_barcode(uid, NUTELLA)["name"] == "Riso Arborio Marca"


def test_limit_towards_open_food_facts(off, make_user, monkeypatch):
    uid = make_user()
    monkeypatch.setattr(fs, "_off_limit", fs.RateLimiter(1, 60))
    fs.lookup_barcode(uid, NUTELLA)
    with pytest.raises(fs.Unavailable, match="riprova"):
        fs.lookup_barcode(uid, "96385074")
    assert fs.lookup_barcode(uid, NUTELLA) and len(off.calls) == 1


def test_own_product_recognised_only_by_its_owner(off, make_user):
    a, b = make_user(), make_user()
    food = n.save_food(a, "Il mio riso", VALUES, source="off", barcode=NUTELLA)
    assert (food["source"], food["barcode"]) == ("off", NUTELLA)
    assert fs.lookup_barcode(a, NUTELLA) == {"code": NUTELLA, "food_id": food["id"]} and off.calls == []
    assert "food_id" not in fs.lookup_barcode(b, NUTELLA)
    n.save_food(a, "Riso rinominato", VALUES, food["id"])                       # modificarlo non cancella il codice
    assert fs.lookup_barcode(a, NUTELLA)["food_id"] == food["id"]


@pytest.mark.parametrize("extra", [{"source": "altro"}, {"source": "swiss:x"}, {"barcode": "12"}])
def test_wrong_source_or_barcode(make_user, extra):
    with pytest.raises(n.NutritionError):
        n.save_food(make_user(), "Riso", VALUES, **extra)


def test_new_columns_added_to_previous_version(make_user):
    uid = make_user()
    n.save_food(uid, "Riso", VALUES)
    with get_connection() as conn:
        conn.execute("ALTER TABLE foods DROP COLUMN source")
        conn.execute("ALTER TABLE foods DROP COLUMN barcode")
    init_db()
    food = n.list_foods(uid)[0]
    assert (food["name"], food["source"], food["barcode"], food["values"]["kcal"]) == ("Riso", None, None, 350)


def test_basic_foods_can_be_saved_and_cover_every_macro(make_user):
    uid, basics = make_user(), fs.basic_foods()
    for food in basics:
        n.save_food(uid, food["name"], food["values"], source=food["source"], portions=food["portions"])
    for macro in ("protein", "carbs", "fat"):
        assert sum(food["values"][macro] >= 20 for food in basics) >= 2
