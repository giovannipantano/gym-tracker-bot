import sqlite3
from contextlib import contextmanager

from src.config import DATABASE_PATH
from src.catalog import MUSCLE_GROUPS, canonical_exercise_name, guess_muscle_group


@contextmanager
def get_connection():
    """
    Connessione SQLite con commit/rollback automatici e chiusura garantita.

    Il context manager nativo di sqlite3 non chiude la connessione, e
    `PRAGMA foreign_keys` vale per singola connessione: va quindi impostato qui,
    non solo in init_db(), altrimenti ON DELETE CASCADE non scatta mai.
    """
    conn = sqlite3.connect(DATABASE_PATH, timeout=10)
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    """Crea lo schema e aggiorna in modo non distruttivo un database della versione precedente."""
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("PRAGMA journal_mode = WAL;")

        # --- Account ---------------------------------------------------------
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL UNIQUE COLLATE NOCASE,
                password_hash TEXT NOT NULL,
                email_verified_at TIMESTAMP,
                marketing_opt_in INTEGER NOT NULL DEFAULT 0,
                marketing_consent_at TIMESTAMP,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                strength_exercises TEXT,
                display_name TEXT
            );
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                token_hash TEXT NOT NULL UNIQUE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                expires_at TIMESTAMP NOT NULL,
                last_used_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS email_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                purpose TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                expires_at TIMESTAMP NOT NULL,
                used_at TIMESTAMP
            );
        """)

        # --- Schede di allenamento (una per utente, modificabili) -------------
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS routines (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                name TEXT NOT NULL COLLATE NOCASE,
                notes TEXT NOT NULL DEFAULT '',
                position INTEGER NOT NULL DEFAULT 0,
                inactive_since TIMESTAMP,
                UNIQUE (user_id, name)
            );
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS routine_exercises (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                routine_id INTEGER NOT NULL REFERENCES routines(id) ON DELETE CASCADE,
                position INTEGER NOT NULL,
                exercise_name TEXT NOT NULL,
                muscle_group TEXT NOT NULL DEFAULT 'Altro',
                note TEXT NOT NULL DEFAULT ''
            );
        """)

        # --- Allenamenti -----------------------------------------------------
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS workouts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
                routine_id INTEGER REFERENCES routines(id) ON DELETE SET NULL,
                start_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                end_time TIMESTAMP,
                split_name TEXT NOT NULL,
                is_active INTEGER DEFAULT 1,
                notes TEXT NOT NULL DEFAULT ''
            );
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS sets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                workout_id INTEGER REFERENCES workouts(id) ON DELETE CASCADE,
                exercise_name TEXT NOT NULL,
                set_order INTEGER NOT NULL,
                weight REAL DEFAULT 0.0,
                reps INTEGER DEFAULT 0,
                duration_seconds INTEGER,
                rpe REAL,
                rir INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)

        # --- Peso corporeo (una misurazione al giorno per utente) -------------
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS body_weights (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                measured_on TEXT NOT NULL,
                weight_kg REAL NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (user_id, measured_on)
            );
        """)

        # --- Obiettivi del coach, per esercizio (senza riga: li propone l'app, src/coach.py) ----
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS exercise_goals (
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                exercise_key TEXT NOT NULL,
                rep_min INTEGER NOT NULL,
                rep_max INTEGER NOT NULL,
                back_min INTEGER NOT NULL,
                back_max INTEGER NOT NULL,
                rir INTEGER NOT NULL,
                step REAL NOT NULL,
                back_off INTEGER,
                PRIMARY KEY (user_id, exercise_key)
            );
        """)

        # --- Alimentazione (src/nutrition.py). Valori per 100 g; NULL = non indicato ----
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS foods (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                kcal REAL NOT NULL,
                protein REAL NOT NULL,
                carbs REAL NOT NULL,
                fat REAL NOT NULL,
                sugars REAL,
                saturated REAL,
                fiber REAL,
                salt REAL,
                iron REAL,
                calcium REAL,
                potassium REAL,
                vitamin_c REAL,
                usual_grams REAL,
                last_used TIMESTAMP,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                source TEXT,
                barcode TEXT,
                portions TEXT
            );
        """)
        # Risposte di Open Food Facts, comuni a tutti gli utenti (src/food_search.py). data = 'null': prodotto non trovato
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS barcode_products (
                code TEXT PRIMARY KEY,
                data TEXT NOT NULL,
                fetched_at TEXT NOT NULL
            );
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS meals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                last_used TIMESTAMP,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS meal_items (
                meal_id INTEGER NOT NULL REFERENCES meals(id) ON DELETE CASCADE,
                food_id INTEGER NOT NULL REFERENCES foods(id),
                grams REAL NOT NULL,
                position INTEGER NOT NULL,
                PRIMARY KEY (meal_id, position)
            );
        """)
        # items: copia degli alimenti (nome, grammi, valori) com'erano quel giorno, in JSON
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS food_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                day TEXT NOT NULL,
                slot TEXT NOT NULL,
                name TEXT NOT NULL,
                items TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS food_days (
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                day TEXT NOT NULL,
                complete INTEGER NOT NULL DEFAULT 0,
                steps INTEGER,
                PRIMARY KEY (user_id, day)
            );
        """)

        # --- Obiettivo alimentare (src/goals.py). end_day NULL = in corso, al massimo uno per utente ----
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS body_profiles (
                user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                sex TEXT NOT NULL,
                birth_date TEXT NOT NULL,
                height_cm REAL NOT NULL,
                daily_steps INTEGER NOT NULL,
                consent_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS nutrition_goals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                kind TEXT NOT NULL,
                maintenance INTEGER NOT NULL,
                delta INTEGER NOT NULL,
                protein INTEGER NOT NULL,
                fat INTEGER NOT NULL,
                custom_macros INTEGER NOT NULL DEFAULT 0,
                start_day TEXT NOT NULL,
                start_weight REAL NOT NULL,
                target_weight REAL,
                end_day TEXT,
                end_weight REAL,
                correction INTEGER NOT NULL DEFAULT 0,
                checks_from TEXT
            );
        """)

        # Migrazioni automatiche per database creati dalle versioni precedenti.
        # Le righe esistenti restano con user_id NULL (invisibili a tutti) finché non vengono
        # assegnate a un account con scripts/claim_legacy_data.py.
        cursor.execute("PRAGMA table_info(sets)")
        set_cols = [col[1] for col in cursor.fetchall()]
        if "duration_seconds" not in set_cols:
            cursor.execute("ALTER TABLE sets ADD COLUMN duration_seconds INTEGER")
        # RIR (ripetizioni in riserva prima del cedimento): facoltativo, NULL = non inserito
        if "rir" not in set_cols:
            cursor.execute("ALTER TABLE sets ADD COLUMN rir INTEGER")

        # Esercizi scelti per la «forza rispetto al peso» (elenco JSON); NULL = scelta automatica
        cursor.execute("PRAGMA table_info(users)")
        user_cols = [col[1] for col in cursor.fetchall()]
        if "strength_exercises" not in user_cols:
            cursor.execute("ALTER TABLE users ADD COLUMN strength_exercises TEXT")
        # Nome facoltativo, usato solo per il saluto nella schermata iniziale
        if "display_name" not in user_cols:
            cursor.execute("ALTER TABLE users ADD COLUMN display_name TEXT")

        # Da dove arrivano i valori di un alimento, e il suo codice a barre
        cursor.execute("PRAGMA table_info(foods)")
        food_cols = [col[1] for col in cursor.fetchall()]
        for column in ("source", "barcode", "portions"):      # portions: JSON, NULL = quelle proposte (src/portions.py)
            if column not in food_cols:
                cursor.execute(f"ALTER TABLE foods ADD COLUMN {column} TEXT")

        # Passi del giorno, facoltativi
        cursor.execute("PRAGMA table_info(food_days)")
        if "steps" not in [col[1] for col in cursor.fetchall()]:
            cursor.execute("ALTER TABLE food_days ADD COLUMN steps INTEGER")

        # Verifiche ogni 2 settimane (src/checkup.py). correction: calorie già corrette nel mantenimento stimato;
        # checks_from: giorno da cui contano, se le calorie sono cambiate dopo l'inizio dell'obiettivo
        cursor.execute("PRAGMA table_info(nutrition_goals)")
        goal_cols = [col[1] for col in cursor.fetchall()]
        if "correction" not in goal_cols:
            cursor.execute("ALTER TABLE nutrition_goals ADD COLUMN correction INTEGER NOT NULL DEFAULT 0")
        if "checks_from" not in goal_cols:
            cursor.execute("ALTER TABLE nutrition_goals ADD COLUMN checks_from TEXT")

        # Coach: serie di back off accese (1) o spente (0) dall'utente. NULL = decide l'app
        cursor.execute("PRAGMA table_info(exercise_goals)")
        if "back_off" not in [col[1] for col in cursor.fetchall()]:
            cursor.execute("ALTER TABLE exercise_goals ADD COLUMN back_off INTEGER")

        # Scheda tolta dal giro: da quando (UTC). NULL = attiva
        cursor.execute("PRAGMA table_info(routines)")
        if "inactive_since" not in [col[1] for col in cursor.fetchall()]:
            cursor.execute("ALTER TABLE routines ADD COLUMN inactive_since TIMESTAMP")

        cursor.execute("PRAGMA table_info(workouts)")
        workout_cols = [col[1] for col in cursor.fetchall()]
        if "user_id" not in workout_cols:
            cursor.execute("ALTER TABLE workouts ADD COLUMN user_id INTEGER REFERENCES users(id) ON DELETE CASCADE")
        if "routine_id" not in workout_cols:
            cursor.execute("ALTER TABLE workouts ADD COLUMN routine_id INTEGER REFERENCES routines(id) ON DELETE SET NULL")
        if "notes" not in workout_cols:
            cursor.execute("ALTER TABLE workouts ADD COLUMN notes TEXT NOT NULL DEFAULT ''")

        cursor.execute("CREATE INDEX IF NOT EXISTS idx_workouts_user ON workouts(user_id, is_active, start_time)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_sets_workout_id ON sets(workout_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_email_tokens_user ON email_tokens(user_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_routines_user ON routines(user_id, position)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_routine_exercises_routine ON routine_exercises(routine_id, position)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_foods_user ON foods(user_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_meals_user ON meals(user_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_meal_items_food ON meal_items(food_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_food_entries_user ON food_entries(user_id, day)")
        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_goals_active ON nutrition_goals(user_id) WHERE end_day IS NULL")


