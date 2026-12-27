"""Crea src/data/usda_foods.json e src/data/food_extras.json dal database USDA FoodData Central, SR Legacy (aprile 2018, CSV).

    python scripts/import_usda_foods.py FoodData_Central_sr_legacy_food_csv_2018-04.zip

Dati di pubblico dominio (CC0): https://fdc.nal.usda.gov/download-datasets
- usda_foods.json: alimenti che mancano nella Banca dati svizzera, scelti e tradotti a mano qui sotto.
- food_extras.json: parole in più per trovare gli alimenti (words) e pesi per pezzo o cucchiaio (portions), anche per quelli svizzeri.
  I pesi sono della parte che si mangia e si leggono dal database: qui si indica solo quale misura usare.
"""
import csv
import io
import json
import sys
import zipfile
from collections import defaultdict
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / "src" / "data"
NUTRIENTS = {"208": "kcal", "203": "protein", "205": "carbs", "204": "fat", "269": "sugars", "606": "saturated", "291": "fiber",
             "307": "salt", "303": "iron", "301": "calcium", "306": "potassium", "401": "vitamin_c"}

# id USDA: (nome, altre parole, categoria)
FOODS = {
    169714: ("Farina di riso", "bianca", "Farine e amidi"), 168898: ("Farina di riso integrale", "", "Farine e amidi"),
    170290: ("Farina di mais integrale", "granturco gialla", "Farine e amidi"), 174288: ("Farina di ceci", "", "Farine e amidi"),
    169741: ("Farina di avena", "", "Farine e amidi"), 169739: ("Farina di orzo", "", "Farine e amidi"),
    172023: ("Farina di miglio", "", "Farine e amidi"), 168943: ("Farina di sorgo", "", "Farine e amidi"),
    170688: ("Bulgur, secco", "", "Cereali"), 170287: ("Bulgur, cotto", "", "Cereali"),
    169745: ("Farro (spelta), secco", "", "Cereali"), 169746: ("Farro (spelta), cotto", "", "Cereali"),
    169699: ("Couscous, secco", "cous cous", "Cereali"),
    169756: ("Riso a chicco lungo, secco", "basmati thai jasmine", "Riso"), 169757: ("Riso a chicco lungo, cotto", "basmati thai jasmine", "Riso"),
    169726: ("Riso selvatico, secco", "", "Riso"), 168897: ("Riso selvatico, cotto", "", "Riso"),
    169742: ("Noodles di riso, secchi", "vermicelli spaghetti di riso", "Pasta"), 168914: ("Noodles di riso, cotti", "vermicelli spaghetti di riso", "Pasta"),
    169755: ("Noodles all'uovo, secchi", "", "Pasta"), 169762: ("Noodles all'uovo, cotti", "", "Pasta"),
    168906: ("Noodles soba, secchi", "grano saraceno", "Pasta"), 168907: ("Noodles soba, cotti", "grano saraceno", "Pasta"),
    172816: ("Pane arabo (pita)", "", "Pane"), 174916: ("Pane arabo (pita) integrale", "", "Pane"),
    173242: ("Tortilla di grano", "wrap tortillas", "Pane"), 175036: ("Tortilla di mais", "tortillas", "Pane"),
    172746: ("Cracker salati", "crackers", "Cracker e gallette"), 172749: ("Cracker integrali", "crackers", "Cracker e gallette"),
    170894: ("Yogurt greco 0%", "magro bianco", "Yogurt"), 170903: ("Yogurt greco 2%", "parzialmente scremato bianco", "Yogurt"),
    171304: ("Yogurt greco intero", "bianco", "Yogurt"), 170904: ("Kefir magro", "bianco", "Yogurt"),
    170850: ("Provolone", "", "Formaggi"), 171249: ("Pecorino romano", "", "Formaggi"), 173435: ("Caprino fresco", "formaggio di capra", "Formaggi"),
    173418: ("Formaggio cremoso spalmabile", "philadelphia", "Formaggi"),
    170271: ("Cioccolato fondente 45-59%", "", "Cioccolato"), 170272: ("Cioccolato fondente 60-69%", "", "Cioccolato"),
    170273: ("Cioccolato fondente 70-85%", "", "Cioccolato"),
    172941: ("Fesa di tacchino a fette", "affettato", "Affettati"), 171116: ("Pollo macinato, crudo", "tritato", "Pollame"),
    172850: ("Tacchino macinato, crudo", "tritato", "Pollame"), 172410: ("Anatra, senza pelle, cruda", "", "Pollame"),
    174481: ("Struzzo macinato, crudo", "", "Pollame"),
    173703: ("Pesce spada, crudo", "", "Pesce"), 173704: ("Pesce spada, cotto", "", "Pesce"), 175142: ("Spigola, cruda", "branzino", "Pesce"),
    173694: ("Spigola, cotta", "branzino", "Pesce"), 175119: ("Sgombro, crudo", "", "Pesce"), 175120: ("Sgombro, cotto", "", "Pesce"),
    175121: ("Sgombro in scatola, sgocciolato", "", "Pesce"), 174182: ("Acciuga, cruda", "alice alici", "Pesce"), 175123: ("Cefalo, crudo", "muggine", "Pesce"),
    175176: ("Tilapia, cruda", "", "Pesce"), 174218: ("Polpo, crudo", "", "Molluschi e crostacei"), 174249: ("Polpo, cotto", "", "Molluschi e crostacei"),
    174215: ("Seppia, cruda", "", "Molluschi e crostacei"), 174214: ("Vongole, crude", "", "Molluschi e crostacei"),
    175172: ("Ostrica, cruda", "", "Molluschi e crostacei"), 174208: ("Astice, crudo", "aragosta", "Molluschi e crostacei"),
    174204: ("Granchio, crudo", "", "Molluschi e crostacei"),
    175205: ("Fave, secche", "", "Legumi"), 170377: ("Fave fresche, crude", "", "Legumi"), 173753: ("Fave secche, cotte", "", "Legumi"),
    172423: ("Lupini, secchi", "", "Legumi"), 172424: ("Lupini, cotti", "", "Legumi"), 174284: ("Lenticchie rosse, secche", "decorticate", "Legumi"),
    173734: ("Fagioli neri, secchi", "", "Legumi"), 172428: ("Piselli spezzati, secchi", "", "Legumi"),
    168604: ("Tahina", "crema di sesamo tahin tahini", "Noci e semi"), 168588: ("Burro di mandorle", "crema", "Noci e semi"),
    170568: ("Mandorle pelate", "farina di mandorle", "Noci e semi"), 170182: ("Noci pecan", "", "Noci e semi"),
    170178: ("Noci di macadamia", "", "Noci e semi"), 170148: ("Semi di canapa, decorticati", "", "Noci e semi"),
    170460: ("Passata di pomodoro", "", "Verdure"), 170381: ("Cime di rapa, crude", "friarielli", "Verdure"),
    169205: ("Carciofo, crudo", "", "Verdure"), 169383: ("Peperone giallo, crudo", "", "Verdure"), 168155: ("Lime, crudo", "", "Frutta"),
    168191: ("Datteri medjool", "", "Frutta secca"),
    173180: ("Proteine del siero del latte, in polvere", "whey concentrate", "Integratori"), 173177: ("Proteine isolate del siero del latte, in polvere", "whey", "Integratori"),
    173181: ("Proteine della soia, in polvere", "", "Integratori"),
}

