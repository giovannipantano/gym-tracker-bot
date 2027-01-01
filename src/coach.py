"""
Coach: propone peso e ripetizioni della prossima volta con regole fisse, senza modelli da addestrare.

Come ragiona («doppia progressione»), separatamente per le serie pesanti e per le back off:
1. sotto il massimo dell'intervallo: stesso peso e una ripetizione in più;
2. tutte le serie al massimo: sale il peso di uno scatto, ma solo se la forza stimata dice che si resta nell'intervallo;
   altrimenti lo scatto è troppo grande e si continua a salire di ripetizioni;
3. due volte di fila sotto il minimo con lo stesso peso: si scende;
4. dopo una pausa lunga si riprende da dove si era.

La forza stimata usa Epley contando anche il RIR (80 kg × 10 con RIR 1 vale come 11 ripetizioni al cedimento).
Senza RIR si suppone di essere arrivati al cedimento: è la stima più prudente e fa salire il peso più tardi.

Le serie si riconoscono dall'ordine: quelle al peso più alto sono «main», quelle più leggere prima sono riscaldamento
(«warmup»), quelle più leggere dopo sono back off («back»). Se per quell'esercizio i back off sono spenti, le serie leggere
dopo sono solo «light»: si ripropongono uguali, senza consigli. Gli obiettivi valgono per l'esercizio, in tutte le schede.
"""
import re
from datetime import date, datetime, timedelta, timezone
from statistics import median

from src.body import list_weights
from src.catalog import guess_muscle_group
from src.database import get_connection
from src.progress import _by_exercise, _key, _load_workouts, _main_kind, _set_kind
from src.routines import list_routines

BANDS = [(3, 5), (5, 8), (6, 10), (8, 12), (10, 15), (12, 20), (15, 25)]   # intervalli proposti dallo storico
DEFAULT_BAND = (8, 12)
HISTORY_SESSIONS = 12        # volte guardate per proporre gli obiettivi
BACK_OFF_LOOK, BACK_OFF_MIN = 3, 2    # back off abituali: presenti in almeno 2 delle ultime 3 volte
BREAK_DAYS = 21              # oltre questi giorni si riprende senza aumenti
MAX_DROP = 0.10              # un calo di peso non supera il 10% (o uno scatto, se da solo vale di più)
MAX_REPS = 50
TIME_STEP = 5                # secondi in più per gli esercizi a tempo
STEPS = (1, 1.25, 2, 2.5, 5)

# Esercizio fermo
STALL_SESSIONS = 4           # volte senza superare il proprio livello migliore
STALL_MIN_HISTORY = 6        # con meno volte non si può dire
STALL_MIN_DAYS = 10          # 4 volte in pochi giorni non sono uno stallo
STALL_WINDOW = 10            # volte guardate
STALL_MARGIN = 0.995         # entro lo 0,5% è lo stesso livello
VOLUME_DAYS = 28
LOW_WEEKLY_SETS = 10         # sotto queste serie a settimana per gruppo muscolare conviene aggiungerne
WEIGHT_LOSS_RATE = 0.0025    # cala almeno dello 0,25% del peso corporeo a settimana


class CoachError(ValueError):
    """Dati non validi (messaggio in italiano, pronto da mostrare all'utente)."""


def _num(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".").replace(".", ",")


def _reps_text(n: int) -> str:
    return "1 ripetizione" if n == 1 else f"{n} ripetizioni"


# ---------------------------------------------------------------------------
# Forza stimata
# ---------------------------------------------------------------------------

def uses_body_weight(name: str) -> bool:
    """Trazioni e dip zavorrati: il carico vero è il corpo più la zavorra."""
    key = _key(name)
    if any(word in key for word in ("lat machine", "macchina", "machine", "assist")):
        return False
    return re.search(r"\b(trazion[ei]|dips?|pull[ -]?ups?|chin[ -]?ups?)\b", key) is not None


def strength_of(s: dict, body: float = 0) -> float:
    return (s["weight"] + body) * (1 + (s["reps"] + (s["rir"] or 0)) / 30)