# ---------------------------------------------------------------------------
# Allenamenti. OGNI funzione riceve user_id e filtra per esso: un utente non deve
# mai poter leggere o modificare i dati di un altro, nemmeno conoscendo un workout_id.
# ---------------------------------------------------------------------------

def _owns_workout(cursor, user_id: int, workout_id: int) -> bool:
    cursor.execute("SELECT 1 FROM workouts WHERE id = ? AND user_id = ?", (workout_id, user_id))
    return cursor.fetchone() is not None


def start_new_workout(user_id: int, split_name: str, routine_id: int | None = None) -> int:
    with get_connection() as conn:
        cursor = conn.cursor()
        # Chiudi eventuali sessioni rimaste aperte (registrando anche l'orario di fine)
        cursor.execute(
            "UPDATE workouts SET is_active = 0, end_time = CURRENT_TIMESTAMP WHERE user_id = ? AND is_active = 1",
            (user_id,)
        )
        cursor.execute(
            "INSERT INTO workouts (user_id, split_name, routine_id, is_active) VALUES (?, ?, ?, 1)",
            (user_id, split_name, routine_id)
        )
        return cursor.lastrowid


def get_active_workout(user_id: int):
    """(id, split_name, start_time, routine_id) della sessione attiva, o None."""
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """SELECT id, split_name, start_time, routine_id FROM workouts
               WHERE user_id = ? AND is_active = 1 ORDER BY id DESC LIMIT 1""",
            (user_id,)
        )
        return cursor.fetchone()


