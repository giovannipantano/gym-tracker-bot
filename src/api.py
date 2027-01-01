# src/api.py
import hmac
import html
import json
import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from src import admin as admin_stats
from src import body as body_store
from src import config, emailer
from src import food_search
from src import goals as goal_store
from src import checkup
from src import nutrition as food_store
from src import routines as routine_store
from src import users as user_store
from src.auth import (
    DUMMY_PASSWORD_HASH,
    RateLimiter,
    hash_password,
    normalize_email,
    validate_password,
    verify_password,
    verify_unsubscribe_signature,
)
from src.catalog import MUSCLE_GROUPS
from src.coach import MAX_REPS, Coach, CoachError, exercise_goal, reset_goal, save_goal
from src.exercises import ExerciseError, rename_exercise, rename_preview
from src.history import history_list, month_recap, workout_detail
from src.pages import render_index
from src.progress import (
    RELATIVE_COUNT,
    exercise_progress,
    home_data,
    personal_stats,
    routine_progress,
    routines_overview,
    set_strength_exercises,
)
from src.database import (
    delete_last_exercise_sets,
    delete_set,
    delete_workout,
    days_since_first_workout,
    end_active_workout,
    get_active_workout,
    MAX_PLAUSIBLE_WORKOUT_SECONDS,
    get_distinct_logged_exercises,
    get_exercise_progression,
    get_last_exercise_performance,
    get_recent_workouts,
    get_muscle_volume,
    get_period_summary,
    get_weekly_muscle_volume,
    get_workout_details,
    get_workout_summary,
    init_db,
    log_sets_batch,
    set_workout_notes,
    start_new_workout,
    update_set,
)

FREE_WORKOUT_NAME = "Allenamento libero"
VERIFY_TOKEN_HOURS = 48
RESET_TOKEN_HOURS = 1


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    user_store.purge_expired()
    yield


app = FastAPI(title="Gym Tracker API", lifespan=lifespan)

# Percorso assoluto: non dipende dalla directory da cui viene avviato il processo
WEB_DIR = Path(__file__).resolve().parent / "web"


access_log = logging.getLogger("gymbot.access")
_LOGGED_PREFIXES = ("/api/", "/unsubscribe", "/admin")


@app.middleware("http")
async def no_store_and_access_log(request: Request, call_next):
    """Cache-Control: no-store sulle API (dati personali) + una riga di log per richiesta.

    Il log dice chi fa cosa (id utente, mai email, password, token o query string) ed è la base per
    capire come viene usata l'app:  journalctl -u gymbot | grep gymbot.access
    """
    started = time.monotonic()
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    elif path.startswith("/static/vendor/") and "v" in request.query_params and response.status_code == 200:
        # L'indirizzo contiene la versione del file (?v=...): il telefono può tenerlo per sempre
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    if path.startswith(_LOGGED_PREFIXES):
        uid = getattr(request.state, "user_id", None)
        access_log.info(
            "%s %s -> %s %dms uid=%s ip=%s",
            request.method, path, response.status_code, (time.monotonic() - started) * 1000,
            uid if uid is not None else "-", _client_ip(request),
        )
    return response


# Pagina, script e risposte viaggiano compressi: circa un terzo dei dati
app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=6)


# --- Limiti anti abuso -------------------------------------------------------------
login_ip_limiter = RateLimiter(max_attempts=20, window_seconds=900)
login_email_limiter = RateLimiter(max_attempts=5, window_seconds=900)
register_limiter = RateLimiter(max_attempts=10, window_seconds=3600)
forgot_ip_limiter = RateLimiter(max_attempts=5, window_seconds=3600)
forgot_email_limiter = RateLimiter(max_attempts=3, window_seconds=3600)
resend_limiter = RateLimiter(max_attempts=3, window_seconds=3600)
password_check_limiter = RateLimiter(max_attempts=5, window_seconds=900)
ALL_LIMITERS = [
    login_ip_limiter, login_email_limiter, register_limiter, forgot_ip_limiter,
    forgot_email_limiter, resend_limiter, password_check_limiter,
]


def _too_many(wait_seconds: int) -> HTTPException:
    return HTTPException(
        status_code=429,
        detail=f"Troppi tentativi. Riprova tra {wait_seconds} secondi.",
        headers={"Retry-After": str(wait_seconds)},
    )


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