def predict_reps(strength: float, weight: float, rir: int, body: float = 0) -> int:
    """Ripetizioni attese con quel peso, fermandosi a `rir` dal cedimento."""
    load = weight + body
    return int(30 * (strength / load - 1) - rir + 1e-6) if load > 0 else MAX_REPS


# ---------------------------------------------------------------------------
# Obiettivi: salvati dall'utente oppure proposti da nota e storico
# ---------------------------------------------------------------------------

def parse_note(note: str) -> dict:
    """Intervallo e RIR scritti nella nota della scheda: «8-10 rep + 2 back off», «3x8», «2xmax»."""
    main = note.lower().split("+")[0]
    result = {}
    if re.search(r"\bmax\b|xmax|cediment", main):
        result["rir"] = 0
    if re.search(r"\d\s*(sec|s\b|min|'|\")", main):
        return result
    pair = re.search(r"(\d+)\s*[-–]\s*(\d+)", main)
    single = re.search(r"\d+\s*x\s*(\d+)", main) or re.search(r"(\d+)\s*(?:rep|rip)", main)
    if pair and 1 <= int(pair[1]) < int(pair[2]) <= MAX_REPS:
        result["range"] = (int(pair[1]), int(pair[2]))
    elif single and 1 <= int(single[1]) <= MAX_REPS - 2:
        result["range"] = (int(single[1]), int(single[1]) + 2)
    return result


def notes_back_off(note: str) -> bool:
    return re.search(r"back\s*-?\s*off", note, re.I) is not None


def _band(reps: list[int]) -> tuple[int, int]:
    if not reps:
        return DEFAULT_BAND
    middle = median(reps)
    return min(BANDS, key=lambda b: abs((b[0] + b[1]) / 2 - middle))


def _roles(sets: list[dict]) -> list[str]:
    top = max(s["weight"] for s in sets)
    first = next(i for i, s in enumerate(sets) if s["weight"] == top)
    return ["main" if s["weight"] == top else "warmup" if i < first else "back" for i, s in enumerate(sets)]


def _split(sets: list[dict]) -> dict[str, list[dict]]:
    groups = {"main": [], "back": [], "warmup": []}
    for role, s in zip(_roles(sets), sets):
        groups[role].append(s)
    return groups


def _auto_step(weights: set[float]) -> float:
    """5 kg da 20 in su e 2,5 sotto, come i pulsanti dell'app; più fine se nello storico ci sono pesi intermedi."""
    top = max(weights, default=0)
    fits = [step for step in (5, 2.5, 1.25) if all(abs(w / step - round(w / step)) < 1e-6 for w in weights)]
    finest = fits[0] if fits else 2.5
    return min(finest, 5 if top >= 20 else 2.5)


def auto_goal(sessions: list[list[dict]], note: str = "") -> dict:
    """Obiettivi proposti. La nota della scheda, se indica le ripetizioni, vale più dello storico."""
    recent = [_split(sets) for sets in sessions[-HISTORY_SESSIONS:]]
    parsed = parse_note(note)
    low, high = parsed.get("range") or _band([s["reps"] for g in recent for s in g["main"]])
    back = [s for g in recent for s in g["back"]]
    back_low, back_high = _band([s["reps"] for s in back])
    weights = {s["weight"] for g in recent for role in ("main", "back") for s in g[role] if s["weight"] > 0}
    return {
        "rep_min": low, "rep_max": high, "back_min": back_low, "back_max": back_high,
        "rir": parsed.get("rir", 1), "step": _auto_step(weights),
    }


GOAL_FIELDS = ("rep_min", "rep_max", "back_min", "back_max", "rir", "step")


def _saved_goals(user_id: int) -> dict[str, dict]:
    with get_connection() as conn:
        rows = conn.execute(
            f"SELECT exercise_key, {', '.join(GOAL_FIELDS)}, back_off FROM exercise_goals WHERE user_id = ?", (user_id,)
        ).fetchall()
    return {row[0]: {**dict(zip(GOAL_FIELDS, row[1:7])), "back_off": None if row[7] is None else bool(row[7])} for row in rows}