# Altri modi di chiamare gli alimenti svizzeri
WORDS = {
    482: "grana padano reggiano", 72: "latte di soia", 14129: "latte di soia", 14114: "latte di avena", 14130: "latte di avena", 13450: "latte di riso",
    14133: "latte di riso", 14113: "latte di mandorla", 14131: "latte di mandorla", 14124: "latte di cocco bevanda", 196: "fondente", 950: "crackers",
    14191: "cous cous", 426: "amido di mais maizena", 425: "farina di mais", 505: "cottage fiocchi di latte", 14207: "philadelphia", 591: "extravergine evo",
    458: "radicchio rosso", 52: "bianco", 587: "bianco 0%", 375: "funghi", 757: "sarda", 760: "merluzzo", 836: "brioche",
}

S, M, L = ("Piccola", "small"), ("Media", "medium"), ("Grande", "large")
SM, MM = ("Piccolo", "small"), ("Medio", "medium")
SPOONS = [("Cucchiaino", "tsp"), ("Cucchiaio", "tablespoon")]
# alimenti (numero = id svizzero, "u" + numero = id USDA) -> (id USDA da cui leggere i pesi, [(etichetta, inizio della misura)])
PORTIONS = [
    ([381], 173944, [S, M, L]), ([378], 171688, [S, M, L]), ([382], 169118, [S, M, L]), ([401], 169928, [S, M, L]), ([404], 169914, [S, M, L]),
    ([405], 169097, [S, ("Media", "fruit"), L]), ([397], 169105, [SM, MM, L]), ([395], 168153, [("Kiwi", "fruit")]),
    ([379], 171697, [("Albicocca", "apricot")]), ([474, 479], 169949, [("Prugna", "fruit")]), ([386], 173021, [SM, MM, L]),
    ([385], 167762, [S, M, L]), ([394], 171719, [("Ciliegia", "cherry")]), ([396], 169910, [("Mango", "fruit")]),
    ([393], 169941, [("Cachi", "fruit")]), ([398], 167746, [("Limone", "fruit (2-1/8")]), ([388], 174673, [("Mezzo pompelmo", "=fruit")]),
    ([478], 174683, [("10 acini", "=grapes")]), ([377], 169124, [("Fetta", "slice (3-1/2")]), ([402], 167765, [("Fetta", "wedge")]),
    ([399], 169092, [("Fetta media", "wedge, medium"), ("Fetta grande", "wedge, large")]), ([986], 169108, [("Frutto", "fruit")]),
    ([13882], 169134, [("Melagrana", "pomegranate")]), ([13883], 169086, [("Litchi", "fruit")]), ([390], 167755, [("10 lamponi", "=raspberries")]),
    ([380], 171706, [("Avocado", "fruit")]), (["u168155"], 168155, [("Lime", "fruit")]),
    ([384], 171726, [("Dattero", "date")]), (["u168191"], 168191, [("Dattero", "date")]), ([387], 174665, [("Fico", "fig")]), ([475], 168162, [("Prugna", "prune")]),
    ([355], 170393, [S, M, L]), ([348], 170457, [("Ciliegino", "cherry"), ("Perino", "italian"), ("Medio", "medium"), ("Grande", "large whole")]),
    ([367], 169291, [S, M, L]), ([368], 170000, [S, M, L]), ([360], 170108, [SM, MM, L]), ([359], 170427, [SM, MM]), (["u169383"], 169383, [("Peperone", "pepper")]),
    ([354], 168409, [("Cetriolo", "cucumber")]), ([356], 169230, [("Spicchio", "clove")]), ([366], 169988, [("Gambo", "stalk, medium")]),
    ([456], 169276, [("Ravanello", "medium")]), ([443, 14161, 14162], 168389, [("Asparago", "spear, medium")]), ([363], 170383, [("Cavolino", "sprout")]),
    ([451], 169145, [("Barbabietola", "beet")]), ([447], 170404, [("Cespo", "head")]), (["u169205"], 169205, [("Medio", "artichoke, medium"), ("Grande", "artichoke, large")]),
    ([375], 169251, [SM, MM, L]), ([813], 170026, [("Piccola", "potato small"), ("Media", "potato medium"), ("Grande", "potato large")]),
    ([13406], 168482, [("Patata", "sweetpotato")]),
    # Le uova americane pesano meno di quelle europee della stessa taglia: S europea = medium, M = large, L = extra large
    ([290], 171287, [("Taglia S", "medium"), ("Taglia M", "large"), ("Taglia L", "extra large")]), ([1070], 173424, [("Uovo", "large")]),
    ([411], 172183, [("Albume", "large")]), ([410], 172184, [("Tuorlo", "large")]),
    ([826, 827], 174924, [("Fetta", "slice")]), ([825, 14109], 172688, [("Fetta", "slice")]), ([929, 930], 171372, [("Fetta", "rusk")]),
    ([802], 170250, [("Galletta", "cake")]), ([836, 834], 174987, [("Piccolo", "croissant, small"), ("Medio", "croissant, medium"), ("Grande", "croissant, large")]),
    (["u172816"], 172816, [("Pane", "pita, large")]), (["u174916"], 174916, [("Piccolo", "pita, small"), ("Grande", "pita, large")]),
    (["u173242"], 173242, [("Piccola", "tortilla, medium"), ("Media", "tortilla (approx 7-8"), ("Grande", "tortilla (approx 10")]), (["u175036"], 175036, [("Tortilla", "tortilla")]),
    (["u172746"], 172746, [("Cracker", "cracker square")]), (["u172749"], 172749, [("Cracker", "cracker")]), (["u170894"], 170894, [("Vasetto", "container")]),
    ([273], 170567, [("10 mandorle", "almond", 10)]), ([270], 170581, [("10 nocciole", "nuts", 10)]), ([271], 170187, [("Noce", "cup, in shell", 1 / 7)]),
    ([492], 169096, [("Oliva", "olive")]), ([493], 169094, [("Oliva", "large")]), (["u172941"], 172941, [("Fetta", "slice")]),
    ([591, 598, 596, 600, 603, 412, 592], 171413, SPOONS), ([472], 169640, [("Cucchiaio", "tbsp")]), ([470, 471], 169655, [("Cucchiaino", "tsp"), ("Zolletta", "serving 1 cube")]),
    ([482], 171247, [("Cucchiaio", "tbsp")]), ([696, 697], 169641, [("Cucchiaio", "tbsp")]), ([751], 172470, [("Cucchiaio", "tbsp")]),
    (["u168604"], 168604, [("Cucchiaio", "tbsp")]), (["u168588"], 168588, [("Cucchiaio", "tbsp")]), ([49, 14297, 51], 173410, [("Cucchiaio", "tbsp")]),
]