def end_active_workout(user_id: int, workout_id: int) -> bool:
    with get_connection() as conn:
        # CURRENT_TIMESTAMP (UTC) come start_time: usare l'ora locale falserebbe la durata
        cursor = conn.execute(
            "UPDATE workouts SET is_active = 0, end_time = CURRENT_TIMESTAMP WHERE id = ? AND user_id = ?",
            (workout_id, user_id)
        )
        return cursor.rowcount > 0


def _user_exercise_names(cursor, user_id: int) -> list[str]:
    cursor.execute("""
        SELECT re.exercise_name
        FROM routine_exercises re
        JOIN routines r ON r.id = re.routine_id
        WHERE r.user_id = ?
    """, (user_id,))
    return [row[0] for row in cursor.fetchall()]


def log_sets_batch(user_id: int, workout_id: int, exercise: str, entries: list) -> bool:
    """
    Registra le serie in un workout dell'utente. False se il workout non è suo.

    Ogni entry è un dizionario {"weight", "reps", "duration", "rir"} oppure una tupla
    (peso, reps) / (peso, reps, durata_in_secondi) / (peso, reps, durata, rir).
    Il RIR è facoltativo: None significa "non inserito" (0 invece vuol dire cedimento).
    """
    with get_connection() as conn:
        cursor = conn.cursor()
        if not _owns_workout(cursor, user_id, workout_id):
            return False

        # Stessa ortografia degli esercizi nelle schede dell'utente ("panca" -> "Panca")
        exercise = canonical_exercise_name(exercise, _user_exercise_names(cursor, user_id))

        # MAX e non COUNT: dopo aver eliminato una serie intermedia il numero d'ordine non deve ripetersi
        cursor.execute(
            "SELECT COALESCE(MAX(set_order), 0) FROM sets WHERE workout_id = ? AND LOWER(TRIM(exercise_name)) = LOWER(?)",
            (workout_id, exercise)
        )
        current_count = cursor.fetchone()[0]

        to_insert = []
        for e in entries:
            if isinstance(e, dict):
                w = e.get("weight", 0.0) or 0.0
                r = e.get("reps", 0) or 0
                d = e.get("duration", None)
                rir = e.get("rir", None)
            elif isinstance(e, (list, tuple)):
                w = float(e[0]) if len(e) > 0 and e[0] is not None else 0.0
                r = int(e[1]) if len(e) > 1 and e[1] is not None else 0
                d = int(e[2]) if len(e) > 2 and e[2] is not None else None
                rir = e[3] if len(e) > 3 else None
            else:
                continue

            current_count += 1
            to_insert.append((workout_id, exercise, current_count, w, r, d, None if rir is None else int(rir)))

        cursor.executemany(
            """INSERT INTO sets (workout_id, exercise_name, set_order, weight, reps, duration_seconds, rir)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            to_insert
        )
        return True


def get_workout_summary(user_id: int, workout_id: int):
    with get_connection() as conn:
        cursor = conn.cursor()
        # Raggruppa senza distinguere maiuscole/minuscole, nell'ordine di inserimento
        cursor.execute("""
            SELECT MIN(s.exercise_name), COUNT(*), SUM(s.weight * s.reps), MAX(s.weight)
            FROM sets s
            JOIN workouts w ON w.id = s.workout_id
            WHERE s.workout_id = ? AND w.user_id = ?
            GROUP BY LOWER(TRIM(s.exercise_name))
            ORDER BY MIN(s.id)
        """, (workout_id, user_id))
        return cursor.fetchall()


def get_recent_workouts(user_id: int, limit: int = 10, offset: int = 0):
    """Allenamenti terminati, dal più recente. `offset` permette di scorrere la cronologia a pagine."""
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT w.id, w.start_time, w.split_name,
                   COUNT(DISTINCT LOWER(TRIM(s.exercise_name))) as num_exercises,
                   COUNT(s.id) as total_sets,
                   COALESCE(SUM(s.weight * s.reps), 0) as total_volume,
                   w.notes,
                   CAST(strftime('%s', w.end_time) AS INTEGER) - CAST(strftime('%s', w.start_time) AS INTEGER)
            FROM workouts w
            LEFT JOIN sets s ON w.id = s.workout_id
            WHERE w.user_id = ? AND w.is_active = 0
            GROUP BY w.id
            ORDER BY w.start_time DESC, w.id DESC
            LIMIT ? OFFSET ?
        """, (user_id, limit, offset))
        return cursor.fetchall()


