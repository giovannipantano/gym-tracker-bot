"""Test degli endpoint HTTP. Richiedono fastapi e httpx (pip install -r requirements-dev.txt)."""
import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from src import config, emailer, users  # noqa: E402
from src.api import ALL_LIMITERS, app  # noqa: E402


@pytest.fixture(autouse=True)
def reset_limiters():
    for limiter in ALL_LIMITERS:
        limiter.reset_all()
    yield


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture
def outbox(monkeypatch):
    """Cattura le email che l'app proverebbe a inviare."""
    sent = []
    monkeypatch.setattr(emailer, "send_email", lambda to, subject, body, headers=None: sent.append((to, subject, body)) or True)
    return sent


def register(client, email="mario@example.com", password="password-lunga-1", **extra):
    return client.post("/api/auth/register", json={"email": email, "password": password, **extra})


def auth(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def logged(client):
    data = register(client).json()
    return auth(data["token"])


def test_public_config(client):
    data = client.get("/api/public-config").json()
    assert data["invite_required"] is False and "Petto" in data["muscle_groups"]


def test_register_login_me_logout(client):
    r = register(client, "Mario@Example.com", marketing_opt_in=True)
    assert r.status_code == 200
    body = r.json()
    assert body["user"]["email"] == "mario@example.com" and body["user"]["marketing_opt_in"] is True
    assert "password" not in str(body).lower()
    assert client.get("/api/auth/me", headers=auth(body["token"])).json()["email"] == "mario@example.com"
    login = client.post("/api/auth/login", json={"email": "mario@example.com", "password": "password-lunga-1"}).json()
    assert client.post("/api/auth/logout", headers=auth(login["token"])).status_code == 200
    assert client.get("/api/auth/me", headers=auth(login["token"])).status_code == 401


def test_register_validation_and_duplicates(client):
    assert register(client, "non-una-mail").status_code == 422
    assert register(client, password="corta").status_code == 422
    assert register(client).status_code == 200
    assert register(client).status_code == 409


def test_wrong_password_and_lockout(client):
    register(client)
    for _ in range(5):
        assert client.post("/api/auth/login", json={"email": "mario@example.com", "password": "sbagliata!"}).status_code == 401
    r = client.post("/api/auth/login", json={"email": "mario@example.com", "password": "password-lunga-1"})
    assert r.status_code == 429


def test_unknown_email_same_error(client):
    r = client.post("/api/auth/login", json={"email": "nessuno@example.com", "password": "password-lunga-1"})
    assert r.status_code == 401


def test_auth_required(client):
    assert client.get("/api/routines").status_code == 401
    assert client.get("/api/routines", headers=auth("finto")).status_code == 401
    assert client.get("/api/workout/active").status_code == 401


def test_invite_code(client, monkeypatch):
    monkeypatch.setattr(config, "REGISTRATION_INVITE_CODE", "famiglia")
    assert client.get("/api/public-config").json()["invite_required"] is True
    assert register(client).status_code == 403
    assert register(client, invite_code="sbagliato").status_code == 403
    assert register(client, invite_code="famiglia").status_code == 200


def test_verification_flow(client, outbox):
    register(client)
    assert "#verify=" in outbox[0][2]
    token = outbox[0][2].split("#verify=")[1].split()[0]
    assert client.post("/api/auth/verify-email", json={"token": "finto"}).status_code == 400
    assert client.post("/api/auth/verify-email", json={"token": token}).status_code == 200
    assert client.post("/api/auth/verify-email", json={"token": token}).status_code == 400  # monouso
    assert users.get_user_by_email("mario@example.com")["email_verified"] is True


def test_verification_required_blocks_login(client, outbox, monkeypatch):
    monkeypatch.setattr(config, "REQUIRE_EMAIL_VERIFICATION", True)
    assert register(client).json() == {"verification_required": True}
    r = client.post("/api/auth/login", json={"email": "mario@example.com", "password": "password-lunga-1"})
    assert r.status_code == 403


def test_forgot_and_reset_password(client, outbox):
    old = register(client).json()["token"]
    outbox.clear()
    assert client.post("/api/auth/forgot-password", json={"email": "nessuno@example.com"}).status_code == 200
    assert outbox == []  # nessuna rivelazione
    assert client.post("/api/auth/forgot-password", json={"email": "mario@example.com"}).status_code == 200
    token = outbox[0][2].split("#reset=")[1].split()[0]
    assert client.post("/api/auth/reset-password", json={"token": token, "password": "breve"}).status_code == 422
    assert client.post("/api/auth/reset-password", json={"token": token, "password": "nuova-password-2"}).status_code == 200
    assert client.post("/api/auth/reset-password", json={"token": token, "password": "altra-password-3"}).status_code == 400
    assert client.get("/api/auth/me", headers=auth(old)).status_code == 401  # sessioni chiuse
    assert client.post("/api/auth/login", json={"email": "mario@example.com", "password": "nuova-password-2"}).status_code == 200


def test_change_password(client):
    token = register(client).json()["token"]
    other = client.post("/api/auth/login", json={"email": "mario@example.com", "password": "password-lunga-1"}).json()["token"]
    h = auth(token)
    assert client.post("/api/auth/change-password", headers=h, json={"current_password": "no", "new_password": "nuova-password-2"}).status_code == 403
    assert client.post("/api/auth/change-password", headers=h, json={"current_password": "password-lunga-1", "new_password": "nuova-password-2"}).status_code == 200
    assert client.get("/api/auth/me", headers=h).status_code == 200            # sessione corrente mantenuta
    assert client.get("/api/auth/me", headers=auth(other)).status_code == 401  # le altre chiuse


def test_marketing_toggle(client, logged):
    assert client.patch("/api/auth/me", headers=logged, json={"marketing_opt_in": True}).json()["marketing_opt_in"] is True
    assert client.patch("/api/auth/me", headers=logged, json={"marketing_opt_in": False}).json()["marketing_opt_in"] is False


def test_unsubscribe_get_is_harmless_and_post_works(client):
    token = register(client, marketing_opt_in=True).json()["user"]
    uid = token["id"]
    from src.auth import unsubscribe_signature
    sig = unsubscribe_signature(uid)
    assert client.get(f"/unsubscribe?u={uid}&t={sig}").status_code == 200
    assert users.get_user(uid)["marketing_opt_in"] is True  # la GET non cambia nulla
    assert client.post(f"/unsubscribe?u={uid}&t=falsa").status_code == 400
    assert client.get(f"/unsubscribe?u={uid}&t=falsa").status_code == 400
    assert client.post(f"/unsubscribe?u={uid}&t={sig}").status_code == 200
    assert users.get_user(uid)["marketing_opt_in"] is False


def test_delete_account(client):
    token = register(client).json()["token"]
    h = auth(token)
    assert client.post("/api/auth/delete-account", headers=h, json={"password": "sbagliata"}).status_code == 403
    assert client.post("/api/auth/delete-account", headers=h, json={"password": "password-lunga-1"}).status_code == 200
    assert client.get("/api/auth/me", headers=h).status_code == 401
    assert users.get_user_by_email("mario@example.com") is None
    assert register(client).status_code == 200  # l'email torna disponibile


def test_export(client, logged):
    data = client.get("/api/auth/export", headers=logged).json()
    assert data["account"]["email"] == "mario@example.com" and "workouts" in data


def test_routines_crud_and_import(client, logged):
    ex = [{"name": "Panca", "muscle_group": "Petto", "note": "3x8"}]
    r = client.post("/api/routines", headers=logged, json={"name": "Push", "notes": "", "exercises": ex})
    assert r.status_code == 200
    rid = r.json()["id"]
    assert client.post("/api/routines", headers=logged, json={"name": "push", "notes": "", "exercises": ex}).status_code == 409
    assert client.post("/api/routines", headers=logged, json={"name": "X", "notes": "", "exercises": []}).status_code == 422
    assert client.put(f"/api/routines/{rid}", headers=logged, json={"name": "Push B", "notes": "", "exercises": ex}).json()["name"] == "Push B"
    imp = client.post("/api/routines/import", headers=logged, json={"csv": "scheda,esercizio\nPull,Trazioni\n"}).json()
    assert imp["created"] == ["Pull"]
    assert client.post("/api/routines/import", headers=logged, json={"csv": "a,b\n1,2"}).status_code == 422
    # "Pull" esiste già (importata sopra): il modello aggiunge solo le altre 4 schede
    created = client.post("/api/routines/template", headers=logged).json()["created"]
    assert len(created) == 4 and "Pull" not in created
    assert client.delete(f"/api/routines/{rid}", headers=logged).status_code == 200
    assert client.delete(f"/api/routines/{rid}", headers=logged).status_code == 404


def test_full_workout_flow(client, logged):
    ex = [{"name": "Panca", "muscle_group": "Petto", "note": ""}]
    rid = client.post("/api/routines", headers=logged, json={"name": "Push", "notes": "", "exercises": ex}).json()["id"]
    assert client.get("/api/workout/active", headers=logged).json() == {"active": False}
    assert client.post("/api/workout/start", headers=logged, json={"routine_id": 9999}).status_code == 404
    assert client.post("/api/workout/start", headers=logged, json={"routine_id": rid}).status_code == 200
    assert client.post("/api/workout/start", headers=logged, json={"routine_id": rid}).status_code == 400
    sets = {"exercise": "panca", "sets": [{"weight": 80, "reps": 8}, {"weight": 80, "reps": 0, "duration": 30}]}
    assert client.post("/api/workout/sets", headers=logged, json=sets).status_code == 200
    active = client.get("/api/workout/active", headers=logged).json()
    assert active["split"] == "Push" and active["routine"]["exercises"][0]["name"] == "Panca"
    assert [s["exercise"] for s in active["sets"]] == ["Panca", "Panca"]
    assert client.delete("/api/workout/sets/last", headers=logged).status_code == 200
    assert client.post("/api/workout/sets", headers=logged, json={"exercise": "Panca", "sets": [{"weight": 85, "reps": 5}]}).status_code == 200
    assert client.post("/api/workout/end", headers=logged).status_code == 200
    hist = client.get("/api/workouts/history", headers=logged).json()["items"]
    assert len(hist) == 1 and hist[0]["split"] == "Push"
    assert client.get("/api/analytics/exercises", headers=logged).json() == ["Panca"]
    assert len(client.get("/api/analytics/Panca", headers=logged).json()) == 1
    assert client.get("/api/analytics/weekly-volume", headers=logged).json()["Petto"] == 1
    assert client.get("/api/exercises/Panca/last", headers=logged).json()["sets"][0]["weight"] == 85
    assert client.delete(f"/api/workouts/{hist[0]['id']}", headers=logged).status_code == 200


def test_coach_goal_and_advice(client, logged):
    goal = {"name": "Panca", "rep_min": 6, "rep_max": 10, "back_min": 8, "back_max": 12, "rir": 1, "step": 5}
    assert client.get("/api/coach/goal", params={"name": "Panca"}).status_code == 401
    assert client.put("/api/coach/goal", headers=logged, json=goal).json()["goal"]["saved"] is True
    assert client.put("/api/coach/goal", headers=logged, json={**goal, "rep_min": 10}).status_code == 422
    client.post("/api/workout/start", headers=logged, json={"routine_id": None})
    client.post("/api/workout/sets", headers=logged, json={"exercise": "Panca", "sets": [{"weight": 80, "reps": 10, "rir": 1}]})
    client.post("/api/workout/end", headers=logged)
    first = client.get("/api/exercises/Panca/last", headers=logged).json()["coach"]["sets"][0]
    assert (first["weight"], first["reps"]) == (85, 7)
    # Un altro utente non vede né gli obiettivi né lo storico
    other = auth(register(client, "altro@example.com").json()["token"])
    assert client.get("/api/coach/goal", headers=other, params={"name": "Panca"}).json()["goal"]["saved"] is False
    assert client.get("/api/exercises/Panca/last", headers=other).json() == {"found": False}
    client.delete("/api/coach/goal", headers=other, params={"name": "Panca"})
    assert client.get("/api/coach/goal", headers=logged, params={"name": "Panca"}).json()["goal"]["saved"] is True
    assert client.delete("/api/coach/goal", headers=logged, params={"name": "Panca"}).json()["goal"]["saved"] is False


def test_coach_recap(client, logged):
    workout = client.post("/api/workout/start", headers=logged, json={"routine_id": None}).json()["id"]
    client.post("/api/workout/sets", headers=logged, json={"exercise": "Panca", "sets": [{"weight": 80, "reps": 9}]})
    client.post("/api/workout/end", headers=logged)
    recap = client.get(f"/api/coach/recap/{workout}", headers=logged).json()
    assert recap["exercises"][0]["next"]["reps"] == 10 and recap["exercises"][0]["goal"] is None
    other = auth(register(client, "altro@example.com").json()["token"])
    assert client.get(f"/api/coach/recap/{workout}", headers=other).status_code == 404
    assert client.get(f"/api/coach/recap/{workout}").status_code == 401
    assert client.get("/api/progress/exercise", headers=logged, params={"name": "Panca"}).json()["stall"] is None


def test_routine_active_switch(client, logged):
    ids = [client.post("/api/routines", headers=logged, json={"name": n, "exercises": [{"name": "Panca"}]}).json()["id"] for n in ("A", "B")]
    url = f"/api/routines/{ids[0]}/active"
    saved = client.put(url, headers=logged, json={"active": False}).json()
    assert [r["active"] for r in saved] == [False, True]
    assert client.get("/api/home", headers=logged).json()["next"]["id"] == ids[1]
    assert client.put(url, headers=logged, json={}).status_code == 422
    assert client.put(url, json={"active": True}).status_code == 401
    other = auth(register(client, "altro@example.com").json()["token"])
    assert client.put(url, headers=other, json={"active": True}).status_code == 404
    assert client.get("/api/routines", headers=logged).json()[0]["active"] is False
    # Modificare la scheda non la riattiva, e si può comunque iniziare
    assert client.put(f"/api/routines/{ids[0]}", headers=logged, json={"name": "A2", "exercises": [{"name": "Dip"}]}).json()["active"] is False
    assert client.post("/api/workout/start", headers=logged, json={"routine_id": ids[0]}).json()["split"] == "A2"


def test_free_workout(client, logged):
    r = client.post("/api/workout/start", headers=logged, json={"routine_id": None})
    assert r.json()["split"] == "Allenamento libero"


def test_invalid_set_payloads(client, logged):
    client.post("/api/workout/start", headers=logged, json={"routine_id": None})
    assert client.post("/api/workout/sets", headers=logged, json={"exercise": "", "sets": [{"weight": 1, "reps": 1}]}).status_code == 422
    assert client.post("/api/workout/sets", headers=logged, json={"exercise": "X", "sets": []}).status_code == 422
    assert client.post("/api/workout/sets", headers=logged, json={"exercise": "X", "sets": [{"weight": -5, "reps": 1}]}).status_code == 422


def test_two_users_are_isolated(client):
    a = auth(register(client, "a@example.com").json()["token"])
    b = auth(register(client, "b@example.com").json()["token"])
    rid = client.post("/api/routines", headers=a, json={"name": "Push", "notes": "", "exercises": [{"name": "Panca", "muscle_group": "Petto", "note": ""}]}).json()["id"]
    client.post("/api/workout/start", headers=a, json={"routine_id": rid})
    client.post("/api/workout/sets", headers=a, json={"exercise": "Panca", "sets": [{"weight": 80, "reps": 8}]})
    client.post("/api/workout/end", headers=a)
    wid = client.get("/api/workouts/history", headers=a).json()["items"][0]["id"]

    assert client.get("/api/routines", headers=b).json() == []
    assert client.get("/api/workouts/history", headers=b).json() == {"items": [], "has_more": False}
    assert client.get("/api/analytics/exercises", headers=b).json() == []
    assert client.delete(f"/api/workouts/{wid}", headers=b).status_code == 404
    assert client.put(f"/api/routines/{rid}", headers=b, json={"name": "H", "notes": "", "exercises": [{"name": "x", "muscle_group": None, "note": ""}]}).status_code == 404
    assert client.post("/api/workout/start", headers=b, json={"routine_id": rid}).status_code == 404
    assert len(client.get("/api/workouts/history", headers=a).json()["items"]) == 1


def test_static_pages(client):
    assert client.get("/").status_code == 200
    assert client.get("/privacy").status_code == 200
    sw = client.get("/sw.js")
    assert sw.status_code == 200 and "javascript" in sw.headers["content-type"]


def test_api_responses_not_cached(client, logged):
    assert "no-store" in client.get("/api/routines", headers=logged).headers.get("cache-control", "")


def test_history_paging(client, logged):
    for i in range(5):
        client.post("/api/workout/start", headers=logged, json={"routine_id": None})
        client.post("/api/workout/sets", headers=logged, json={"exercise": f"Es{i}", "sets": [{"weight": 10, "reps": 5}]})
        client.post("/api/workout/end", headers=logged)
    page1 = client.get("/api/workouts/history?limit=2", headers=logged).json()
    page2 = client.get("/api/workouts/history?limit=2&offset=2", headers=logged).json()
    page3 = client.get("/api/workouts/history?limit=2&offset=4", headers=logged).json()
    assert [len(p["items"]) for p in (page1, page2, page3)] == [2, 2, 1]
    assert [p["has_more"] for p in (page1, page2, page3)] == [True, True, False]
    ids = [w["id"] for p in (page1, page2, page3) for w in p["items"]]
    assert ids == sorted(ids, reverse=True) and len(set(ids)) == 5   # nessun doppione, dal più recente
    assert client.get("/api/workouts/history?limit=0", headers=logged).status_code == 422
    assert client.get("/api/workouts/history?offset=-1", headers=logged).status_code == 422


def _workout_with_set(client, h, reps=8):
    client.post("/api/workout/start", headers=h, json={"routine_id": None})
    client.post("/api/workout/sets", headers=h, json={"exercise": "Panca", "sets": [{"weight": 80, "reps": reps}]})


def test_active_workout_exposes_set_ids_notes_and_elapsed(client, logged):
    _workout_with_set(client, logged)
    active = client.get("/api/workout/active", headers=logged).json()
    assert active["notes"] == "" and active["elapsed_seconds"] >= 0
    assert isinstance(active["sets"][0]["id"], int)


def test_edit_and_delete_single_set(client, logged):
    _workout_with_set(client, logged)
    set_id = client.get("/api/workout/active", headers=logged).json()["sets"][0]["id"]
    assert client.patch(f"/api/sets/{set_id}", headers=logged, json={"weight": 82.5, "reps": 6}).status_code == 200
    s = client.get("/api/workout/active", headers=logged).json()["sets"][0]
    assert (s["weight"], s["reps"], s["duration"]) == (82.5, 6, None)
    # serie a tempo: le ripetizioni vengono azzerate
    assert client.patch(f"/api/sets/{set_id}", headers=logged, json={"weight": 0, "reps": 9, "duration": 60}).status_code == 200
    s = client.get("/api/workout/active", headers=logged).json()["sets"][0]
    assert (s["reps"], s["duration"]) == (0, 60)
    assert client.patch(f"/api/sets/{set_id}", headers=logged, json={"weight": 5}).status_code == 422   # né reps né durata
    assert client.patch(f"/api/sets/{set_id}", headers=logged, json={"weight": -1, "reps": 5}).status_code == 422
    assert client.delete(f"/api/sets/{set_id}", headers=logged).status_code == 200
    assert client.delete(f"/api/sets/{set_id}", headers=logged).status_code == 404
    assert client.patch(f"/api/sets/{set_id}", headers=logged, json={"reps": 5}).status_code == 404
    assert client.get("/api/workout/active", headers=logged).json()["sets"] == []


def test_edit_set_in_workout_with_set(client, logged):
    _workout_with_set(client, logged)
    client.post("/api/workout/end", headers=logged)
    item = client.get("/api/workouts/history", headers=logged).json()["items"][0]
    assert client.patch(f"/api/sets/{item['sets'][0]['id']}", headers=logged, json={"weight": 90, "reps": 5}).status_code == 200
    assert client.get("/api/workouts/history", headers=logged).json()["items"][0]["sets"][0]["weight"] == 90


def test_rir_optional_in_log_edit_and_history(client, logged):
    client.post("/api/workout/start", headers=logged, json={"routine_id": None})
    r = client.post("/api/workout/sets", headers=logged, json={"exercise": "Panca", "sets": [
        {"weight": 80, "reps": 8}, {"weight": 80, "reps": 6, "rir": 0}]})
    assert r.status_code == 200
    sets = client.get("/api/workout/active", headers=logged).json()["sets"]
    assert [s["rir"] for s in sets] == [None, 0]
    # fuori intervallo o non intero: rifiutato
    for bad in (-1, 11, 1.5):
        r = client.post("/api/workout/sets", headers=logged, json={"exercise": "Panca", "sets": [{"weight": 80, "reps": 5, "rir": bad}]})
        assert r.status_code == 422
    assert client.patch(f"/api/sets/{sets[0]['id']}", headers=logged, json={"weight": 80, "reps": 8, "rir": 2}).status_code == 200
    assert client.patch(f"/api/sets/{sets[0]['id']}", headers=logged, json={"weight": 80, "reps": 8, "rir": 11}).status_code == 422
    client.post("/api/workout/end", headers=logged)
    hist = client.get("/api/workouts/history", headers=logged).json()["items"][0]["sets"]
    assert [s["rir"] for s in hist] == [2, 0]


def test_workout_notes_roundtrip(client, logged):
    _workout_with_set(client, logged)
    wid = client.get("/api/workout/active", headers=logged).json()["id"]
    assert client.put(f"/api/workouts/{wid}/notes", headers=logged, json={"notes": "  Dormito poco  "}).status_code == 200
    assert client.get("/api/workout/active", headers=logged).json()["notes"] == "Dormito poco"
    client.post("/api/workout/end", headers=logged)
    assert client.get("/api/workouts/history", headers=logged).json()["items"][0]["notes"] == "Dormito poco"
    assert client.put(f"/api/workouts/{wid}/notes", headers=logged, json={"notes": "x" * 1001}).status_code == 422
    assert client.put("/api/workouts/9999/notes", headers=logged, json={"notes": "a"}).status_code == 404
    assert client.put(f"/api/workouts/{wid}/notes", headers=logged, json={"notes": ""}).status_code == 200   # si può svuotare


def test_history_duration(client, logged):
    from src.database import get_connection
    _workout_with_set(client, logged)
    client.post("/api/workout/end", headers=logged)
    wid = client.get("/api/workouts/history", headers=logged).json()["items"][0]["id"]
    with get_connection() as conn:
        conn.execute("UPDATE workouts SET start_time = '2025-01-01 10:00:00', end_time = '2025-01-01 10:52:30' WHERE id = ?", (wid,))
    assert client.get("/api/workouts/history", headers=logged).json()["items"][0]["duration_seconds"] == 3150
    with get_connection() as conn:   # allenamento dimenticato aperto per un giorno intero
        conn.execute("UPDATE workouts SET end_time = '2025-01-02 10:00:00' WHERE id = ?", (wid,))
    assert client.get("/api/workouts/history", headers=logged).json()["items"][0]["duration_seconds"] is None


def test_other_user_cannot_touch_my_sets_or_notes(client):
    a = auth(register(client, "a@example.com").json()["token"])
    b = auth(register(client, "b@example.com").json()["token"])
    _workout_with_set(client, a)
    active = client.get("/api/workout/active", headers=a).json()
    set_id, wid = active["sets"][0]["id"], active["id"]
    assert client.patch(f"/api/sets/{set_id}", headers=b, json={"reps": 1}).status_code == 404
    assert client.delete(f"/api/sets/{set_id}", headers=b).status_code == 404
    assert client.put(f"/api/workouts/{wid}/notes", headers=b, json={"notes": "x"}).status_code == 404
    assert client.get("/api/workout/active", headers=a).json()["sets"][0]["reps"] == 8


def test_body_weight_endpoints(client, logged):
    assert client.get("/api/body-weight", headers=logged).json() == []
    assert client.post("/api/body-weight", headers=logged, json={"weight_kg": 80.26, "date": "2026-01-10"}).json() == {"date": "2026-01-10", "weight_kg": 80.3}
    assert client.post("/api/body-weight", headers=logged, json={"weight_kg": 79.0, "date": "2026-01-10"}).status_code == 200   # sostituisce
    assert client.post("/api/body-weight", headers=logged, json={"weight_kg": 78.0}).status_code == 200                           # oggi
    data = client.get("/api/body-weight", headers=logged).json()
    assert [d["weight_kg"] for d in data] == [79.0, 78.0]
    assert client.post("/api/body-weight", headers=logged, json={"weight_kg": 5}).status_code == 422
    assert client.post("/api/body-weight", headers=logged, json={"weight_kg": 80, "date": "ieri"}).status_code == 422
    assert client.post("/api/body-weight", headers=logged, json={"weight_kg": 80, "date": "2999-01-01"}).status_code == 422
    assert client.delete("/api/body-weight/2026-01-10", headers=logged).status_code == 200
    assert client.delete("/api/body-weight/2026-01-10", headers=logged).status_code == 404


def test_body_weight_is_private_and_needs_login(client):
    a = auth(register(client, "a@example.com").json()["token"])
    b = auth(register(client, "b@example.com").json()["token"])
    client.post("/api/body-weight", headers=a, json={"weight_kg": 80, "date": "2026-01-10"})
    assert client.get("/api/body-weight", headers=b).json() == []
    assert client.delete("/api/body-weight/2026-01-10", headers=b).status_code == 404
    assert client.get("/api/body-weight").status_code == 401
    assert client.post("/api/body-weight", json={"weight_kg": 80}).status_code == 401


def _done_workout(client, h, exercise="Panca", reps=5):
    client.post("/api/workout/start", headers=h, json={"routine_id": None})
    client.post("/api/workout/sets", headers=h, json={"exercise": exercise, "sets": [{"weight": 100, "reps": reps}] * 3})
    client.post("/api/workout/end", headers=h)


def test_muscle_volume_endpoint(client, logged):
    _done_workout(client, logged)
    data = client.get("/api/analytics/muscle-volume?days=30", headers=logged).json()
    assert data["days"] == 30 and data["sets"]["Petto"] == 3 and data["sets"]["Gambe"] == 0
    assert client.get("/api/analytics/muscle-volume", headers=logged).json()["days"] == 30      # default
    assert client.get("/api/analytics/muscle-volume?days=0", headers=logged).status_code == 422
    assert client.get("/api/analytics/muscle-volume?days=1000", headers=logged).status_code == 422


def test_compare_endpoint(client, logged):
    from src.database import get_connection
    _done_workout(client, logged)                      # oggi: periodo corrente
    _done_workout(client, logged, "Squat", reps=8)     # lo spostiamo nel periodo precedente
    with get_connection() as conn:
        wid = conn.execute("SELECT MAX(id) FROM workouts").fetchone()[0]
        conn.execute("UPDATE workouts SET start_time = datetime('now', '-10 days'), end_time = datetime('now', '-10 days', '+1 hour') WHERE id = ?", (wid,))
    data = client.get("/api/analytics/compare?days=7", headers=logged).json()
    assert data["days"] == 7
    assert data["current"]["workouts"] == 1 and data["previous"]["workouts"] == 1
    assert data["current"]["sets"] == 3 and data["current"]["volume"] == 1500.0
    assert data["previous"]["volume"] == 2400.0 and data["previous"]["duration_seconds"] == 3600
    assert data["current"]["muscles"]["Petto"] == 3 and data["previous"]["muscles"]["Gambe"] == 3
    everything = client.get("/api/analytics/compare?days=0", headers=logged).json()        # tutto: dal primo allenamento, senza un «prima»
    assert (everything["days"], everything["current"]["workouts"], everything["previous"]["sets"]) == (11, 2, 0)
    assert client.get("/api/analytics/compare?days=-1", headers=logged).status_code == 422


def test_compare_is_private(client):
    a = auth(register(client, "a@example.com").json()["token"])
    b = auth(register(client, "b@example.com").json()["token"])
    _done_workout(client, a)
    data = client.get("/api/analytics/compare?days=7", headers=b).json()
    assert data["current"]["workouts"] == 0 and data["current"]["muscles"]["Petto"] == 0


# --- Amministrazione e log degli accessi --------------------------------------------
def test_admin_stats_requires_admin(client, logged, monkeypatch):
    assert client.get("/api/admin/stats").status_code == 401
    assert client.get("/api/admin/stats", headers=logged).status_code == 403
    assert client.get("/api/auth/me", headers=logged).json()["is_admin"] is False

    monkeypatch.setattr(config, "ADMIN_EMAILS", {"mario@example.com"})
    assert client.get("/api/auth/me", headers=logged).json()["is_admin"] is True
    res = client.get("/api/admin/stats", headers=logged)
    assert res.status_code == 200
    data = res.json()
    assert data["users"]["total"] == 1 and data["in_progress_now"] == [] and data["completed_today"] == []
    assert client.get("/api/admin/stats?tz_offset=-60", headers=logged).status_code == 200
    assert client.get("/api/admin/stats?tz_offset=9999", headers=logged).status_code == 422
    assert "mario@example.com" not in res.text      # nessun allenamento oggi: nessuna email nella risposta


def test_admin_needs_verified_email_when_smtp_is_on(client, logged, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_EMAILS", {"mario@example.com"})
    monkeypatch.setattr(config, "SMTP_ENABLED", True)
    assert client.get("/api/admin/stats", headers=logged).status_code == 403


def test_admin_page_is_served(client):
    assert client.get("/admin").status_code == 200


def test_access_log_records_user_id_but_no_secrets(client, caplog):
    import logging
    token = register(client).json()["token"]
    uid = client.get("/api/auth/me", headers=auth(token)).json()["id"]
    with caplog.at_level(logging.INFO, logger="gymbot.access"):
        client.get("/api/routines", headers=auth(token))
        client.get("/api/routines")                                   # senza accesso
    lines = [r.getMessage() for r in caplog.records if r.name == "gymbot.access"]
    assert any(f"GET /api/routines -> 200" in l and f"uid={uid}" in l for l in lines)
    assert any("GET /api/routines -> 401" in l and "uid=-" in l for l in lines)
    assert not any(token in l or "mario@example.com" in l for l in lines)


# --- Progressi per scheda ------------------------------------------------------------
def test_progress_endpoints(client, logged):
    exercise = {"name": "Panca", "muscle_group": "Petto", "note": ""}
    rid = client.post("/api/routines", headers=logged, json={"name": "Push", "notes": "", "exercises": [exercise]}).json()["id"]
    client.post("/api/workout/start", headers=logged, json={"routine_id": rid})
    for name in ("Panca", "Croci/cavi"):
        client.post("/api/workout/sets", headers=logged, json={"exercise": name, "sets": [{"weight": 80, "reps": 5}]})
    client.post("/api/workout/end", headers=logged)

    overview = client.get("/api/progress/routines", headers=logged).json()
    assert overview["days"] == 90 and overview["routines"][0]["name"] == "Push" and overview["routines"][0]["workouts"] == 1
    detail = client.get(f"/api/progress/routines/{rid}?days=30", headers=logged).json()
    assert detail["exercises"][0]["name"] == "Panca" and detail["extra"][0]["name"] == "Croci/cavi"
    exercise = client.get("/api/progress/exercise", params={"name": "Croci/cavi", "days": 0}, headers=logged).json()
    assert len(exercise["points"]) == 1 and exercise["points"][0]["routine"] == "Push"

    assert client.get("/api/progress/routines/999", headers=logged).status_code == 404
    assert client.get("/api/progress/routines?days=-1", headers=logged).status_code == 422
    assert client.get("/api/progress/exercise", headers=logged).status_code == 422
    assert client.get("/api/progress/routines").status_code == 401


def test_progress_is_private(client):
    a = auth(register(client, "a@example.com").json()["token"])
    b = auth(register(client, "b@example.com").json()["token"])
    rid = client.post("/api/routines", headers=a, json={"name": "Push", "notes": "", "exercises": [{"name": "Panca", "muscle_group": "Petto", "note": ""}]}).json()["id"]
    _done_workout(client, a)
    assert client.get(f"/api/progress/routines/{rid}", headers=b).status_code == 404
    assert client.get("/api/progress/routines", headers=b).json()["routines"] == []
    assert client.get("/api/progress/routines/0", headers=b).json()["workouts"] == 0
    assert client.get("/api/progress/exercise?name=Panca", headers=b).json()["points"] == []


def test_personal_stats_endpoints(client, logged):
    _done_workout(client, logged)
    client.post("/api/body-weight", headers=logged, json={"weight_kg": 80, "date": None})
    data = client.get("/api/progress/personal", headers=logged).json()
    assert data["days"] == 30 and data["current"]["sets"] == 3 and data["relative"]["exercises"][0]["name"] == "Panca"
    url = "/api/progress/strength-exercises"
    assert client.put(url, headers=logged, json={"exercises": ["Panca"]}).status_code == 200
    assert client.get("/api/progress/personal", headers=logged).json()["relative"]["custom"] is True
    assert client.put(url, headers=logged, json={"exercises": ["Inventato"]}).status_code == 400
    assert client.put(url, headers=logged, json={"exercises": ["a", "b", "c", "d"]}).status_code == 422
    assert client.put(url, json={"exercises": []}).status_code == 401
    assert client.get("/api/progress/personal").status_code == 401


def test_home_order_and_display_name(client, logged):
    make = lambda name: client.post("/api/routines", headers=logged, json={"name": name, "notes": "", "exercises": [{"name": "Panca", "muscle_group": None, "note": ""}]}).json()["id"]
    one, two = make("Uno"), make("Due")
    assert client.get("/api/home", headers=logged).json()["next"]["id"] == one
    assert [r["id"] for r in client.put("/api/routines/order", headers=logged, json={"ids": [two, one]}).json()] == [two, one]
    assert client.get("/api/home", headers=logged).json()["next"]["id"] == two
    assert client.put("/api/routines/order", headers=logged, json={"ids": [two]}).status_code == 409
    assert client.get("/api/home").status_code == 401 and client.put("/api/routines/order", json={"ids": []}).status_code == 401

    assert client.get("/api/auth/me", headers=logged).json()["display_name"] is None
    assert client.patch("/api/auth/me", headers=logged, json={"display_name": "  Mario   R. "}).json()["display_name"] == "Mario R."
    assert client.patch("/api/auth/me", headers=logged, json={"marketing_opt_in": True}).json()["display_name"] == "Mario R."
    assert client.get("/api/auth/export", headers=logged).json()["account"]["display_name"] == "Mario R."
    assert client.patch("/api/auth/me", headers=logged, json={"display_name": ""}).json()["display_name"] is None
    assert client.patch("/api/auth/me", headers=logged, json={"display_name": "x" * 41}).status_code == 422


def test_history_endpoints(client, logged):
    _done_workout(client, logged)
    wid = client.get("/api/history", headers=logged).json()["workouts"][0]["id"]
    detail = client.get(f"/api/history/{wid}", headers=logged).json()
    assert detail["exercises"][0]["name"] == "Panca" and len(detail["exercises"][0]["sets"]) == 3
    period = {"start": "2020-01-01T00:00:00+01:00", "end": "2100-01-01T00:00:00Z", "previous_start": "2019-01-01T00:00:00Z", "previous_end": "2020-01-01T00:00:00Z"}
    assert client.get("/api/history/recap", params=period, headers=logged).json()["current"]["workouts"] == 1
    assert client.get("/api/history/recap", params={**period, "end": "boh"}, headers=logged).status_code == 422
    assert client.get("/api/history/recap", headers=logged).status_code == 422
    other = auth(register(client, "altro@example.com").json()["token"])
    assert client.get(f"/api/history/{wid}", headers=other).status_code == 404
    assert client.get("/api/history", headers=other).json()["workouts"] == []
    assert client.get("/api/history").status_code == 401 and client.get("/api/history/recap", params=period).status_code == 401


def test_rename_endpoints(client, logged):
    _done_workout(client, logged)
    params = {"name": "Panca", "new_name": "Panca piana"}
    assert client.get("/api/exercises/rename-preview", params=params, headers=logged).json()["sets"] == 3
    assert client.post("/api/exercises/rename", json=params, headers=logged).json() == {"name": "Panca piana", "sets": 3}
    assert client.get("/api/analytics/exercises", headers=logged).json() == ["Panca piana"]
    assert client.post("/api/exercises/rename", json={**params, "new_name": "   "}, headers=logged).status_code == 422
    assert client.get("/api/exercises/rename-preview", params=params).status_code == 401
    assert client.post("/api/exercises/rename", json=params).status_code == 401


def test_start_and_log_return_the_active_workout(client, logged):
    started = client.post("/api/workout/start", headers=logged, json={"routine_id": None}).json()
    assert started["workout"]["active"] is True and started["workout"]["sets"] == []
    body = {"exercise": "Panca", "sets": [{"weight": 80, "reps": 6, "rir": 0}]}
    logged_set = client.post("/api/workout/sets", headers=logged, json=body).json()
    active = client.get("/api/workout/active", headers=logged).json()
    assert logged_set["workout"]["sets"] == active["sets"] and active["sets"][0]["rir"] == 0


def test_logged_workout_is_only_the_users_own(client):
    a = auth(register(client, "a@example.com").json()["token"])
    b = auth(register(client, "b@example.com").json()["token"])
    client.post("/api/workout/start", headers=a, json={"routine_id": None})
    client.post("/api/workout/sets", headers=a, json={"exercise": "Segreto", "sets": [{"weight": 80, "reps": 6}]})
    client.post("/api/workout/start", headers=b, json={"routine_id": None})
    res = client.post("/api/workout/sets", headers=b, json={"exercise": "Squat", "sets": [{"weight": 100, "reps": 5}]}).json()
    assert [s["exercise"] for s in res["workout"]["sets"]] == ["Squat"]


def test_page_is_compressed_and_versioned_files_are_cached(client):
    page = client.get("/", headers={"Accept-Encoding": "gzip"})
    assert page.headers["content-encoding"] == "gzip" and page.headers["cache-control"] == "no-cache"
    assert "content-encoding" not in client.get("/", headers={"Accept-Encoding": "identity"}).headers
    assert "immutable" in client.get("/static/vendor/tailwind.css?v=1").headers["cache-control"]
    assert "immutable" not in client.get("/static/manifest.json").headers.get("cache-control", "")
    assert client.get("/api/public-config").headers["cache-control"] == "no-store"


def test_active_workout_has_the_color_of_its_routine(client, logged):
    ids = [client.post("/api/routines", headers=logged, json={"name": n, "notes": "", "exercises": [{"name": "Squat"}]}).json()["id"]
           for n in ("Uno", "Due")]
    client.put("/api/routines/order", headers=logged, json={"ids": ids[::-1]})   # riordinando il colore non cambia
    started = client.post("/api/workout/start", headers=logged, json={"routine_id": ids[1]}).json()
    assert started["workout"]["color_index"] == 1
    client.post("/api/workout/end", headers=logged)
    free = client.post("/api/workout/start", headers=logged, json={"routine_id": None}).json()
    assert free["workout"]["color_index"] is None


def test_color_index_ignores_other_users(client):
    a = auth(register(client, "a@example.com").json()["token"])
    b = auth(register(client, "b@example.com").json()["token"])
    routine = {"name": "Mia", "notes": "", "exercises": [{"name": "Squat"}]}
    client.post("/api/routines", headers=a, json=routine)
    rid = client.post("/api/routines", headers=b, json=routine).json()["id"]
    assert client.post("/api/workout/start", headers=b, json={"routine_id": rid}).json()["workout"]["color_index"] == 0


def test_nutrition_endpoints_and_isolation(client, logged):
    values = {"kcal": 350, "protein": 7, "carbs": 78, "fat": 0.6}
    assert client.get("/api/nutrition/library").status_code == 401
    food = client.post("/api/nutrition/foods", headers=logged, json={"name": "Riso", "values": values}).json()
    bad = client.post("/api/nutrition/foods", headers=logged, json={"name": "Pane", "values": {"kcal": 270}})
    assert bad.status_code == 422 and "proteine" in bad.json()["detail"]
    meal = client.post("/api/nutrition/meals", headers=logged,
                       json={"name": "Riso in bianco", "items": [{"food_id": food["id"], "grams": 100}]}).json()
    added = client.post("/api/nutrition/entries", headers=logged,
                        json={"day": "2026-01-05", "slot": "lunch", "meal_id": meal["id"]}).json()
    assert added["day"]["totals"]["kcal"] == 350
    entry = added["id"]
    changed = client.put(f"/api/nutrition/entries/{entry}", headers=logged, json={"grams": [200]}).json()
    assert changed["totals"]["kcal"] == 700
    assert client.put("/api/nutrition/day/2026-01-05", headers=logged, json={"complete": True}).json()["complete"] is True
    assert client.get("/api/nutrition/day?day=ieri", headers=logged).status_code == 422
    assert client.delete(f"/api/nutrition/foods/{food['id']}", headers=logged).status_code == 422       # usato nel pasto

    other = auth(register(client, "altro@example.com").json()["token"])
    library = client.get("/api/nutrition/library", headers=other).json()
    assert (library["foods"], library["meals"], library["habits"]) == ([], [], {})
    assert all(food["values"]["kcal"] and "id" not in food for food in library["basics"])
    assert client.get("/api/nutrition/day?day=2026-01-05", headers=other).json()["entries"] == []
    body = {"name": "Mio", "values": values}
    assert client.put(f"/api/nutrition/foods/{food['id']}", headers=other, json=body).status_code == 404
    assert client.put(f"/api/nutrition/meals/{meal['id']}", headers=other, json={"name": "Mio", "items": [{"food_id": food["id"], "grams": 1}]}).status_code == 404
    assert client.put(f"/api/nutrition/entries/{entry}", headers=other, json={"grams": [1]}).status_code == 404
    for path in (f"foods/{food['id']}", f"meals/{meal['id']}", f"entries/{entry}"):
        assert client.delete(f"/api/nutrition/{path}", headers=other).status_code == 404

    for path in (f"entries/{entry}", f"meals/{meal['id']}", f"foods/{food['id']}"):
        assert client.delete(f"/api/nutrition/{path}", headers=logged).status_code == 200


def test_goal_endpoints_and_isolation(client, logged):
    profile = {"sex": "m", "birth_date": "1996-03-14", "height_cm": 178, "steps": 8000, "weight_kg": 76.4, "day": "2026-01-05"}
    assert client.get("/api/nutrition/goal").status_code == 401
    assert client.put("/api/nutrition/profile", headers=logged, json=profile).status_code == 422               # senza consenso
    assert client.put("/api/nutrition/profile", headers=logged, json={**profile, "consent": True}).json()["estimate"]["bmr"] > 1700
    wrong = client.post("/api/nutrition/goal", headers=logged, json={"kind": "cut", "day": "2026-01-05", "target_weight": 90})
    assert wrong.status_code == 422 and "76,4" in wrong.json()["detail"]
    goal = client.post("/api/nutrition/goal", headers=logged, json={"kind": "cut", "day": "2026-01-05", "target_weight": 74}).json()["goal"]
    assert client.patch("/api/nutrition/goal", headers=logged, json={"delta": -200}).json()["goal"]["kcal"] == goal["kcal"] + 100
    day = client.put("/api/nutrition/day/2026-01-05", headers=logged, json={"steps": 9000}).json()
    assert day["steps"] == 9000 and day["complete"] is False and day["goal"]["kind"] == "cut"
    assert client.put("/api/nutrition/day/2026-01-05", headers=logged, json={"complete": True}).json()["steps"] == 9000

    other = auth(register(client, "altro@example.com").json()["token"])
    assert client.get("/api/nutrition/goal", headers=other).json()["goal"] is None
    assert client.get("/api/nutrition/day?day=2026-01-05", headers=other).json()["goal"] is None
    assert client.delete("/api/nutrition/goal?day=2026-01-06", headers=other).status_code == 404
    assert client.delete("/api/nutrition/profile", headers=other).status_code == 200
    assert client.get("/api/nutrition/goal", headers=logged).json()["goal"]["delta"] == -200
    assert client.delete("/api/nutrition/goal?day=2026-01-06", headers=logged).json()["previous"]["kind"] == "cut"
    assert client.delete("/api/nutrition/profile", headers=logged).json()["profile"] is None


def test_food_search_and_barcode_endpoints(client, logged, monkeypatch):
    from src import food_search
    assert client.get("/api/nutrition/search?q=riso").status_code == 401
    assert client.get("/api/nutrition/barcode/3017620422003").status_code == 401
    assert client.get("/api/nutrition/search?q=riso", headers=logged).json()[0]["values"]["kcal"] == 350
    monkeypatch.setattr(food_search, "_fetch", lambda code: None)
    assert client.get("/api/nutrition/barcode/3017620422003", headers=logged).status_code == 404
    assert client.get("/api/nutrition/barcode/123", headers=logged).status_code == 422

    def broken(code):
        raise TimeoutError()
    monkeypatch.setattr(food_search, "_fetch", broken)
    assert client.get("/api/nutrition/barcode/96385074", headers=logged).status_code == 503
    values = {"kcal": 350, "protein": 7, "carbs": 78, "fat": 0.6}
    food = client.post("/api/nutrition/foods", headers=logged,
                       json={"name": "Riso", "values": values, "source": "off", "barcode": "96385074"}).json()
    assert client.get("/api/nutrition/barcode/96385074", headers=logged).json()["food_id"] == food["id"]
    edited = client.put(f"/api/nutrition/foods/{food['id']}", headers=logged,
                        json={"name": "Riso", "values": values, "portions": [{"name": "Tazza", "grams": 90}]}).json()
    assert edited["portions"] == [{"name": "Tazza", "grams": 90}] and edited["barcode"] == "96385074"


def test_products_endpoint(client, logged, monkeypatch):
    from src import food_search
    assert client.get("/api/nutrition/products?q=yogurt").status_code == 401
    monkeypatch.setattr(food_search, "_searched", {})
    monkeypatch.setattr(food_search, "_fetch_search", lambda query: {"hits": [{"code": "96385074", "product_name": "Yogurt", "nutriments": {}}]})
    assert client.get("/api/nutrition/products?q=yogurt", headers=logged).json()["products"][0]["code"] == "96385074"
    assert client.get("/api/nutrition/products?q=a", headers=logged).status_code == 422

    def broken(query):
        raise TimeoutError()
    monkeypatch.setattr(food_search, "_fetch_search", broken)
    assert client.get("/api/nutrition/products?q=latte", headers=logged).status_code == 503


def test_goal_check_is_in_progress_and_home(client, logged):
    from datetime import datetime, timedelta, timezone
    from src.database import get_connection
    ago = lambda d: (datetime.now(timezone.utc).date() - timedelta(days=d)).isoformat()                          # noqa: E731
    assert client.post("/api/progress/check/apply").status_code == 401
    assert client.post("/api/progress/check/apply", headers=logged).status_code == 422      # niente da applicare
    assert client.get("/api/home", headers=logged).json()["check"] is None
    profile = {"sex": "m", "birth_date": "1995-05-05", "height_cm": 180, "steps": 8000, "consent": True, "weight_kg": 80, "day": ago(0)}
    client.put("/api/nutrition/profile", headers=logged, json=profile)
    client.post("/api/nutrition/goal", headers=logged, json={"kind": "cut", "day": ago(0), "target_weight": 75})
    for d in range(22):
        client.post("/api/body-weight", headers=logged, json={"weight_kg": 80, "date": ago(d)})
    with get_connection() as conn:
        conn.execute("UPDATE nutrition_goals SET start_day = ?", (ago(14),))
    data = client.get("/api/progress/personal", headers=logged).json()
    assert data["check"]["status"] == "slow" and data["maintenance"]["measured"] is None
    assert client.get("/api/home", headers=logged).json()["check"]["end"] == data["check"]["end"]
    other = auth(register(client, "altra@example.com").json()["token"])
    assert client.get("/api/progress/personal", headers=other).json()["check"] is None
    assert client.get("/api/home", headers=other).json()["check"] is None
