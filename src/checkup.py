"""Verifica dell'obiettivo ogni 2 settimane, e mantenimento misurato da calorie e peso.

Il peso di un giorno dice poco: si confrontano medie di 7 giorni, a 14 giorni di distanza, con il cambiamento che le
calorie dell'obiettivo fanno prevedere. Una verifica fuori rotta avvisa soltanto; una correzione delle calorie si
propone alla seconda di fila, solo se la giornata è stata seguita davvero, e non si applica mai da sola.
"""
import math
from datetime import date, timedelta

from src import goals, nutrition
from src.body import list_weights
from src.nutrition import NutritionError
from src.progress import _by_exercise, _load_workouts, _main_kind, _points
from src.routines import list_routines

PERIOD = 14                      # giorni tra una verifica e l'altra
MIN_WEIGHTS = 3                  # pesate necessarie in ciascuna delle due settimane confrontate
MIN_DAYS = 10                    # giorni completi su 14 perché le calorie dicano qualcosa
KCAL_OFF = 100                   # scarto dall'obiettivo che spiega da solo un peso fuori rotta
CARBS_WATER = 20                 # grammi di carboidrati al giorno che cambiano in modo visibile l'acqua trattenuta
STILL = 0.25                     # kg: sotto, il peso è «fermo»
SHIFT = 100                      # kcal proposte per volta
MAX_CORRECTION = 500

MAINTENANCE_DAYS, MAINTENANCE_MIN = 28, 20


def _num(value: float, decimals: int = 0) -> str:
    text = f"{abs(value):,.{decimals}f}".replace(",", " ").replace(".", ",").replace(" ", ".")
    return text


def _signed(value: float, decimals: int = 1) -> str:
    text = _num(value, decimals)
    return text if not float(f"{abs(value):.{decimals}f}") else f"{'+' if value > 0 else '−'}{text}"


def _week_weight(weights: list[dict], end: date) -> float | None:
    """Media delle pesate dei 7 giorni che finiscono in `end`; None se sono troppo poche."""
    kilos = [w["weight_kg"] for w in weights if 0 <= (end - date.fromisoformat(w["date"])).days < 7]
    return sum(kilos) / len(kilos) if len(kilos) >= MIN_WEIGHTS else None


def _food(days: dict[str, dict], end: date, length: int = PERIOD) -> list[dict]:
    wanted = ((end - timedelta(days=i)).isoformat() for i in range(length))
    return [days[d] for d in wanted if d in days]


def _strength(workouts: list[dict], end: date) -> float | None:
    """Variazione % della forza: il meglio di queste 2 settimane rispetto alle 2 prima, sugli esercizi fatti in entrambe."""
    changes = []
    for sessions in _by_exercise(workouts).values():
        if _main_kind(sessions) != "kg":
            continue
        now, before = [], []
        for point in _points(sessions, "kg"):
            ago = (end - date.fromisoformat(point["date"])).days
            if 0 <= ago < PERIOD:
                now.append(point["value"])
            elif PERIOD <= ago < 2 * PERIOD:
                before.append(point["value"])
        if now and before:
            changes.append(math.log(max(now) / max(before)))
    return round((math.exp(sum(changes) / len(changes)) - 1) * 100, 1) if changes else None


def _status(kind: str, change: float, expected: float) -> str:
    """ok, slow o fast rispetto all'obiettivo; per il mantenimento up o down."""
    diff = change - expected
    if kind == "maintain":
        return "ok" if abs(diff) <= 0.5 else "up" if diff > 0 else "down"
    ahead = diff if kind == "bulk" else -diff            # positivo: si va più in fretta del previsto
    if ahead < -max(0.3, abs(expected) / 2):
        return "slow"
    return "fast" if ahead > max(0.5, abs(expected)) else "ok"