def main(path: str) -> None:
    archive = zipfile.ZipFile(path)

    def rows(name: str):
        full = next(n for n in archive.namelist() if n.endswith("/" + name))
        return csv.DictReader(io.TextIOWrapper(archive.open(full), encoding="utf-8-sig"))

    numbers = {r["id"]: r["nutrient_nbr"] for r in rows("nutrient.csv")}
    raw, weights = defaultdict(dict), defaultdict(list)
    for r in rows("food_nutrient.csv"):
        key = NUTRIENTS.get(numbers.get(r["nutrient_id"]))
        if key and int(r["fdc_id"]) in FOODS:
            raw[int(r["fdc_id"])][key] = float(r["amount"])
    for r in rows("food_portion.csv"):
        weights[int(r["fdc_id"])].append((float(r["amount"]), (r["modifier"] or r["portion_description"]).strip().lower(), float(r["gram_weight"])))

    foods = []
    for food_id, (name, more, category) in FOODS.items():
        v = raw[food_id]
        v["carbs"] = max(0, v["carbs"] - v.get("fiber", 0))      # in America i carboidrati comprendono le fibre, in Europa no
        if "salt" in v:
            v["salt"] *= 2.5 / 1000                              # sodio in mg -> sale in g
        foods.append([food_id, name, more, category, [round(v[k], 2) if k in v else None for k in NUTRIENTS.values()]])
        assert None not in foods[-1][4][:4], name

    portions = {}
    for targets, source, wanted in PORTIONS:
        found = []
        for label, start, *times in wanted:
            exact = start.startswith("=")
            amount, _, grams = next((w for w in weights[source] if (w[1].split(" (")[0] == start[1:] if exact else w[1].startswith(start))), (0, 0, 0))
            assert amount, f"misura non trovata: {source} {start} in {weights[source]}"
            found.append([label, round(grams / (1 if exact else amount) * (times[0] if times else 1), 1)])
        for target in targets:
            portions[f"usda:{target[1:]}" if isinstance(target, str) else f"swiss:{target}"] = found

    head = json.dumps({"source": "USDA FoodData Central, SR Legacy", "version": "aprile 2018", "columns": list(NUTRIENTS.values())}, ensure_ascii=False)
    lines = ",\n".join(json.dumps(f, ensure_ascii=False, separators=(",", ":")) for f in foods)
    (DATA / "usda_foods.json").write_text(f'{head[:-1]}, "foods": [\n{lines}\n]}}\n', encoding="utf-8")
    extras = {"words": {f"swiss:{k}": v for k, v in WORDS.items()}, "portions": portions}
    (DATA / "food_extras.json").write_text(json.dumps(extras, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"{len(foods)} alimenti, {len(portions)} alimenti con le porzioni")


if __name__ == "__main__":
    main(sys.argv[1])