def get_workout_details(user_id: int, workout_id: int):
    with get_connection() as conn:
        cursor = conn.cursor()
        # elapsed: durata in secondi (fino a end_time, o fino ad ora se l'allenamento è in corso)
        cursor.execute(
            """SELECT split_name, start_time, end_time, notes,
                      CAST(strftime('%s', COALESCE(end_time, 'now')) AS INTEGER) - CAST(strftime('%s', start_time) AS INTEGER)
               FROM workouts WHERE id = ? AND user_id = ?""",
            (workout_id, user_id)
        )
        meta = cursor.fetchone()
        if not meta:
            return None, []

        # In ordine cronologico: gli esercizi compaiono nell'ordine in cui sono stati eseguiti
        cursor.execute("""
            SELECT exercise_name, set_order, weight, reps, duration_seconds, id, rir
            FROM sets
            WHERE workout_id = ?
            ORDER BY id ASC
        """, (workout_id,))
        return meta, cursor.fetchall()


def update_set(user_id: int, set_id: int, weight: float, reps: int, duration: int | None,
               rir: int | None = None) -> bool:
    """Corregge una serie (rir=None cancella il RIR). False se non esiste o non è dell'utente."""
    with get_connection() as conn:
        cursor = conn.execute(
            """UPDATE sets SET weight = ?, reps = ?, duration_seconds = ?, rir = ?
               WHERE id = ? AND workout_id IN (SELECT id FROM workouts WHERE user_id = ?)""",
            (weight, reps, duration, rir, set_id, user_id)
        )
        return cursor.rowcount > 0