def _title(kind: str, status: str, change: float, streak: int) -> str:
    if status == "ok":
        return "In linea con l'obiettivo"
    if status == "fast":
        return "Stai scendendo troppo in fretta" if kind == "cut" else "Stai crescendo più in fretta del previsto"
    if kind != "maintain" and abs(change) <= STILL:
        return f"Il peso è fermo da {2 * streak} settimane"
    if kind == "maintain" or (change > 0) != (kind == "bulk"):
        return "Il peso sta salendo" if change > 0 else "Il peso sta scendendo"
    return "Stai scendendo più piano del previsto" if kind == "cut" else "Stai crescendo più piano del previsto"


def _proposal(goal: dict, est: dict | None, higher: bool) -> dict | None:
    """Più o meno 100 kcal, se si può fare in sicurezza. higher: servono più calorie."""
    if not est or not est["adult"] or goal["kind"] not in est["allowed"]:
        return None
    shift = SHIFT if higher else -SHIFT
    kcal = goal["kcal"] + shift
    if abs(goal["correction"] + shift) > MAX_CORRECTION or kcal < est["bmr"] or kcal < goal["protein"] * 4 + goal["fat"] * 9:
        return None
    return {"shift": shift, "from": goal["kcal"], "kcal": kcal}


def goal_check(user_id: int, today: date | None = None) -> dict | None:
    """L'ultima verifica dell'obiettivo in corso. None senza obiettivo; status «waiting» prima delle 2 settimane."""
    goal = goals.active_goal(user_id)
    if not goal:
        return None
    today = today or goals._today()
    start = date.fromisoformat(goal["checks_from"] or goal["start_day"])
    number = (today - start).days // PERIOD
    base = {"kind": goal["kind"], "next": (start + timedelta(days=PERIOD * (max(number, 0) + 1))).isoformat()}
    if number < 1:
        return {**base, "status": "waiting"}

    end = start + timedelta(days=PERIOD * number)
    weights = list_weights(user_id)
    expected = goal["delta"] * PERIOD / goals.KCAL_PER_KG

    def compare(day: date) -> tuple[float, str] | None:
        now, before = _week_weight(weights, day), _week_weight(weights, day - timedelta(days=PERIOD))
        if now is None or before is None:
            return None
        change = round(now - before, 1)
        return change, _status(goal["kind"], change, expected)

    base.update(start=(end - timedelta(days=PERIOD)).isoformat(), end=end.isoformat())
    result = compare(end)
    if result is None:
        return {**base, "status": "missing", "title": "Mancano dati per la verifica",
                "text": f"Servono almeno {MIN_WEIGHTS} pesate a settimana."}
    change, status = result
    previous = compare(end - timedelta(days=PERIOD)) if number > 1 else None
    streak = 2 if status != "ok" and previous and previous[1] == status else 1

    days = nutrition.complete_days(user_id, (end - timedelta(days=2 * PERIOD)).isoformat())
    eaten, before = _food(days, end), _food(days, end - timedelta(days=PERIOD))
    enough = len(eaten) >= MIN_DAYS
    average = lambda items, key: sum(i[key] for i in items) / len(items)       # noqa: E731
    kcal = round(average(eaten, "kcal")) if enough else None
    carbs = round(average(eaten, "carbs")) if enough else None
    carbs_before = round(average(before, "carbs")) if len(before) >= MIN_DAYS else None
    strength = _strength(_load_workouts(user_id, list_routines(user_id)), end)

    off = kcal - goal["kcal"] if enough else 0
    diff = change - expected
    why, todo, proposal = [], "", None
    if not enough:
        why.append(f"Hai segnato come completi {len(eaten)} giorni su {PERIOD}: sono pochi per sapere quanto hai mangiato.")
    elif abs(off) > KCAL_OFF:
        why.append(f"Hai mangiato circa {_num(round(off, -1))} kcal al giorno {'più' if off > 0 else 'meno'} dell'obiettivo.")
    else:
        why.append("Hai rispettato le calorie dell'obiettivo.")
    if carbs is not None and carbs_before is not None and status != "ok":
        if carbs - carbs_before >= CARBS_WATER and diff > 0:
            why.append("I carboidrati in più fanno anche trattenere acqua: una parte del peso può essere quella.")
        elif carbs - carbs_before <= -CARBS_WATER and diff < 0:
            why.append("Con meno carboidrati si perde anche acqua: una parte del calo può essere quella.")
    if goal["kind"] == "cut" and status == "fast" and strength is not None and strength <= -2:
        why.append(f"Anche la forza è scesa del {_num(strength, 1)}%.")

    est = goals.estimate(user_id)
    target, way = goal["target_weight"], goal["delta"]
    reached = target is not None and est is not None and (est["kg"] - target) * way >= 0
    if status == "ok":
        todo = "Continua così."
    elif reached:
        todo = "Hai raggiunto il peso che volevi: puoi passare al mantenimento, da Alimentazione."
    elif abs(off) > KCAL_OFF and (off > 0) == (diff > 0):
        todo = f"Non serve cambiare l'obiettivo: torna a {_num(goal['kcal'])} kcal al giorno."
    elif streak == 1:
        why.append("Da un giorno all'altro il peso può cambiare anche di 1 kg, per acqua, sale e digestione.")
        todo = "Per ora non cambiare nulla. Se tra 2 settimane è ancora così, vediamo se cambiare le calorie."
    elif not enough:
        todo = "Segna come completi i giorni in Alimentazione: così la prossima verifica può proporti un cambiamento."
    else:
        proposal = _proposal(goal, est, higher=diff < 0)
        todo = (f"È la seconda verifica di fila: puoi passare da {_num(goal['kcal'])} a {_num(proposal['kcal'])} kcal al giorno."
                if proposal else "Non ti propongo altre modifiche alle calorie: parlane con un medico o un nutrizionista.")

    planned = f", ne erano previsti {_signed(expected)}" if way else ", l'obiettivo è restare stabile"
    text = f"{_signed(change)} kg in 2 settimane{planned}."
    if status != "ok" and streak == 1:
        text += " Può essere solo acqua."
    return {**base, "status": status, "streak": streak, "title": _title(goal["kind"], status, change, streak), "text": text,
            "why": why, "todo": todo, "proposal": proposal,
            "weight": {"change": change, "expected": round(expected, 1)},
            "kcal": {"average": kcal, "goal": goal["kcal"], "days": len(eaten)},
            "carbs": {"average": carbs, "before": carbs_before}, "strength": strength}


