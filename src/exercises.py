"""
Rinomina di un esercizio in tutti i dati dell'utente.

Gli esercizi sono riconosciuti dal nome: cambiarlo solo in una scheda spezza il legame con lo storico, i grafici e i pesi
dell'ultima volta. Per questo la rinomina aggiorna insieme serie registrate, TUTTE le schede e gli esercizi preferiti.
"""
import json

from src.database import get_connection
from src.progress import _key

MAX_NAME = 60


class ExerciseError(ValueError):
    """Dati non validi (messaggio in italiano, pronto da mostrare all'utente)."""


def _logged(cursor, user_id: int) -> list[tuple[str, int, int]]:
    """(nome esatto, serie, allenamenti) per ogni grafia registrata dall'utente."""
    return cursor.execute("""
        SELECT s.exercise_name, COUNT(*), COUNT(DISTINCT s.workout_id)
        FROM sets s JOIN workouts w ON w.id = s.workout_id
        WHERE w.user_id = ? GROUP BY s.exercise_name
    """, (user_id,)).fetchall()


def _in_routines(cursor, user_id: int) -> list[tuple[int, int, str, str]]:
    """(id riga, id scheda, nome scheda, nome esercizio)"""
    return cursor.execute("""
        SELECT re.id, r.id, r.name, re.exercise_name
        FROM routine_exercises re JOIN routines r ON r.id = re.routine_id
        WHERE r.user_id = ? ORDER BY r.position, r.id, re.position
    """, (user_id,)).fetchall()


def rename_preview(user_id: int, name: str, new_name: str) -> dict:
    """Cosa cambierebbe: serve a chiedere conferma con parole precise."""
    old, new = _key(name), _key(new_name)
    with get_connection() as conn:
        logged = _logged(conn.cursor(), user_id)
        rows = _in_routines(conn.cursor(), user_id)
    return {
        "sets": sum(count for n, count, _ in logged if _key(n) == old),
        "workouts": sum(count for n, _, count in logged if _key(n) == old),
        "routines": list(dict.fromkeys(routine for _, _, routine, n in rows if _key(n) == old)),
        # Il nuovo nome ha già uno storico suo: i due verrebbero uniti, senza poterli più separare
        "merges": old != new and any(_key(n) == new for n, _, _ in logged),
    }


def rename_exercise(user_id: int, name: str, new_name: str) -> dict:
    old, new, cleaned = _key(name), _key(new_name), " ".join(new_name.split())
    if not cleaned:
        raise ExerciseError("Scrivi il nuovo nome dell'esercizio")
    if len(cleaned) > MAX_NAME:
        raise ExerciseError(f"Il nome può avere al massimo {MAX_NAME} caratteri")
    renamed_sets = 0
    with get_connection() as conn:
        cursor = conn.cursor()
        for spelling, _, _ in _logged(cursor, user_id):
            if _key(spelling) == old:
                cursor.execute("""
                    UPDATE sets SET exercise_name = ?
                    WHERE exercise_name = ? AND workout_id IN (SELECT id FROM workouts WHERE user_id = ?)
                """, (cleaned, spelling, user_id))
                renamed_sets += cursor.rowcount

        rows = _in_routines(cursor, user_id)
        already = {routine_id for _, routine_id, _, n in rows if _key(n) == new} if old != new else set()
        for row_id, routine_id, _, n in rows:
            if _key(n) != old:
                continue
            if routine_id in already:      # la scheda ha già il nuovo nome: niente doppioni
                cursor.execute("DELETE FROM routine_exercises WHERE id = ?", (row_id,))
            else:
                cursor.execute("UPDATE routine_exercises SET exercise_name = ? WHERE id = ?", (cleaned, row_id))

        saved = cursor.execute("SELECT strength_exercises FROM users WHERE id = ?", (user_id,)).fetchone()
        if saved and saved[0]:
            names = {_key(n): n for n in (cleaned if _key(n) == old else n for n in json.loads(saved[0]))}
            cursor.execute("UPDATE users SET strength_exercises = ? WHERE id = ?",
                           (json.dumps(list(names.values()), ensure_ascii=False), user_id))

        # Gli obiettivi del coach seguono il nome; se il nuovo nome ne ha già di suoi, restano quelli
        if old != new:
            cursor.execute("UPDATE OR IGNORE exercise_goals SET exercise_key = ? WHERE user_id = ? AND exercise_key = ?",
                           (new, user_id, old))
            cursor.execute("DELETE FROM exercise_goals WHERE user_id = ? AND exercise_key = ?", (user_id, old))
    return {"name": cleaned, "sets": renamed_sets}