def save_goal(user_id: int, name: str, goal: dict) -> None:
    key = _key(name)
    if not key:
        raise CoachError("Manca il nome dell'esercizio")
    for low, high in (("rep_min", "rep_max"), ("back_min", "back_max")):
        if not 1 <= goal[low] < goal[high] <= MAX_REPS:
            raise CoachError("Il minimo di ripetizioni deve essere più basso del massimo")
    if goal["rir"] not in (0, 1, 2) or goal["step"] not in STEPS:
        raise CoachError("RIR o scatto di peso non validi")
    with get_connection() as conn:
        conn.execute(
            f"""INSERT OR REPLACE INTO exercise_goals (user_id, exercise_key, {', '.join(GOAL_FIELDS)}, back_off)
                VALUES (?, ?, {', '.join('?' * len(GOAL_FIELDS))}, ?)""",
            (user_id, key, *(goal[f] for f in GOAL_FIELDS), goal.get("back_off"))
        )


def reset_goal(user_id: int, name: str) -> None:
    """Torna agli obiettivi proposti dall'app."""
    with get_connection() as conn:
        conn.execute("DELETE FROM exercise_goals WHERE user_id = ? AND exercise_key = ?", (user_id, _key(name)))


# ---------------------------------------------------------------------------
# Regole
# ---------------------------------------------------------------------------

def _advise(name: str, now: list[dict], before: list[dict] | None, low: int, high: int, rir: int, step: float,
            body: float | None, days_off: int) -> dict:
    """Consiglio per un gruppo di serie (pesanti o back off): peso, ripetizioni di ogni serie e motivo."""
    weight, reps = now[0]["weight"], [s["reps"] for s in now]
    # Zavorra senza peso corporeo registrato: la stima non avrebbe senso, valgono solo gli intervalli
    estimate = weight > 0 and body is not None
    body = body or 0

    def result(action, new_weight, targets, why, detail):
        return {"action": action, "weight": new_weight, "reps": [min(MAX_REPS, max(1, r)) for r in targets],
                "why": why, "detail": detail}

    if days_off > BREAK_DAYS:
        return result("hold", weight, reps, f"Non lo fai da {days_off} giorni: riprendi da dove eri.",
                      "Dopo una pausa lunga si riparte dagli stessi numeri. Gli aumenti ricominciano dalla volta dopo.")

    if min(reps) >= high:
        if weight == 0:
            return result("reps", 0, [r + 1 for r in reps], f"Sei in cima al tuo intervallo {low}-{high}.",
                          "A corpo libero si sale di ripetizioni. Se diventano troppe, aggiungi una zavorra.")
        new = round(weight + step, 2)
        expected = [predict_reps(strength_of(s, body), new, rir, body) for s in now] if estimate else [low] * len(now)
        if min(expected) >= low:
            targets = [min(e, high) for e in expected]
            margin = f" e tenerne {rir} di riserva" if rir else ""
            detail = (f"Con {_num(new)} kg dovresti farne circa {targets[0]}{margin}: resti nell'intervallo, quindi si sale."
                      if estimate else f"Sali di uno scatto e riparti da {low}.")
            return result("up", new, targets, f"Sei in cima al tuo intervallo {low}-{high}.", detail)
        return result("reps", weight, [r + 1 for r in reps], f"Per ora {_num(step)} kg in più sarebbero troppi.",
                      f"Con {_num(new)} kg ne faresti circa {max(1, min(expected))}, sotto il tuo minimo di {low}. "
                      "Conviene salire ancora di ripetizioni.")

    if weight > 0 and before and before[0]["weight"] == weight and max(reps) < low and max(s["reps"] for s in before) < low:
        new, floor = round(weight - step, 2), min(weight * (1 - MAX_DROP), weight - step)
        strongest = max(strength_of(s, body) for s in now)
        while estimate and new - step >= floor and predict_reps(strongest, new, rir, body) < low:
            new = round(new - step, 2)
        if new > 0:
            expected = predict_reps(strongest, new, rir, body) if estimate else low
            return result("down", new, [min(high, max(low, expected))] * len(now),
                          f"Due volte di fila sotto le {low} ripetizioni.", "Si scende un po' e si riparte: è normale, serve a risalire.")

    # Si sale di una ripetizione nelle serie che non sono ancora in cima
    lowest = min(reps)
    why = (f"L'ultima volta sei rimasto sotto le {low}: riprova." if max(reps) < low
           else f"Ti manca 1 ripetizione per arrivare a {high}." if high - lowest == 1
           else f"Prima arriva a {high} ripetizioni, poi sale il peso.")
    return result("reps", weight, [r + 1 if r < high else r for r in reps], why,
                  f"Il tuo intervallo è {low}-{high}. Il peso sale quando tutte le serie arrivano a {high}.")


