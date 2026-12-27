"""Pesi per pezzo o cucchiaio («Media» = 118 g): quelli proposti per gli alimenti delle banche dati e quelli scelti dall'utente."""
import json
from functools import lru_cache
from pathlib import Path

DATA = Path(__file__).resolve().parent / "data"


@lru_cache(maxsize=1)
def extras() -> dict:
    return json.loads((DATA / "food_extras.json").read_text(encoding="utf-8"))


def default_portions(source: str | None) -> list[dict]:
    """Porzioni proposte per un alimento, in base alla provenienza («swiss:381», «usda:173944»)."""
    return [{"name": name, "grams": grams} for name, grams in extras()["portions"].get(source or "", [])]