def delete_set(user_id: int, set_id: int) -> bool:
    """Elimina una singola serie dell'utente."""
    with get_connection() as conn:
        cursor = conn.execute(
            "DELETE FROM sets WHERE id = ? AND workout_id IN (SELECT id FROM workouts WHERE user_id = ?)",
            (set_id, user_id)
        )
        return cursor.rowcount > 0


def set_workout_notes(user_id: int, workout_id: int, notes: str) -> bool:
    """Imposta le note di un allenamento dell'utente (in corso o concluso)."""
    with get_connection() as conn:
        cursor = conn.execute(
            "UPDATE workouts SET notes = ? WHERE id = ? AND user_id = ?",
            (notes, workout_id, user_id)
        )
        return cursor.rowcount > 0


def delete_last_exercise_sets(user_id: int, workout_id: int) -> tuple[str, int] | None:
    """Elimina in modo deterministico tutte le serie dell'ultimo esercizio inserito."""
    with get_connection() as conn:
        cursor = conn.cursor()
        if not _owns_workout(cursor, user_id, workout_id):
            return None
        # Seleziona l'ultimo esercizio in base all'ID autoincrementale (evita problemi di granularità timestamp)
        cursor.execute(
            "SELECT exercise_name FROM sets WHERE workout_id = ? ORDER BY id DESC LIMIT 1",
            (workout_id,)
        )
        row = cursor.fetchone()
        if not row:
            return None

        last_ex = row[0]
        cursor.execute(
            "DELETE FROM sets WHERE workout_id = ? AND LOWER(TRIM(exercise_name)) = LOWER(TRIM(?))",
            (workout_id, last_ex)
        )
        return last_ex, cursor.rowcount