def _tag(action: str, delta: float, reps_delta: int) -> str:
    if delta:
        return f"{'+' if delta > 0 else '−'}{_num(abs(delta))} kg"
    if reps_delta > 0:
        return f"+{_reps_text(reps_delta)}"
    return "come prima"


def build_plan(name: str, sessions: list[list[dict]], goal: dict, body: float | None = 0, days_off: int = 0,
               back_off: bool = True) -> dict | None:
    """
    Piano della prossima volta: una voce per ogni serie dell'ultima. `sessions`: serie dell'esercizio, dalla più vecchia.
    `body`: peso corporeo da sommare al carico (0 = non serve, None = servirebbe ma non è registrato).
    `back_off`: False = le serie più leggere dopo quelle pesanti si ripropongono uguali, senza consigli.
    """
    if not sessions:
        return None
    last = sessions[-1]
    kind = _main_kind([(None, last)])
    if any(_set_kind(s) == "time" for s in last):
        if kind != "time" or any(_set_kind(s) != "time" for s in last):
            return None           # serie a tempo e a ripetizioni insieme: nessuna regola sensata
        more = 0 if days_off > BREAK_DAYS else TIME_STEP
        why = f"Non lo fai da {days_off} giorni: riprendi da dove eri." if not more else "Un po' più dell'altra volta."
        sets = [{"role": "main", "weight": s["weight"], "reps": 0, "duration": s["duration"] + more,
                 "last": _last(s), "strength": None} for s in last]
        return {"kind": "time", "goal": goal, "body": 0, "sets": sets, "has_back": False, "action": "time" if more else "hold",
                "tag": f"+{more} secondi" if more else "come prima", "why": why, "detail": why}

    now, before = _split(last), None
    if len(sessions) > 1 and all(_set_kind(s) != "time" for s in sessions[-2]):
        before = _split(sessions[-2])
    ranges = {"main": ("rep_min", "rep_max"), "back": ("back_min", "back_max")}
    advice = {
        role: _advise(name, now[role], before[role] if before else None, goal[low], goal[high], goal["rir"], goal["step"],
                      body, days_off)
        for role, (low, high) in ranges.items() if now[role] and (role == "main" or back_off)
    }
    sets, seen = [], {"main": 0, "back": 0}
    for role, s in zip(_roles(last), last):
        item = {"role": "light" if role == "back" and not back_off else role, "weight": s["weight"], "reps": s["reps"], "duration": None, "last": _last(s), "strength": None}
        if role in advice:
            item.update(weight=advice[role]["weight"], reps=advice[role]["reps"][seen[role]])
            if s["weight"] > 0 and body is not None:
                item["strength"] = round(strength_of(s, body), 3)
            seen[role] += 1
        sets.append(item)

    main = advice["main"]
    first = next(s for s in sets if s["role"] == "main")
    tag = _tag(main["action"], round(main["weight"] - first["last"]["weight"], 2), main["reps"][0] - first["last"]["reps"])
    if tag == "come prima" and main["action"] == "reps":
        tag = "+1 nelle altre serie"       # la prima è già in cima, mancano le successive
    return {
        "kind": kind, "goal": goal, "body": body or 0, "sets": sets, "has_back": "back" in advice,
        "action": main["action"], "tag": tag, "why": main["why"], "detail": main["detail"],
        "back": {k: advice["back"][k] for k in ("action", "why", "detail")} if "back" in advice else None,
    }


def _last(s: dict) -> dict:
    return {k: s[k] for k in ("weight", "reps", "duration", "rir")}


