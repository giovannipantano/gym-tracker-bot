"""Crea src/data/swiss_foods.json dalla Banca dati svizzera dei valori nutritivi (file Excel in italiano).

Serve solo quando esce una versione nuova della banca dati, sul PC di sviluppo:
    pip install openpyxl
    python scripts/import_swiss_foods.py Banca_dati_svizzera_dei_valori_nutritivi.xlsx
Il file si scarica da https://naehrwertdaten.ch/it/downloads/ (uso libero, anche commerciale, citando la fonte).
Si tengono gli alimenti generici; i piatti pronti e le ricette («Cibi») restano fuori.
"""
import json
import re
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "src" / "data" / "swiss_foods.json"
COLUMNS = {
    "kcal": "Energia, kilocalorie (kcal)", "protein": "Proteine (g)", "carbs": "Glucidi, disponibili (g)", "fat": "Lipidi, totali (g)",
    "sugars": "Zuccheri (g)", "saturated": "Acidi grassi, saturi (g)", "fiber": "Fibra alimentare (g)", "salt": "Sale (NaCl) (g)",
    "iron": "Ferro (Fe) (mg)", "calcium": "Calcio (Ca) (mg)", "potassium": "Potassio (K) (mg)", "vitamin_c": "Vitamina C (acido ascorbico) (mg)",
}
# Precisazioni che allungano il nome senza aiutare a scegliere
NOISE = re.compile(r"\s*\((?:senza (?:aggiunta|agigunta)[^)]*|senza sale|sale non iodato)\)", re.I)


def value(cell):
    """Numero; tracce e «meno di» valgono 0; «nd» = non disponibile."""
    if isinstance(cell, (int, float)):
        return round(cell, 2)
    text = str(cell or "").strip().lower()
    return 0 if text == "tr." or text.startswith("<") else None


def main(path: str) -> None:
    from openpyxl import load_workbook
    rows = list(load_workbook(path, read_only=True).worksheets[0].iter_rows(values_only=True))
    header = list(rows[2])
    index = {key: header.index(title) for key, title in COLUMNS.items()}
    foods = []
    for row in rows[3:]:
        categories = [c.split("/")[0].strip() for c in str(row[5] or "").split(";")]
        if row[0] is None or set(categories) == {"Cibi"}:
            continue
        values = [value(row[i]) for i in index.values()]
        if None in values[:4]:
            continue
        name = " ".join(NOISE.sub("", str(row[3])).split()).strip(" ,")
        foods.append([int(row[0]), name, str(row[4] or "").strip(), str(row[5]).split(";")[0].split("/")[-1].strip(), values])
    data = {"source": "Banca dati svizzera dei valori nutritivi, Ufficio federale della sicurezza alimentare e di veterinaria (USAV)",
            "version": " ".join(re.findall(r"V [\d.]+", str(rows[0][0]))), "columns": list(COLUMNS), "foods": foods}
    OUT.parent.mkdir(exist_ok=True)
    lines = ",\n".join(json.dumps(f, ensure_ascii=False, separators=(",", ":")) for f in foods)
    head = json.dumps({k: v for k, v in data.items() if k != "foods"}, ensure_ascii=False)
    OUT.write_text(f'{head[:-1]}, "foods": [\n{lines}\n]}}\n', encoding="utf-8")
    print(f"{len(foods)} alimenti in {OUT}")


if __name__ == "__main__":
    main(sys.argv[1])
