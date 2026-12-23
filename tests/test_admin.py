"""Statistiche per la pagina /admin: solo numeri aggregati, calcolati correttamente."""
import json
from datetime import datetime, timezone

from src import admin, users
from src.database import end_active_workout, get_connection, log_sets_batch, start_new_workout


def test_empty_database(fresh_db):
    stats = admin.collect_stats()
    assert stats["users"]["total"] == 0
    assert stats["workouts"]["completed"] == 0
    assert len(stats["signups_daily"]) == admin.SERIES_DAYS
    assert all(d["count"] == 0 for d in stats["workouts_daily"])
    assert stats["system"]["backup"]["count"] == 0


def test_counts(make_user):
    a = make_user(verified=True, marketing=True)
    b = make_user()
    wid = start_new_workout(a, "Push")
    log_sets_batch(a, wid, "Panca", [(80, 8, None), (80, 7, None)])
    end_active_workout(a, wid)
    start_new_workout(b, "Legs")      # resta in corso

    stats = admin.collect_stats()
    assert stats["users"] == {**stats["users"], "total": 2, "verified": 1, "newsletter": 1, "new_7d": 2}
    assert stats["workouts"]["completed"] == 1 and stats["workouts"]["in_progress"] == 1
    assert stats["workouts"]["sets"] == 2 and stats["workouts"]["last_7d"] == 1
    assert stats["signups_daily"][-1]["count"] == 2        # oggi
    assert stats["workouts_daily"][-1]["count"] == 1


def test_active_users_use_session_activity(make_user):
    a = make_user()
    b = make_user()
    users.create_session(a)
    old = users.create_session(b)
    with get_connection() as conn:
        conn.execute("UPDATE sessions SET last_used_at = datetime('now', '-10 days') WHERE user_id = ?", (b,))
    u = admin.collect_stats()["users"]
    assert (u["active_1d"], u["active_7d"], u["active_30d"]) == (1, 1, 2)


def test_no_email_without_workouts(make_user):
    # Le email compaiono solo negli elenchi di chi si allena, mai nelle altre statistiche
    make_user(email="segreto@example.com")
    assert "segreto" not in json.dumps(admin.collect_stats())


def test_in_progress_now_lists_who_is_training(make_user):
    a = make_user(email="a@example.com")
    b = make_user(email="b@example.com")
    c = make_user(email="c@example.com")
    wa = start_new_workout(a, "Push")
    log_sets_batch(a, wa, "Panca", [(80, 8, None), (80, 7, None)])
    wb = start_new_workout(b, "Legs")
    end_active_workout(b, wb)                 # finito: non deve comparire
    start_new_workout(c, "Pull")
    with get_connection() as conn:            # c è "dimenticato aperto" da 20 ore
        conn.execute("UPDATE workouts SET start_time = datetime('now', '-20 hours') WHERE user_id = ?", (c,))

    live = admin.collect_stats()["in_progress_now"]
    assert [w["email"] for w in live] == ["c@example.com", "a@example.com"]      # ordinati per inizio
    by_email = {w["email"]: w for w in live}
    assert by_email["a@example.com"]["sets"] == 2 and by_email["a@example.com"]["split"] == "Push"
    assert by_email["a@example.com"]["user_id"] == a and by_email["a@example.com"]["stale"] is False
    assert by_email["c@example.com"]["stale"] is True and by_email["c@example.com"]["minutes"] >= 1190
    assert "b@example.com" not in by_email


def _finished(uid, start, end, sets=1):
    wid = start_new_workout(uid, "Push")
    if sets:
        log_sets_batch(uid, wid, "Panca", [(80, 8, None)] * sets)
    end_active_workout(uid, wid)
    with get_connection() as conn:
        conn.execute("UPDATE workouts SET start_time = ?, end_time = ? WHERE id = ?", (start, end, wid))


def test_day_start_follows_the_viewer_time_zone():
    now = datetime(2026, 12, 23, 23, 30, tzinfo=timezone.utc)             # in Italia sono già le 00:30 del 24
    assert admin.day_start_utc(-60, now) == "2026-12-23 23:00:00"
    assert admin.day_start_utc(0, now) == "2026-12-23 00:00:00"
    assert admin.day_start_utc(300, now) == "2026-12-23 05:00:00"         # New York


def test_completed_today(make_user):
    a, b, c = make_user(email="a@example.com"), make_user(email="b@example.com"), make_user(email="c@example.com")
    _finished(a, "2026-12-23 07:00:00", "2026-12-23 08:05:00", sets=3)
    _finished(b, "2026-12-22 22:30:00", "2026-12-22 23:20:00")            # a cavallo della mezzanotte italiana: conta
    _finished(a, "2026-12-22 17:00:00", "2026-12-22 18:00:00")            # ieri
    _finished(c, "2026-12-19 17:00:00", "2026-12-23 09:00:00")            # dimenticato aperto, chiuso oggi in automatico
    _finished(c, "2026-12-23 09:00:00", "2026-12-23 09:01:00", sets=0)    # aperto per sbaglio
    start_new_workout(c, "Pull")                                         # in corso: sta nell'altro elenco
    with get_connection() as conn:
        done = admin.completed_today(conn, "2026-12-22 23:00:00")
    assert [(w["email"], w["sets"], w["minutes"]) for w in done] == [("a@example.com", 3, 65), ("b@example.com", 1, 50)]


def test_stats_include_completed_today(make_user):
    uid = make_user(email="a@example.com")
    wid = start_new_workout(uid, "Push")
    log_sets_batch(uid, wid, "Panca", [(80, 8, None)])
    assert admin.collect_stats()["completed_today"] == []
    end_active_workout(uid, wid)
    stats = admin.collect_stats()
    assert [w["email"] for w in stats["completed_today"]] == ["a@example.com"] and stats["in_progress_now"] == []


def test_backup_info(tmp_path, monkeypatch):
    from src import config
    monkeypatch.setattr(config, "BACKUP_DIR", str(tmp_path))
    assert admin.backup_info()["count"] == 0
    (tmp_path / "workout_tracker_20260101_000000.db").write_bytes(b"x")
    (tmp_path / "workout_tracker_20260102_000000.db").write_bytes(b"x")
    info = admin.backup_info()
    assert info["count"] == 2 and info["latest_age_hours"] < 1