# ---------------------------------------------------------------------------
# Dati dell'utente
# ---------------------------------------------------------------------------

class Coach:
    """Carica una volta sola ciò che serve a dare consigli su più esercizi."""

    def __init__(self, user_id: int, routines: list[dict] | None = None, by_exercise: dict | None = None):
        self.routines = list_routines(user_id) if routines is None else routines
        self.by_exercise = _by_exercise(_load_workouts(user_id, self.routines)) if by_exercise is None else by_exercise
        self.saved = _saved_goals(user_id)
        weights = self.weights = list_weights(user_id)
        self.body = weights[-1]["weight_kg"] if weights else None
        self.notes: dict[str, str] = {}
        self.groups: dict[str, str] = {}
        self.noted_back: dict[str, bool] = {}              # la nota parla di back off: conta quella delle schede in uso
        for routine in sorted(self.routines, key=lambda r: not r["active"]):   # prima le note delle schede in uso
            for e in routine["exercises"]:
                self.groups.setdefault(_key(e["name"]), e["muscle_group"])
                if routine["active"] or _key(e["name"]) not in self.noted_back:
                    self.noted_back[_key(e["name"])] = self.noted_back.get(_key(e["name"]), False) or notes_back_off(e["note"] or "")
                if e["note"] and "range" not in parse_note(self.notes.get(_key(e["name"]), "")):
                    self.notes[_key(e["name"])] = e["note"]

    def _sessions(self, name: str) -> list:
        return self.by_exercise.get(_key(name), [])

    def goal(self, name: str) -> dict:
        key = _key(name)
        if key in self.saved:
            return {**self.saved[key], "saved": True}
        sets = [[s for s in sets if _set_kind(s) != "time"] for _, sets in self._sessions(name)]
        return {**auto_goal([s for s in sets if s], self.notes.get(key, "")), "back_off": None, "saved": False}

    def back_off(self, name: str, sessions: list | None = None) -> tuple[bool, str]:
        """Se l'esercizio ha serie di back off, e perché: «you», «note», «usual» (le si fa di solito) o «none»."""
        key = _key(name)
        chosen = self.saved.get(key, {}).get("back_off")
        if chosen is not None:
            return chosen, "you"
        if self.noted_back.get(key):
            return True, "note"
        recent = (self._sessions(name) if sessions is None else sessions)[-BACK_OFF_LOOK:]
        usual = sum(bool(_split(sets)["back"]) for _, sets in recent) >= BACK_OFF_MIN
        return usual, "usual" if usual else "none"

    def _body_for(self, name: str) -> float | None:
        return self.body if uses_body_weight(name) else 0

    def plan(self, name: str) -> dict | None:
        return self._plan_after(name, self._sessions(name), datetime.now(timezone.utc))

    def _plan_after(self, name: str, sessions: list, when: datetime) -> dict | None:
        """Il piano che si aveva (o si ha) in quel momento, conoscendo solo quelle sedute."""
        if not sessions:
            return None
        days_off = max(0, (when - _utc(sessions[-1][0]["start"])).days)
        return build_plan(name, [sets for _, sets in sessions], self.goal(name), self._body_for(name), days_off,
                          self.back_off(name, sessions)[0])

    # ---- Riepilogo di fine allenamento ----

    def recap(self, workout_id: int, held: bool = False) -> dict | None:
        """
        Obiettivi di quel giorno e cosa fare la prossima volta. `held`: si erano tenuti i pesi di prima, quindi
        l'obiettivo era ripetere l'ultima volta. None se l'allenamento non c'è o è vuoto.
        """
        exercises, changes, workout = [], [], None
        for key, sessions in self.by_exercise.items():
            index = next((i for i, (w, _) in enumerate(sessions) if w["id"] == workout_id), None)
            if index is None:
                continue
            workout, sets = sessions[index]
            name, start, body = sets[0]["name"], _utc(workout["start"]), self._body_for(key) or 0
            after = self._plan_after(name, sessions[:index + 1], start)
            if after is None:
                continue
            before = self._plan_after(name, sessions[:index], start)
            goal = None
            if before and before["kind"] == after["kind"]:
                goal = _first_main(before)
                goal = goal["last"] if held else goal
            done = max(sets, key=lambda s: _result(s, after["kind"], body))
            hit = goal and _result(done, after["kind"], body) >= _result(goal, after["kind"], body) - 1e-6
            exercises.append((sets[0]["id"], {
                "name": name, "done": _short(done), "goal": _short(goal) if goal else None, "hit": hit,
                "missing": goal["reps"] - done["reps"] if goal and not hit and goal["weight"] == done["weight"]
                and goal["reps"] > done["reps"] else None,
                "next": _short(_first_main(after)),
            }))
            if after["kind"] == "kg":
                changes.append(_month_change(sessions[:index + 1], start, body))
        if workout is None or not exercises:
            return None
        changes = [c for c in changes if c is not None]
        names = [e["name"] for _, e in sorted(exercises, key=lambda item: item[0])]
        return {
            "split": workout["split"], "seconds": workout["seconds"],
            "exercises": [e for _, e in sorted(exercises, key=lambda item: item[0])],
            "strength_change": round(100 * sum(changes) / len(changes), 1) if len(changes) >= 2 else None,
            "stalls": [{"name": n, "title": s["title"]} for n in names if (s := self.stall(n))],
        }

    # ---- Esercizio fermo ----

    def stall(self, name: str) -> dict | None:
        """Se la forza stimata è ferma, da quante volte, il motivo più probabile e UNA cosa da cambiare. Altrimenti None."""
        body = self._body_for(name)
        sessions = [(w, [s for s in sets if _set_kind(s) == "kg"]) for w, sets in self._sessions(name)]
        sessions = [(w, sets) for w, sets in sessions if sets][-STALL_WINDOW:]
        now = datetime.now(timezone.utc)
        if body is None or len(sessions) < STALL_MIN_HISTORY or (now - _utc(sessions[-1][0]["start"])).days > BREAK_DAYS:
            return None
        best = [max(sets, key=lambda s: strength_of(s, body)) for _, sets in sessions]
        # Il RIR conta solo se c'è sempre: segnarlo una volta sì e una no sembrerebbe un salto di forza
        with_rir = all(s["rir"] is not None for s in best)
        values = [strength_of(s if with_rir else {**s, "rir": None}, body) for s in best]
        first = next(i for i, v in enumerate(values) if v >= max(values) * STALL_MARGIN)
        count = len(values) - first
        if count < STALL_SESSIONS or (_utc(sessions[-1][0]["start"]) - _utc(sessions[first][0]["start"])).days < STALL_MIN_DAYS:
            return None

        recent = [s["rir"] for _, sets in sessions[first:] for s in _split(sets)["main"] if s["rir"] is not None]
        rir = sum(recent) / len(recent) if recent else None
        target = self.goal(name)["rir"]
        rate = self.weight_rate()
        group = self.groups.get(_key(name)) or guess_muscle_group(name)
        weekly = self.weekly_sets(group) if group != "Altro" else None

        lighter = "Fai una volta più leggera, con circa il 10% in meno e metà delle serie, poi riparti da questo peso."
        options = None
        if rate is not None and rate <= -WEIGHT_LOSS_RATE * self.body:
            cause, reason = "weight", "stai perdendo peso"
            advice = ""
            options = {
                "question": "Sta calando perché lo vuoi tu?",
                "yes": "Allora tenere la forza è già un buon risultato. Non aggiungere serie: punta a mantenere questi pesi.",
                "no": "Allora il freno è il recupero, non il programma. Mangia un po' di più finché il peso non torna stabile.",
            }
        elif rir is not None and rir >= target + 2:
            cause, reason = "easy", "ti fermi lontano dal cedimento"
            advice = f"Porta le serie pesanti a RIR {target}-{target + 1}: spesso basta questo."
        elif rir == 0 and len(recent) >= STALL_SESSIONS and target > 0:
            cause, reason, advice = "tired", "arrivi sempre al cedimento", lighter
        elif weekly is not None and weekly < LOW_WEEKLY_SETS:
            cause, reason = "volume", f"fai poche serie per {_GROUP_TEXT.get(group, group.lower())}"
            advice = "Aggiungi una serie a questo esercizio e tienila per 3-4 settimane."
        else:
            cause, reason, advice = "none", None, lighter

        checks = [{"key": "weight", "label": "Peso, ultime 4 settimane", "value": _rate_text(rate)}]
        if weekly is not None:
            checks.append({"key": "volume", "label": f"Serie a settimana, {group.lower()}", "value": _num(round(weekly, 1))})
        checks.append({"key": "rir", "label": "RIR medio", "value": _num(round(rir, 1)) if rir is not None else "non segnato"})
        flagged = {"weight": "weight", "easy": "rir", "tired": "rir", "volume": "volume"}.get(cause)
        return {
            "sessions": count, "cause": cause,
            "title": f"Fermo da {count} volte. Il motivo più probabile: {reason}." if reason
            else f"Fermo da {count} volte, senza un motivo evidente.",
            "advice": advice, "options": options,
            "checks": [{"label": c["label"], "value": c["value"], "flag": c["key"] == flagged} for c in checks],
        }

    def weight_rate(self) -> float | None:
        """Chili a settimana, confrontando gli ultimi 7 giorni con quelli di circa 4 settimane fa. None se mancano misure."""
        today = datetime.now(timezone.utc).date()
        ages = [((today - date.fromisoformat(w["date"])).days, w["weight_kg"]) for w in self.weights]
        now, before = [a for a in ages if a[0] < 7], [a for a in ages if 21 <= a[0] < 35]
        if not now or not before or len(now) + len(before) < 4:
            return None
        mean = lambda items, i: sum(x[i] for x in items) / len(items)
        return (mean(now, 1) - mean(before, 1)) / (mean(before, 0) - mean(now, 0)) * 7

    def weekly_sets(self, group: str) -> float:
        """Serie a settimana per quel gruppo muscolare nelle ultime 4 settimane, in tutte le schede."""
        since = datetime.now(timezone.utc) - timedelta(days=VOLUME_DAYS)
        total = sum(
            len(sets) for key, sessions in self.by_exercise.items() if (self.groups.get(key) or guess_muscle_group(key)) == group
            for w, sets in sessions if _utc(w["start"]) >= since
        )
        return total / (VOLUME_DAYS / 7)