def delete_workout(user_id: int, workout_id: int) -> bool:
    """Elimina una sessione dell'utente e tutte le relative serie."""
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "DELETE FROM sets WHERE workout_id IN (SELECT id FROM workouts WHERE id = ? AND user_id = ?)",
            (workout_id, user_id)
        )
        cursor.execute("DELETE FROM workouts WHERE id = ? AND user_id = ?", (workout_id, user_id))
        return cursor.rowcount > 0


def get_exercise_progression(user_id: int, exercise_name: str):
    """Restituisce data, 1RM stimato, volume totale e peso massimo sollevato."""
    with get_connection() as conn:
        cursor = conn.cursor()
        # Epley: a 1 ripetizione il massimale stimato coincide con il carico sollevato
        cursor.execute("""
            SELECT
                w.start_time,
                MAX(
                    CASE
                        WHEN s.duration_seconds IS NOT NULL THEN s.duration_seconds
                        WHEN s.weight > 0 AND s.reps <= 1 THEN s.weight
                        WHEN s.weight > 0 THEN ROUND(s.weight * (1.0 + s.reps / 30.0), 1)
                        ELSE s.reps
                    END
                ) as max_1rm,
                ROUND(SUM(s.weight * s.reps), 1) as total_volume,
                MAX(s.weight) as max_weight
            FROM sets s
            JOIN workouts w ON s.workout_id = w.id
            WHERE w.user_id = ? AND LOWER(TRIM(s.exercise_name)) = LOWER(TRIM(?))
            GROUP BY w.id
            ORDER BY w.start_time ASC
        """, (user_id, exercise_name.strip()))
        return cursor.fetchall()