# --- Autenticazione ----------------------------------------------------------------
def _bearer_token(authorization: str) -> str:
    scheme, _, token = (authorization or "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


def get_current_user(request: Request, authorization: str = Header(default="")) -> dict:
    token = _bearer_token(authorization)
    user = user_store.get_user_by_session(token) if token else None
    if user is None:
        raise HTTPException(status_code=401, detail="Accesso richiesto")
    request.state.user_id = user["id"]   # lo legge il log degli accessi
    if config.REQUIRE_EMAIL_VERIFICATION and not user["email_verified"]:
        raise HTTPException(status_code=403, detail="Verifica prima il tuo indirizzo email")
    return user


# --- Modelli per i payload delle API -----------------------------------------------
class RegisterReq(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=256)
    marketing_opt_in: bool = False
    invite_code: str = Field(default="", max_length=100)


class LoginReq(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=256)


class EmailReq(BaseModel):
    email: str = Field(max_length=254)


class TokenReq(BaseModel):
    token: str = Field(max_length=200)


class ResetPasswordReq(BaseModel):
    token: str = Field(max_length=200)
    password: str = Field(max_length=256)


class ChangePasswordReq(BaseModel):
    current_password: str = Field(max_length=256)
    new_password: str = Field(max_length=256)


class PasswordReq(BaseModel):
    password: str = Field(max_length=256)


class ProfileUpdateReq(BaseModel):
    marketing_opt_in: bool | None = None
    display_name: str | None = Field(default=None, max_length=40)     # "" = togli il nome


class ExerciseIn(BaseModel):
    name: str = Field(max_length=60)
    muscle_group: str | None = Field(default=None, max_length=30)
    note: str = Field(default="", max_length=120)


class RoutineIn(BaseModel):
    name: str = Field(max_length=50)
    notes: str = Field(default="", max_length=300)
    exercises: list[ExerciseIn] = Field(max_length=routine_store.MAX_EXERCISES)


class RoutineOrderReq(BaseModel):
    ids: list[int] = Field(max_length=routine_store.MAX_ROUTINES)


class RoutineActiveReq(BaseModel):
    active: bool


class RenameExerciseReq(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    new_name: str = Field(min_length=1, max_length=60)


class ExerciseGoalReq(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    rep_min: int = Field(ge=1, le=MAX_REPS)
    rep_max: int = Field(ge=1, le=MAX_REPS)
    back_min: int = Field(ge=1, le=MAX_REPS)
    back_max: int = Field(ge=1, le=MAX_REPS)
    rir: int = Field(ge=0, le=2)       # il più basso del RIR a cui puntare: 1 vuol dire «1-2»
    step: float = Field(gt=0, le=5)
    back_off: bool | None = None       # serie di back off: None = decide l'app


class ImportCsvReq(BaseModel):
    csv: str = Field(max_length=routine_store.MAX_CSV_CHARS)


class StartWorkoutReq(BaseModel):
    routine_id: int | None = None


class SetItem(BaseModel):
    weight: float = Field(default=0.0, ge=0, le=1000)
    reps: int = Field(default=0, ge=0, le=1000)
    duration: int | None = Field(default=None, ge=1, le=86400)
    rir: int | None = Field(default=None, ge=0, le=10)   # facoltativo: reps in riserva prima del cedimento


class SetEditReq(BaseModel):
    weight: float = Field(default=0.0, ge=0, le=1000)
    reps: int = Field(default=0, ge=0, le=1000)
    duration: int | None = Field(default=None, ge=1, le=86400)
    rir: int | None = Field(default=None, ge=0, le=10)   # facoltativo: reps in riserva prima del cedimento


class StrengthExercisesReq(BaseModel):
    exercises: list[str] = Field(max_length=RELATIVE_COUNT)     # vuoto = scelta automatica


class BodyWeightReq(BaseModel):
    weight_kg: float = Field(ge=20, le=400)
    date: str | None = Field(default=None, max_length=10)   # AAAA-MM-GG; vuoto = oggi


class PortionReq(BaseModel):
    name: str = Field(max_length=100)
    grams: float = Field(allow_inf_nan=False)


class FoodReq(BaseModel):
    """Valori per 100 g. I controlli di senso, con i messaggi, sono in src/nutrition.py."""
    name: str = Field(max_length=200)
    values: dict[str, float | None] = Field(max_length=40)
    source: str | None = Field(default=None, max_length=20)
    barcode: str | None = Field(default=None, max_length=14)
    portions: list[PortionReq] | None = Field(default=None, max_length=50)

    def portion_dicts(self) -> list[dict] | None:
        return None if self.portions is None else [p.model_dump() for p in self.portions]


class MealItemReq(BaseModel):
    food_id: int
    grams: float = Field(allow_inf_nan=False)


class MealReq(BaseModel):
    name: str = Field(max_length=200)
    items: list[MealItemReq] = Field(max_length=200)


class FoodEntryReq(BaseModel):
    day: str = Field(max_length=10)      # AAAA-MM-GG, il giorno di chi scrive
    slot: str = Field(max_length=20)
    meal_id: int | None = None
    food_id: int | None = None
    grams: float | None = Field(default=None, allow_inf_nan=False)


class FoodEntryEditReq(BaseModel):
    grams: list[float] = Field(max_length=200)


class FoodDayReq(BaseModel):
    """Si cambia solo quello che c'è; steps = null toglie i passi."""
    complete: bool | None = None
    steps: int | None = None


class ProfileReq(BaseModel):
    sex: str = Field(max_length=1)
    birth_date: str = Field(max_length=10)
    height_cm: float = Field(allow_inf_nan=False)
    steps: int
    consent: bool = False
    weight_kg: float | None = Field(default=None, allow_inf_nan=False)     # solo se non c'è ancora una pesata
    day: str | None = Field(default=None, max_length=10)


class StartGoalReq(BaseModel):
    kind: str = Field(max_length=20)
    day: str = Field(max_length=10)
    target_weight: float | None = Field(default=None, allow_inf_nan=False)


class GoalEditReq(BaseModel):
    delta: int | None = Field(default=None, ge=-1000, le=1000)
    protein: int | None = Field(default=None, ge=0, le=1000)
    fat: int | None = Field(default=None, ge=0, le=1000)
    recommended: bool = False
    refresh: bool = False
    target_weight: float | None = Field(default=None, allow_inf_nan=False)


class NotesReq(BaseModel):
    notes: str = Field(default="", max_length=1000)


class LogSetsReq(BaseModel):
    exercise: str = Field(min_length=1, max_length=100)
    sets: list[SetItem] = Field(min_length=1, max_length=50)


# --- Configurazione pubblica -------------------------------------------------------
@app.get("/api/public-config")
def api_public_config():
    """Cosa mostrare nella schermata di accesso (campo codice invito, ecc.)."""
    return {
        "invite_required": bool(config.REGISTRATION_INVITE_CODE),
        "verification_required": config.REQUIRE_EMAIL_VERIFICATION,
        "muscle_groups": MUSCLE_GROUPS,
    }


# --- Account -----------------------------------------------------------------------
@app.post("/api/auth/register")
def api_register(req: RegisterReq, request: Request, background: BackgroundTasks):
    ip = _client_ip(request)
    wait = register_limiter.blocked(ip)
    if wait:
        raise _too_many(wait)
    register_limiter.add(ip)  # conta ogni tentativo, anche quelli con codice invito errato

    if config.REGISTRATION_INVITE_CODE and not hmac.compare_digest(
        req.invite_code.strip().encode("utf-8"), config.REGISTRATION_INVITE_CODE.encode("utf-8")
    ):
        raise HTTPException(status_code=403, detail="Codice di invito non valido")

    email = normalize_email(req.email)
    if not email:
        raise HTTPException(status_code=422, detail="Indirizzo email non valido")
    error = validate_password(req.password, email)
    if error:
        raise HTTPException(status_code=422, detail=error)

    try:
        user_id = user_store.create_user(email, hash_password(req.password), req.marketing_opt_in)
    except user_store.EmailTaken:
        raise HTTPException(status_code=409, detail="Questa email è già registrata")

    token = user_store.create_email_token(user_id, "verify", VERIFY_TOKEN_HOURS)
    background.add_task(emailer.send_verification_email, email, token)

    if config.REQUIRE_EMAIL_VERIFICATION:
        return {"verification_required": True}
    return {
        "token": user_store.create_session(user_id),
        "user": user_store.public_user(user_store.get_user(user_id)),
    }


@app.post("/api/auth/login")
def api_login(req: LoginReq, request: Request):
    ip = _client_ip(request)
    email = normalize_email(req.email) or ""
    for limiter, key in ((login_ip_limiter, ip), (login_email_limiter, email)):
        wait = limiter.blocked(key)
        if wait:
            raise _too_many(wait)

    user = user_store.get_user_by_email(email) if email else None
    # Si verifica sempre un hash (anche per email sconosciute): il tempo di risposta non rivela chi è registrato
    valid = verify_password(req.password, user["password_hash"] if user else DUMMY_PASSWORD_HASH)
    if not user or not valid:
        login_ip_limiter.add(ip)
        if email:
            login_email_limiter.add(email)
        raise HTTPException(status_code=401, detail="Email o password non corretti")

    login_email_limiter.clear(email)
    if config.REQUIRE_EMAIL_VERIFICATION and not user["email_verified"]:
        raise HTTPException(status_code=403, detail="Verifica prima il tuo indirizzo email: controlla la posta")
    return {"token": user_store.create_session(user["id"]), "user": user_store.public_user(user)}


@app.post("/api/auth/logout")
def api_logout(authorization: str = Header(default=""), user: dict = Depends(get_current_user)):
    user_store.delete_session(_bearer_token(authorization))
    return {"status": "ok"}


def is_admin(user: dict) -> bool:
    """Admin = email elencata in ADMIN_EMAILS. Con SMTP attivo serve anche l'email verificata,
    così nessuno può diventare admin registrandosi con un indirizzo che non possiede."""
    if (user["email"] or "").lower() not in config.ADMIN_EMAILS:
        return False
    return bool(user["email_verified"]) or not config.SMTP_ENABLED


def get_admin_user(user: dict = Depends(get_current_user)) -> dict:
    if not is_admin(user):
        raise HTTPException(status_code=403, detail="Area riservata")
    return user


def _me_payload(user: dict) -> dict:
    return {**user_store.public_user(user), "is_admin": is_admin(user)}


@app.get("/api/auth/me")
def api_me(user: dict = Depends(get_current_user)):
    return _me_payload(user)


@app.patch("/api/auth/me")
def api_update_me(req: ProfileUpdateReq, user: dict = Depends(get_current_user)):
    if req.marketing_opt_in is not None:
        user_store.set_marketing_opt_in(user["id"], req.marketing_opt_in)
    if req.display_name is not None:
        user_store.set_display_name(user["id"], req.display_name)
    return _me_payload(user_store.get_user(user["id"]))


@app.post("/api/auth/verify-email")
def api_verify_email(req: TokenReq):
    user_id = user_store.consume_email_token(req.token, "verify")
    if user_id is None:
        raise HTTPException(status_code=400, detail="Link non valido o scaduto")
    user_store.mark_email_verified(user_id)
    return {"status": "verified"}


@app.post("/api/auth/resend-verification")
def api_resend_verification(background: BackgroundTasks, user: dict = Depends(get_current_user)):
    if user["email_verified"]:
        return {"status": "already_verified"}
    key = f"user:{user['id']}"
    wait = resend_limiter.blocked(key)
    if wait:
        raise _too_many(wait)
    resend_limiter.add(key)
    token = user_store.create_email_token(user["id"], "verify", VERIFY_TOKEN_HOURS)
    background.add_task(emailer.send_verification_email, user["email"], token)
    return {"status": "sent"}


@app.post("/api/auth/forgot-password")
def api_forgot_password(req: EmailReq, request: Request, background: BackgroundTasks):
    """Risponde sempre allo stesso modo: non rivela se l'email è registrata."""
    ip = _client_ip(request)
    email = normalize_email(req.email)
    wait = max(forgot_ip_limiter.blocked(ip), forgot_email_limiter.blocked(email) if email else 0)
    if wait:
        raise _too_many(wait)
    forgot_ip_limiter.add(ip)
    if email:
        forgot_email_limiter.add(email)
        user = user_store.get_user_by_email(email)
        if user:
            token = user_store.create_email_token(user["id"], "reset", RESET_TOKEN_HOURS)
            background.add_task(emailer.send_password_reset_email, email, token)
    return {"status": "ok"}


@app.post("/api/auth/reset-password")
def api_reset_password(req: ResetPasswordReq):
    # Si controlla la password PRIMA di consumare il token, che altrimenti andrebbe sprecato
    error = validate_password(req.password)
    if error:
        raise HTTPException(status_code=422, detail=error)
    user_id = user_store.consume_email_token(req.token, "reset")
    if user_id is None:
        raise HTTPException(status_code=400, detail="Link non valido o scaduto")
    user_store.set_password_hash(user_id, hash_password(req.password))
    user_store.mark_email_verified(user_id)  # ha dimostrato di controllare l'indirizzo
    user_store.delete_user_sessions(user_id)  # chiude tutte le sessioni aperte altrove
    return {"status": "ok"}


@app.post("/api/auth/change-password")
def api_change_password(
    req: ChangePasswordReq,
    authorization: str = Header(default=""),
    user: dict = Depends(get_current_user),
):
    key = f"user:{user['id']}"
    wait = password_check_limiter.blocked(key)
    if wait:
        raise _too_many(wait)
    if not verify_password(req.current_password, user["password_hash"]):
        password_check_limiter.add(key)
        raise HTTPException(status_code=403, detail="La password attuale non è corretta")
    error = validate_password(req.new_password, user["email"])
    if error:
        raise HTTPException(status_code=422, detail=error)
    user_store.set_password_hash(user["id"], hash_password(req.new_password))
    user_store.delete_user_sessions(user["id"], keep_raw_token=_bearer_token(authorization))
    return {"status": "ok"}


@app.post("/api/auth/delete-account")
def api_delete_account(req: PasswordReq, user: dict = Depends(get_current_user)):
    """Elimina definitivamente l'account e tutti i dati collegati."""
    key = f"user:{user['id']}"
    wait = password_check_limiter.blocked(key)
    if wait:
        raise _too_many(wait)
    if not verify_password(req.password, user["password_hash"]):
        password_check_limiter.add(key)
        raise HTTPException(status_code=403, detail="Password non corretta")
    user_store.delete_user(user["id"])
    return {"status": "deleted"}


@app.get("/api/auth/export")
def api_export(user: dict = Depends(get_current_user)):
    return user_store.export_user_data(user["id"])


# --- Disiscrizione dalle email di novità (pubblica, senza login) -------------------
_UNSUBSCRIBE_PAGE = """<!DOCTYPE html>
<html lang="it"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Gym Tracker - Novità via email</title>
<style>
  body{{font-family:-apple-system,BlinkMacSystemFont,sans-serif;background:#000;color:#fff;margin:0;
       min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px;box-sizing:border-box}}
  main{{max-width:380px;text-align:center}}
  button{{background:#0A84FF;color:#fff;border:0;border-radius:14px;padding:14px 22px;font-size:16px;font-weight:700}}
  p{{color:#a1a1aa;line-height:1.5}}
</style></head><body><main>
<h1>{title}</h1><p id="msg">{text}</p>{button}
</main>{script}</body></html>"""


def _unsubscribe_page(title: str, text: str, user_id: int | None = None, signature: str = "") -> str:
    button, script = "", ""
    if user_id is not None:
        button = '<button id="go">Annulla l\'iscrizione</button>'
        url = json.dumps(f"/unsubscribe?u={int(user_id)}&t={signature}")
        script = (
            "<script>document.getElementById('go').onclick=function(){"
            f"fetch({url},{{method:'POST'}}).then(function(r){{"
            "document.getElementById('msg').textContent=r.ok?"
            "'Fatto: non riceverai più email di novità.':'Qualcosa è andato storto, riprova più tardi.';"
            "document.getElementById('go').style.display='none';});};</script>"
        )
    return _UNSUBSCRIBE_PAGE.format(title=html.escape(title), text=html.escape(text), button=button, script=script)


@app.get("/unsubscribe", response_class=HTMLResponse)
def unsubscribe_page(u: int = Query(default=0), t: str = Query(default="")):
    # La GET non modifica nulla: gli antivirus e i client di posta aprono i link in anteprima.
    if not verify_unsubscribe_signature(u, t):
        return HTMLResponse(_unsubscribe_page("Link non valido", "Questo link di disiscrizione non è valido."), 400)
    return HTMLResponse(_unsubscribe_page(
        "Email di novità",
        "Vuoi smettere di ricevere le email di novità su Gym Tracker? Le email di servizio "
        "(verifica account, reimpostazione password) continueranno ad arrivare solo quando le richiedi.",
        user_id=u, signature=t,
    ))


@app.post("/unsubscribe")
def unsubscribe(u: int = Query(default=0), t: str = Query(default="")):
    """Usata dal pulsante della pagina e dal "one-click unsubscribe" dei client di posta (RFC 8058)."""
    if not verify_unsubscribe_signature(u, t):
        raise HTTPException(status_code=400, detail="Link non valido")
    user_store.set_marketing_opt_in(u, False)
    return {"status": "unsubscribed"}


# --- Schede di allenamento ---------------------------------------------------------
def _routine_error(e: routine_store.RoutineError) -> HTTPException:
    status = 409 if isinstance(e, routine_store.DuplicateRoutine) else 422
    return HTTPException(status_code=status, detail=str(e))


@app.get("/api/routines")
def api_list_routines(user: dict = Depends(get_current_user)):
    return routine_store.list_routines(user["id"])


@app.post("/api/routines")
def api_create_routine(req: RoutineIn, user: dict = Depends(get_current_user)):
    try:
        return routine_store.create_routine(user["id"], req.name, req.notes, [e.model_dump() for e in req.exercises])
    except routine_store.RoutineError as e:
        raise _routine_error(e)


@app.post("/api/routines/import")
def api_import_routines(req: ImportCsvReq, user: dict = Depends(get_current_user)):
    try:
        return routine_store.import_routines_csv(user["id"], req.csv)
    except routine_store.RoutineError as e:
        raise _routine_error(e)


@app.post("/api/routines/template")
def api_add_template_routines(user: dict = Depends(get_current_user)):
    try:
        return {"created": routine_store.seed_template(user["id"])}
    except routine_store.RoutineError as e:
        raise _routine_error(e)


# Deve precedere la rotta con {routine_id}
@app.put("/api/routines/order")
def api_reorder_routines(req: RoutineOrderReq, user: dict = Depends(get_current_user)):
    if not routine_store.reorder_routines(user["id"], req.ids):
        raise HTTPException(status_code=409, detail="Le schede sono cambiate nel frattempo: riapri la pagina e riprova")
    return routine_store.list_routines(user["id"])


@app.put("/api/routines/{routine_id}")
def api_update_routine(routine_id: int, req: RoutineIn, user: dict = Depends(get_current_user)):
    try:
        routine = routine_store.update_routine(
            user["id"], routine_id, req.name, req.notes, [e.model_dump() for e in req.exercises]
        )
    except routine_store.RoutineError as e:
        raise _routine_error(e)
    if routine is None:
        raise HTTPException(status_code=404, detail="Scheda non trovata")
    return routine


@app.put("/api/routines/{routine_id}/active")
def api_set_routine_active(routine_id: int, req: RoutineActiveReq, user: dict = Depends(get_current_user)):
    if not routine_store.set_active(user["id"], routine_id, req.active):
        raise HTTPException(status_code=404, detail="Scheda non trovata")
    return routine_store.list_routines(user["id"])


@app.delete("/api/routines/{routine_id}")
def api_delete_routine(routine_id: int, user: dict = Depends(get_current_user)):
    if not routine_store.delete_routine(user["id"], routine_id):
        raise HTTPException(status_code=404, detail="Scheda non trovata")
    return {"status": "deleted"}


# --- Schermata iniziale --------------------------------------------------------------
@app.get("/api/home")
def api_home(user: dict = Depends(get_current_user)):
    return {**home_data(user["id"]), "check": checkup.home_check(user["id"])}


# --- Allenamenti -------------------------------------------------------------------
# Un allenamento "dimenticato aperto" viene chiuso quando se ne avvia un altro: la sua durata
# sarebbe di ore o giorni senza significato. Oltre la soglia (MAX_PLAUSIBLE_WORKOUT_SECONDS) non viene mostrata.
def _plausible_duration(seconds):
    if seconds is None or seconds < 0 or seconds > MAX_PLAUSIBLE_WORKOUT_SECONDS:
        return None
    return int(seconds)


def _active_workout(user_id: int) -> dict:
    """Allenamento in corso con scheda e serie. Lo restituiscono anche avvio e serie salvate: basta una richiesta."""
    active = get_active_workout(user_id)
    if not active:
        return {"active": False}
    w_id, split_name, start_time, routine_id = active
    meta, sets = get_workout_details(user_id, w_id)
    return {
        "active": True,
        "id": w_id,
        "split": split_name,
        "start_time": start_time,
        "notes": meta[3],
        "elapsed_seconds": max(0, meta[4] or 0),   # il timer dell'app riparte da qui
        "routine": routine_store.get_routine(user_id, routine_id) if routine_id else None,
        "color_index": routine_store.color_index(user_id, routine_id) if routine_id else None,
        "sets": [
            {"id": s[5], "exercise": s[0], "order": s[1], "weight": s[2], "reps": s[3], "duration": s[4],
             "rir": s[6]}
            for s in sets
        ]
    }


@app.get("/api/workout/active")
def api_get_active(user: dict = Depends(get_current_user)):
    return _active_workout(user["id"])


@app.post("/api/workout/start")
def api_start_workout(req: StartWorkoutReq, user: dict = Depends(get_current_user)):
    if get_active_workout(user["id"]):
        raise HTTPException(status_code=400, detail="Sessione già attiva")
    name = FREE_WORKOUT_NAME
    if req.routine_id is not None:
        routine = routine_store.get_routine(user["id"], req.routine_id)
        if routine is None:
            raise HTTPException(status_code=404, detail="Scheda non trovata")
        name = routine["name"]
    w_id = start_new_workout(user["id"], name, req.routine_id)
    return {"id": w_id, "split": name, "workout": _active_workout(user["id"])}


@app.post("/api/workout/sets")
def api_log_sets(req: LogSetsReq, user: dict = Depends(get_current_user)):
    active = get_active_workout(user["id"])
    if not active:
        raise HTTPException(status_code=400, detail="Nessuna sessione attiva")
    entries = [s.model_dump() for s in req.sets]
    log_sets_batch(user["id"], active[0], req.exercise, entries)
    return {"status": "ok", "workout": _active_workout(user["id"])}


@app.delete("/api/workout/sets/last")
def api_undo_last(user: dict = Depends(get_current_user)):
    active = get_active_workout(user["id"])
    if not active:
        raise HTTPException(status_code=400, detail="Nessuna sessione attiva")
    res = delete_last_exercise_sets(user["id"], active[0])
    if not res:
        raise HTTPException(status_code=404, detail="Nessuna serie da annullare")
    return {"deleted_exercise": res[0], "count": res[1]}


@app.post("/api/workout/end")
def api_end_workout(user: dict = Depends(get_current_user)):
    active = get_active_workout(user["id"])
    if not active:
        raise HTTPException(status_code=400, detail="Nessuna sessione attiva")
    summary = get_workout_summary(user["id"], active[0])
    end_active_workout(user["id"], active[0])
    return {
        "split": active[1],
        "summary": [{"exercise": r[0], "sets": r[1], "volume": r[2], "max_weight": r[3]} for r in summary]
    }


@app.get("/api/workouts/history")
def api_history(
    limit: int = Query(default=10, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=100000),
    user: dict = Depends(get_current_user),
):
    # Si legge un elemento in più solo per sapere se esiste un'altra pagina
    rows = get_recent_workouts(user["id"], limit=limit + 1, offset=offset)
    has_more = len(rows) > limit
    items = []
    for r in rows[:limit]:
        _, sets = get_workout_details(user["id"], r[0])
        items.append({
            "id": r[0],
            "date": r[1][:10],
            "split": r[2],
            "exercises_count": r[3],
            "sets_count": r[4],
            "volume": r[5],
            "notes": r[6],
            "duration_seconds": _plausible_duration(r[7]),
            "sets": [
                {"id": s[5], "exercise": s[0], "weight": s[2], "reps": s[3], "duration": s[4], "rir": s[6]}
                for s in sets
            ]
        })
    return {"items": items, "has_more": has_more}


# --- Storico: diario, dettaglio e riepilogo del mese --------------------------------
@app.get("/api/history")
def api_history_list(user: dict = Depends(get_current_user)):
    return history_list(user["id"])


def _utc_text(value: datetime) -> str:
    """Data ISO del browser -> formato del database (UTC). Senza fuso si intende già UTC."""
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc)
    return value.strftime("%Y-%m-%d %H:%M:%S")


@app.get("/api/history/recap")
def api_history_recap(
    start: datetime, end: datetime, previous_start: datetime, previous_end: datetime,
    user: dict = Depends(get_current_user),
):
    return month_recap(user["id"], *map(_utc_text, (start, end, previous_start, previous_end)))


@app.get("/api/history/{workout_id}")
def api_history_detail(workout_id: int, user: dict = Depends(get_current_user)):
    data = workout_detail(user["id"], workout_id)
    if data is None:
        raise HTTPException(status_code=404, detail="Allenamento non trovato")
    return data


@app.delete("/api/workouts/{workout_id}")
def api_delete_workout(workout_id: int, user: dict = Depends(get_current_user)):
    if not delete_workout(user["id"], workout_id):
        raise HTTPException(status_code=404, detail="Workout non trovato")
    return {"status": "deleted"}


@app.put("/api/workouts/{workout_id}/notes")
def api_set_workout_notes(workout_id: int, req: NotesReq, user: dict = Depends(get_current_user)):
    if not set_workout_notes(user["id"], workout_id, req.notes.strip()):
        raise HTTPException(status_code=404, detail="Workout non trovato")
    return {"status": "ok"}


@app.patch("/api/sets/{set_id}")
def api_update_set(set_id: int, req: SetEditReq, user: dict = Depends(get_current_user)):
    if req.reps == 0 and req.duration is None:
        raise HTTPException(status_code=422, detail="Inserisci le ripetizioni o la durata della serie")
    if req.duration is not None:
        reps = 0   # una serie a tempo non ha ripetizioni
    else:
        reps = req.reps
    if not update_set(user["id"], set_id, req.weight, reps, req.duration, req.rir):
        raise HTTPException(status_code=404, detail="Serie non trovata")
    return {"status": "ok"}


@app.delete("/api/sets/{set_id}")
def api_delete_set(set_id: int, user: dict = Depends(get_current_user)):
    if not delete_set(user["id"], set_id):
        raise HTTPException(status_code=404, detail="Serie non trovata")
    return {"status": "deleted"}


# --- Peso corporeo -----------------------------------------------------------------
@app.get("/api/body-weight")
def api_list_body_weight(user: dict = Depends(get_current_user)):
    return body_store.list_weights(user["id"])


@app.post("/api/body-weight")
def api_save_body_weight(req: BodyWeightReq, user: dict = Depends(get_current_user)):
    try:
        return body_store.save_weight(user["id"], req.weight_kg, req.date)
    except body_store.BodyWeightError as e:
        raise HTTPException(status_code=422, detail=str(e))


@app.delete("/api/body-weight/{measured_on}")
def api_delete_body_weight(measured_on: str, user: dict = Depends(get_current_user)):
    if not body_store.delete_weight(user["id"], measured_on):
        raise HTTPException(status_code=404, detail="Misurazione non trovata")
    return {"status": "deleted"}


# --- Alimentazione -----------------------------------------------------------------
def _nutrition(call, *args):
    try:
        return call(*args)
    except food_store.NotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except food_search.Unavailable as e:
        raise HTTPException(status_code=503, detail=str(e))
    except food_store.NutritionError as e:
        raise HTTPException(status_code=422, detail=str(e))


def _food_day(user_id: int, day: str) -> dict:
    data = _nutrition(food_store.day_data, user_id, day)
    return {**data, "goal": goal_store.goal_for_day(user_id, data["day"])}


@app.get("/api/nutrition/day")
def api_nutrition_day(day: str = Query(max_length=10), user: dict = Depends(get_current_user)):
    return _food_day(user["id"], day)


@app.put("/api/nutrition/day/{day}")
def api_nutrition_update_day(day: str, req: FoodDayReq, user: dict = Depends(get_current_user)):
    if req.complete is not None:
        _nutrition(food_store.set_day_complete, user["id"], day, req.complete)
    if "steps" in req.model_fields_set:
        _nutrition(food_store.set_day_steps, user["id"], day, req.steps)
    return _food_day(user["id"], day)


# --- Dati personali e obiettivo: ogni modifica risponde con la situazione aggiornata ---
@app.get("/api/nutrition/goal")
def api_nutrition_goal(user: dict = Depends(get_current_user)):
    return goal_store.goal_data(user["id"])


@app.put("/api/nutrition/profile")
def api_save_profile(req: ProfileReq, user: dict = Depends(get_current_user)):
    _nutrition(goal_store.save_profile, user["id"], req.sex, req.birth_date, req.height_cm, req.steps, req.consent, req.weight_kg, req.day)
    return goal_store.goal_data(user["id"])


@app.delete("/api/nutrition/profile")
def api_delete_profile(user: dict = Depends(get_current_user)):
    goal_store.delete_profile(user["id"])
    return goal_store.goal_data(user["id"])


@app.post("/api/nutrition/goal")
def api_start_goal(req: StartGoalReq, user: dict = Depends(get_current_user)):
    _nutrition(goal_store.start_goal, user["id"], req.kind, req.day, req.target_weight)
    return goal_store.goal_data(user["id"])


@app.patch("/api/nutrition/goal")
def api_update_goal(req: GoalEditReq, user: dict = Depends(get_current_user)):
    _nutrition(goal_store.update_goal, user["id"], req.delta, req.protein, req.fat, req.recommended, req.refresh, req.target_weight)
    return goal_store.goal_data(user["id"])


@app.delete("/api/nutrition/goal")
def api_end_goal(day: str = Query(max_length=10), user: dict = Depends(get_current_user)):
    _nutrition(goal_store.end_goal, user["id"], day)
    return goal_store.goal_data(user["id"])


@app.get("/api/nutrition/library")
def api_nutrition_library(user: dict = Depends(get_current_user)):
    return {"foods": food_store.list_foods(user["id"]), "meals": food_store.list_meals(user["id"]),
            "habits": food_store.food_habits(user["id"]), "basics": food_search.basic_foods()}


@app.get("/api/nutrition/search")
def api_search_foods(q: str = Query(max_length=80), user: dict = Depends(get_current_user)):
    return food_search.search_foods(q)


@app.get("/api/nutrition/products")
def api_search_products(q: str = Query(max_length=80), user: dict = Depends(get_current_user)):
    """Prodotti confezionati di Open Food Facts, per nome. Solo su richiesta: non va chiamato a ogni lettera."""
    return _nutrition(food_search.search_products, q)


@app.get("/api/nutrition/barcode/{code}")
def api_barcode(code: str, user: dict = Depends(get_current_user)):
    return _nutrition(food_search.lookup_barcode, user["id"], code[:40])


@app.post("/api/nutrition/foods")
def api_create_food(req: FoodReq, user: dict = Depends(get_current_user)):
    return _nutrition(food_store.save_food, user["id"], req.name, req.values, None, req.source, req.barcode, req.portion_dicts())


@app.put("/api/nutrition/foods/{food_id}")
def api_update_food(food_id: int, req: FoodReq, user: dict = Depends(get_current_user)):
    return _nutrition(food_store.save_food, user["id"], req.name, req.values, food_id, None, None, req.portion_dicts())


@app.delete("/api/nutrition/foods/{food_id}")
def api_delete_food(food_id: int, user: dict = Depends(get_current_user)):
    _nutrition(food_store.delete_food, user["id"], food_id)
    return {"status": "deleted"}


@app.post("/api/nutrition/meals")
def api_create_meal(req: MealReq, user: dict = Depends(get_current_user)):
    return _nutrition(food_store.save_meal, user["id"], req.name, [i.model_dump() for i in req.items])


@app.put("/api/nutrition/meals/{meal_id}")
def api_update_meal(meal_id: int, req: MealReq, user: dict = Depends(get_current_user)):
    return _nutrition(food_store.save_meal, user["id"], req.name, [i.model_dump() for i in req.items], meal_id)


@app.delete("/api/nutrition/meals/{meal_id}")
def api_delete_meal(meal_id: int, user: dict = Depends(get_current_user)):
    _nutrition(food_store.delete_meal, user["id"], meal_id)
    return {"status": "deleted"}


# Le modifiche al diario rispondono con il giorno aggiornato: l'app non deve chiederlo di nuovo
@app.post("/api/nutrition/entries")
def api_add_food_entry(req: FoodEntryReq, user: dict = Depends(get_current_user)):
    entry_id = _nutrition(food_store.add_entry, user["id"], req.day, req.slot, req.meal_id, req.food_id, req.grams)
    return {"id": entry_id, "day": _food_day(user["id"], req.day)}


@app.put("/api/nutrition/entries/{entry_id}")
def api_update_food_entry(entry_id: int, req: FoodEntryEditReq, user: dict = Depends(get_current_user)):
    day = _nutrition(food_store.update_entry, user["id"], entry_id, req.grams)
    return _food_day(user["id"], day)


@app.delete("/api/nutrition/entries/{entry_id}")
def api_delete_food_entry(entry_id: int, user: dict = Depends(get_current_user)):
    _nutrition(food_store.delete_entry, user["id"], entry_id)
    return {"status": "deleted"}


# 1. ROTTE STATICHE: devono precedere tassativamente quella con {exercise}
@app.get("/api/analytics/exercises")
def api_distinct_exercises(user: dict = Depends(get_current_user)):
    return get_distinct_logged_exercises(user["id"])


# Volume settimanale per distretto muscolare
@app.get("/api/analytics/weekly-volume")
def api_weekly_volume(user: dict = Depends(get_current_user)):
    return get_weekly_muscle_volume(user["id"])


# Serie per gruppo muscolare negli ultimi N giorni (equilibrio muscolare)
@app.get("/api/analytics/muscle-volume")
def api_muscle_volume(days: int = Query(default=30, ge=1, le=365), user: dict = Depends(get_current_user)):
    return {"days": days, "sets": get_muscle_volume(user["id"], days)}


# Confronto tra gli ultimi N giorni e gli N giorni precedenti
@app.get("/api/analytics/compare")
def api_compare_periods(days: int = Query(default=28, ge=0, le=365), user: dict = Depends(get_current_user)):
    uid = user["id"]
    if days == 0:       # tutto: i giorni dal primo allenamento (servono per la media a settimana), senza un «prima»
        days = max(7, days_since_first_workout(uid))
        return {"days": days, "current": {**get_period_summary(uid, days), "muscles": get_muscle_volume(uid, days)},
                "previous": {**get_period_summary(uid, 0), "muscles": {}}}
    return {
        "days": days,
        "current": {**get_period_summary(uid, days), "muscles": get_muscle_volume(uid, days)},
        "previous": {**get_period_summary(uid, days, offset_days=days), "muscles": get_muscle_volume(uid, days, offset_days=days)},
    }


# --- Progressi per scheda e per esercizio. days = 0 significa «tutto» ---------------
@app.get("/api/progress/routines")
def api_progress_overview(days: int = Query(default=90, ge=0, le=3650), user: dict = Depends(get_current_user)):
    return routines_overview(user["id"], days)


# routine_id = 0: allenamenti senza scheda
@app.get("/api/progress/routines/{routine_id}")
def api_progress_routine(routine_id: int, days: int = Query(default=90, ge=0, le=3650), user: dict = Depends(get_current_user)):
    data = routine_progress(user["id"], routine_id, days)
    if data is None:
        raise HTTPException(status_code=404, detail="Scheda non trovata")
    return data


# Il nome è un parametro (non parte del percorso): può contenere anche «/»
@app.get("/api/progress/exercise")
def api_progress_exercise(
    name: str = Query(min_length=1, max_length=100),
    days: int = Query(default=90, ge=0, le=3650),
    user: dict = Depends(get_current_user),
):
    return {**exercise_progress(user["id"], name, days), "stall": Coach(user["id"]).stall(name)}


@app.get("/api/progress/personal")
def api_progress_personal(days: int = Query(default=30, ge=0, le=3650), user: dict = Depends(get_current_user)):
    uid = user["id"]
    return {**personal_stats(uid, days), "check": checkup.goal_check(uid), "maintenance": checkup.maintenance(uid)}


@app.post("/api/progress/check/apply")
def api_apply_check(user: dict = Depends(get_current_user)):
    """Accetta la modifica delle calorie proposta dall'ultima verifica."""
    _nutrition(checkup.apply_proposal, user["id"])
    return goal_store.goal_data(user["id"])


@app.put("/api/progress/strength-exercises")
def api_set_strength_exercises(req: StrengthExercisesReq, user: dict = Depends(get_current_user)):
    if not set_strength_exercises(user["id"], req.exercises):
        raise HTTPException(status_code=400, detail="Scegli solo esercizi con i pesi che hai già registrato")
    return {"status": "saved"}


# Dati completi per il grafico (1RM, Volume, Max Weight)
@app.get("/api/analytics/{exercise}")
def api_progression(exercise: str, user: dict = Depends(get_current_user)):
    data = get_exercise_progression(user["id"], exercise)
    return [{
        "date": d[0][:10],
        "1rm": round(d[1], 1) if d[1] is not None else 0,
        "volume": round(d[2], 1) if d[2] is not None else 0,
        "max_weight": round(d[3], 1) if d[3] is not None else 0
    } for d in data]


# Rinominare un esercizio: prima si mostra cosa cambierebbe, poi si aggiorna tutto insieme
@app.get("/api/exercises/rename-preview")
def api_rename_preview(
    name: str = Query(min_length=1, max_length=100), new_name: str = Query(min_length=1, max_length=60),
    user: dict = Depends(get_current_user),
):
    return rename_preview(user["id"], name, new_name)


@app.post("/api/exercises/rename")
def api_rename_exercise(req: RenameExerciseReq, user: dict = Depends(get_current_user)):
    try:
        return rename_exercise(user["id"], req.name, req.new_name)
    except ExerciseError as e:
        raise HTTPException(status_code=422, detail=str(e))


@app.get("/api/exercises/{exercise}/last")
def api_last_exercise_performance(exercise: str, user: dict = Depends(get_current_user)):
    data = get_last_exercise_performance(user["id"], exercise)
    return {**data, "coach": Coach(user["id"]).plan(exercise)} if data else {"found": False}


@app.get("/api/coach/recap/{workout_id}")
def api_coach_recap(workout_id: int, held: bool = Query(default=False), user: dict = Depends(get_current_user)):
    recap = Coach(user["id"]).recap(workout_id, held)
    if recap is None:
        raise HTTPException(status_code=404, detail="Riepilogo non disponibile")
    return recap


# Obiettivi del coach per un esercizio: proposti dall'app finché l'utente non li cambia
@app.get("/api/coach/goal")
def api_get_goal(name: str = Query(min_length=1, max_length=100), user: dict = Depends(get_current_user)):
    return exercise_goal(user["id"], name)


@app.put("/api/coach/goal")
def api_save_goal(req: ExerciseGoalReq, user: dict = Depends(get_current_user)):
    try:
        save_goal(user["id"], req.name, req.model_dump(exclude={"name"}))
    except CoachError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return exercise_goal(user["id"], req.name)


@app.delete("/api/coach/goal")
def api_reset_goal(name: str = Query(min_length=1, max_length=100), user: dict = Depends(get_current_user)):
    reset_goal(user["id"], name)
    return exercise_goal(user["id"], name)


# --- File statici e pagine pubbliche ----------------------------------------------
app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")


@app.get("/")
def serve_pwa():
    return HTMLResponse(render_index(WEB_DIR), headers={"Cache-Control": "no-cache"})


@app.get("/api/admin/stats")
def api_admin_stats(
    tz_offset: int = Query(default=0, ge=-840, le=840),     # Date.getTimezoneOffset() del browser: decide quando inizia «oggi»
    admin: dict = Depends(get_admin_user),
):
    """Numeri aggregati, più chi si sta allenando adesso e chi l'ha fatto oggi (con email). Mai esercizi, pesi o note."""
    return admin_stats.collect_stats(tz_offset)


@app.get("/admin")
def serve_admin():
    # La pagina è statica e innocua: i dati arrivano da /api/admin/stats, che verifica l'admin.
    return FileResponse(WEB_DIR / "admin.html")


@app.get("/privacy")
def serve_privacy():
    return FileResponse(WEB_DIR / "privacy.html")


@app.get("/sw.js")
def serve_service_worker():
    # Servito dalla radice: uno Service Worker può controllare solo le pagine
    # dentro il proprio percorso, e da /static/ non avrebbe mai coperto "/".
    return FileResponse(
        WEB_DIR / "sw.js",
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache"}
    )