_GROUP_TEXT = {"Petto": "il petto", "Dorso": "il dorso", "Gambe": "le gambe", "Spalle": "le spalle",
               "Braccia": "le braccia", "Addome": "l'addome"}


def _rate_text(rate: float | None) -> str:
    if rate is None:
        return "poche misure"
    rate = round(rate, 1)
    return f"{'+' if rate > 0 else '−'}{_num(abs(rate))} kg a settimana" if rate else "stabile"


def _utc(start: str) -> datetime:
    return datetime.strptime(start[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


def _first_main(plan: dict) -> dict:
    return next(s for s in plan["sets"] if s["role"] == "main")


def _short(s: dict) -> dict:
    return {k: s[k] for k in ("weight", "reps", "duration")}


def _result(s: dict, kind: str, body: float) -> float:
    """Quanto vale una serie, senza RIR: così 80 × 10 e 85 × 7 si possono confrontare."""
    if kind == "time":
        return s["duration"] or 0
    return s["reps"] if kind == "reps" else (s["weight"] + body) * (1 + s["reps"] / 30)


def _month_change(sessions: list, start: datetime, body: float) -> float | None:
    """Variazione della forza stimata rispetto a circa un mese prima (0,02 = +2%)."""
    best = [((start - _utc(w["start"])).days, max(_result(s, "kg", body) for s in sets)) for w, sets in sessions]
    before = [v for age, v in best if 21 <= age <= 56]
    return max(v for _, v in best[-2:]) / max(before) - 1 if before and max(before) > 0 else None


def exercise_goal(user_id: int, name: str) -> dict:
    coach = Coach(user_id)
    on, why = coach.back_off(name)
    return {"name": " ".join(name.split()), "goal": coach.goal(name), "has_back": on, "back_why": why, "steps": list(STEPS)}