def get_muscle_volume(user_id: int, days: int = 7, offset_days: int = 0) -> dict[str, int]:
    """
    Serie completate per gruppo muscolare nella finestra (adesso - offset - days, adesso - offset].
    Con offset_days = days si ottiene il periodo immediatamente precedente (per i confronti).
    Usa il gruppo scelto dall'utente nelle proprie schede; per gli esercizi liberi ricade sul nome.
    """
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT s.exercise_name, COUNT(s.id)
            FROM sets s
            JOIN workouts w ON s.workout_id = w.id
            WHERE w.user_id = ?
              AND w.start_time > datetime('now', ?)
              AND w.start_time <= datetime('now', ?)
              AND w.is_active = 0
            GROUP BY s.exercise_name
        """, (user_id, f"-{int(days) + int(offset_days)} days", f"-{int(offset_days)} days"))
        rows = cursor.fetchall()

        cursor.execute("""
            SELECT re.exercise_name, re.muscle_group
            FROM routine_exercises re
            JOIN routines r ON r.id = re.routine_id
            WHERE r.user_id = ?
        """, (user_id,))
        own_groups = {name.strip().casefold(): group for name, group in cursor.fetchall()}

    summary = {group: 0 for group in MUSCLE_GROUPS}
    for ex_name, count in rows:
        group = own_groups.get(ex_name.strip().casefold()) or guess_muscle_group(ex_name)
        if group not in summary:
            group = "Altro"
        summary[group] += count
    return summary


def get_weekly_muscle_volume(user_id: int) -> dict[str, int]:
    """Serie degli ultimi 7 giorni per gruppo muscolare."""
    return get_muscle_volume(user_id, 7)


# Una durata oltre questa soglia indica un allenamento dimenticato aperto: non va sommata
MAX_PLAUSIBLE_WORKOUT_SECONDS = 12 * 3600


def days_since_first_workout(user_id: int) -> int:
    with get_connection() as conn:
        row = conn.execute("SELECT julianday('now') - julianday(MIN(start_time)) FROM workouts WHERE user_id = ? AND is_active = 0",
                           (user_id,)).fetchone()
    return int(row[0] or 0) + 1


def get_period_summary(user_id: int, days: int, offset_days: int = 0) -> dict:
    """Totali degli allenamenti conclusi nella finestra (adesso - offset - days, adesso - offset]."""
    with get_connection() as conn:
        row = conn.execute("""
            SELECT COUNT(*), COUNT(DISTINCT date(w.start_time)),
                   COALESCE(SUM(CASE WHEN dur BETWEEN 0 AND ? THEN dur END), 0)
            FROM (
                SELECT w.id, w.start_time,
                       CAST(strftime('%s', w.end_time) AS INTEGER) - CAST(strftime('%s', w.start_time) AS INTEGER) AS dur
                FROM workouts w
                WHERE w.user_id = ? AND w.is_active = 0
                  AND w.start_time > datetime('now', ?) AND w.start_time <= datetime('now', ?)
            ) w
        """, (MAX_PLAUSIBLE_WORKOUT_SECONDS, user_id,
              f"-{int(days) + int(offset_days)} days", f"-{int(offset_days)} days")).fetchone()
        sets_row = conn.execute("""
            SELECT COUNT(s.id), COALESCE(SUM(s.weight * s.reps), 0)
            FROM sets s JOIN workouts w ON s.workout_id = w.id
            WHERE w.user_id = ? AND w.is_active = 0
              AND w.start_time > datetime('now', ?) AND w.start_time <= datetime('now', ?)
        """, (user_id, f"-{int(days) + int(offset_days)} days", f"-{int(offset_days)} days")).fetchone()
    return {
        "workouts": row[0],
        "training_days": row[1],
        "duration_seconds": row[2],
        "sets": sets_row[0],
        "volume": round(sets_row[1], 1),
    }


def get_distinct_logged_exercises(user_id: int) -> list[str]:
    """Esercizi delle schede dell'utente + quelli registrati, senza doppioni per maiuscole."""
    exercises: dict[str, str] = {}

    with get_connection() as conn:
        cursor = conn.cursor()
        # 1. Esercizi delle schede (hanno la precedenza come ortografia)
        for name in _user_exercise_names(cursor, user_id):
            exercises.setdefault(name.strip().casefold(), name.strip())

        # 2. Esercizi registrati
        cursor.execute("""
            SELECT DISTINCT s.exercise_name
            FROM sets s
            JOIN workouts w ON w.id = s.workout_id
            WHERE w.user_id = ? AND s.exercise_name IS NOT NULL AND TRIM(s.exercise_name) != ''
        """, (user_id,))
        for (name,) in cursor.fetchall():
            exercises.setdefault(name.strip().casefold(), name.strip())

    return sorted(exercises.values(), key=str.casefold)


def get_last_exercise_performance(user_id: int, exercise_name: str) -> dict | None:
    """Serie dell'ultimo workout completato dell'utente in cui è presente questo esercizio."""
    with get_connection() as conn:
        cursor = conn.cursor()
        # Trova l'ultimo workout terminato (is_active = 0) contenente l'esercizio
        cursor.execute("""
            SELECT s.workout_id, w.start_time
            FROM sets s
            JOIN workouts w ON s.workout_id = w.id
            WHERE w.user_id = ?
              AND LOWER(TRIM(s.exercise_name)) = LOWER(TRIM(?))
              AND w.is_active = 0
            ORDER BY w.start_time DESC, s.id DESC
            LIMIT 1
        """, (user_id, exercise_name.strip()))
        row = cursor.fetchone()
        if not row:
            return None

        last_w_id, start_time = row
        cursor.execute("""
            SELECT weight, reps, duration_seconds, rir
            FROM sets
            WHERE workout_id = ? AND LOWER(TRIM(exercise_name)) = LOWER(TRIM(?))
            ORDER BY id ASC
        """, (last_w_id, exercise_name.strip()))
        sets_data = cursor.fetchall()

        return {
            "date": start_time[:10],
            "sets": [{"weight": s[0], "reps": s[1], "duration": s[2], "rir": s[3]} for s in sets_data]
        }