def home_check(user_id: int) -> dict | None:
    """Nella schermata iniziale solo se c'è qualcosa da guardare."""
    check = goal_check(user_id)
    return check if check and check["status"] in ("slow", "fast", "up", "down") else None


def apply_proposal(user_id: int) -> None:
    """Applica la proposta dell'ultima verifica, ricalcolata qui: non ci si fida di quello che manda il telefono."""
    check = goal_check(user_id)
    if not check or not check.get("proposal"):
        raise NutritionError("Non c'è nessuna modifica da applicare")
    goals.correct_maintenance(user_id, check["proposal"]["shift"])


def maintenance(user_id: int, today: date | None = None) -> dict:
    """Calorie con cui il peso resta stabile, da quanto si è mangiato e da quanto è cambiato il peso in 4 settimane."""
    today = today or goals._today()
    est = goals.estimate(user_id)
    eaten = _food(nutrition.complete_days(user_id, (today - timedelta(days=MAINTENANCE_DAYS)).isoformat()), today, MAINTENANCE_DAYS)
    weights = list_weights(user_id)
    now, before = _week_weight(weights, today), _week_weight(weights, today - timedelta(days=21))
    measured = None
    if len(eaten) >= MAINTENANCE_MIN and now is not None and before is not None:
        value = sum(d["kcal"] for d in eaten) / len(eaten) - (now - before) * goals.KCAL_PER_KG / 21
        measured = goals._round_to(value, 10) if 800 <= value <= 7000 else None
    return {"measured": measured, "estimated": est["total"] - est["correction"] if est else None,
            "days": len(eaten), "needed": MAINTENANCE_MIN, "weights": now is not None and before is not None}
