# Gym Tracker: file di contesto

> Scopo: permettere a una nuova chat con Claude di riprendere il lavoro senza rifare domande già chiarite.
> All'inizio di ogni chat: leggi questo file, poi controlla lo stato reale del codice (`git log`, `git branch -r`),
> perché il file può restare indietro rispetto al repository. **Fonte di verità = codice nel repository.**
> Fine di ogni chat: aggiorna "Da fare" e "Registro modifiche" qui sotto (e la copia nel Project "Gym-Tracker",
> `claude/gym-tracker-context.md`: devono restare uguali).

Ultimo aggiornamento: 2026-12-05 (chat 1: costruzione dell'app, passi 1-6, admin).

---

## 1. Il progetto in breve

- App web (PWA) per registrare gli allenamenti in palestra, **multi-utente**, interfaccia e documentazione **in italiano**.
- Repository GitHub: `giovannipantano/gym-tracker-bot` (branch `main` + un branch per ogni funzione; l'utente fa il merge).
- Stack: Python, FastAPI + Pydantic v2, SQLite (WAL), un solo file HTML (`src/web/index.html`) con JavaScript senza framework,
  Tailwind (build statica locale) e Chart.js (locale), service worker.
- Nasce come bot Telegram: Telegram è stato **rimosso** del tutto. Resta solo un residuo cosmetico: la descrizione del servizio systemd
  dice ancora "Gym Tracker Telegram Bot" (si cambia in `/etc/systemd/system/gymbot.service`, riga `Description=`).

## 2. Come lavorare con l'utente (importante)

- L'utente scrive in **italiano** (all'inizio scriveva in inglese). Rispondi nella lingua dell'ultimo messaggio.
- Non è un programmatore esperto: **spiega cosa fai e perché**, dai comandi completi da copiare, dì sempre **dove** vanno eseguiti
  (PC Windows/PowerShell oppure server Ubuntu). Errori già successi: ha lanciato comandi del server sul PC e `scp` dal server stesso.
- Lavoro **a passi**, un branch per passo, commit con messaggi **significativi in italiano**; mai push su `main`.
  L'utente testa sul PC, fa il merge, poi aggiorna il server. Prima di passare al passo successivo aspetta la sua conferma.
- Funzioni rimandate in modo esplicito ("non è ancora il momento"): non proporle di nuovo senza motivo.
- Non inventare dati e non aggirare blocchi di rete: se un comando non può girare nel sandbox, dillo e dai il comando per il suo PC.
- Fine lavoro: poche righe su cosa è cambiato, i passi da fare lui (pytest, merge, deploy) e un solo prossimo passo.

## 3. Ambiente e deploy

**PC dell'utente (sviluppo):** Windows, PowerShell, progetto in `C:\Users\super\Desktop\Personal\Projects\gym-tracker-bot`,
venv `.venv`, Node.js installato (serve solo per ricostruire gli asset). Modifica/testa sul PC, poi `git push`.

**Server:** Ubuntu (cloud Oracle-style), utente `ubuntu`, cartella `~/gym-tracker-bot`, virtualenv `.venv`.
Servizio systemd **`gymbot`** (`.venv/bin/python -m src.main`), uvicorn su `127.0.0.1:8000` dietro reverse proxy Caddy con HTTPS.
URL pubblico: **https://gdgymtracker.duckdns.org** (DuckDNS). Comandi: `sudo systemctl restart|status gymbot`,
log con `journalctl -u gymbot`.

**Procedura di aggiornamento:** (1) sul PC `git checkout <branch>`, `git pull`, `python -m pytest`; (2) merge su `main` (GitHub PR);
(3) sul server: backup, `git pull`, `sudo systemctl restart gymbot`; (4) se ci sono nuove classi Tailwind: sul PC
`node scripts/build_assets.mjs` e commit di `src/web/vendor`.

**Sandbox di Claude (effimero):** si perde tra una sessione e l'altra. Per lavorare: aggiungere il repo con `add_repo`
(`giovannipantano/gym-tracker-bot`, access push), clonare, creare un branch da `origin/main`. Dal sandbox il push ai branch funziona
(Claude GitHub App installata). **Non** si riescono a installare pacchetti (PyPI/npm bloccati): niente `fastapi`, quindi
`tests/test_api.py` e gli endpoint non girano qui; girano sul PC dell'utente. Il resto dei test (`pytest --ignore=tests/test_api.py`) gira.
Playwright con Chromium è preinstallato: si usa per provare l'interfaccia con API simulate (CDN esterne bloccate: i test aggiungono
`.hidden{display:none !important}` perché Tailwind non carica).

## 4. Architettura (file principali)

| Percorso | Contenuto |
|---|---|
| `src/main.py` | Avvia uvicorn su 127.0.0.1:8000 |
| `src/api.py` | Tutti gli endpoint, middleware log accessi + `Cache-Control: no-store` su `/api/`, limiti anti-abuso, admin |
| `src/database.py` | Schema, migrazioni automatiche in `init_db`, funzioni su allenamenti/serie/statistiche |
| `src/users.py` | Utenti, sessioni (token salvati come SHA-256), token email, cancellazione account (cascata), export dati |
| `src/auth.py` | Hash password scrypt, `RateLimiter` in memoria |
| `src/routines.py` | Schede: CRUD, import CSV, schede modello |
| `src/body.py` | Peso corporeo |
| `src/admin.py` | Statistiche per `/admin` (conteggi + chi si sta allenando adesso) |
| `src/emailer.py` | SMTP; se non configurato scrive l'email nel log |
| `src/pages.py` | `render_index()`: usa gli asset locali se esistono, altrimenti le CDN |
| `src/catalog.py`, `src/config.py` | Gruppi muscolari; variabili d'ambiente (`.env`) |
| `src/web/index.html` | Tutta l'interfaccia (schermate di accesso + tab Workout, Storico, Progressi, Schede, Account, modali) |
| `src/web/admin.html`, `privacy.html`, `sw.js`, `manifest.json`, `icons/`, `vendor/` | Pagina admin, informativa (modello), service worker (cache `gym-tracker-cache-v4`, network-first), PWA, asset locali |
| `scripts/` | `backup_db.py`, `build_assets.mjs`, `claim_legacy_data.py`, `send_newsletter.py`, `make_icons.py` |
| `tests/` | pytest: database, auth, users, routines, emailer, newsletter, body, pages, admin, backup, api (richiede fastapi+httpx) |

**Dati (SQLite):** `users`, `sessions`, `email_tokens`, `routines`, `routine_exercises`, `workouts` (con `notes`, `is_active`,
`start_time`/`end_time` in **UTC**), `sets` (peso, ripetizioni, durata), `body_weights` (una al giorno per utente).
Ogni query filtra per `user_id`: **l'isolamento tra utenti è una regola da non rompere mai** (ogni nuovo endpoint deve avere un test
che verifica che un altro utente non possa leggere/modificare i dati).

**Interfaccia:** colori tramite variabili CSS (tema chiaro/scuro/automatico, preferenza in `localStorage` `gym_theme`); i colori
non vanno scritti a mano nel markup ma con le classi semantiche (`bg-surface`, `text-fg`, `text-muted`, `border-line`, ...).
Banner di installazione PWA (Android `beforeinstallprompt`, istruzioni su iPhone), scorri-per-eliminare (`data-swipe`),
grafici Chart.js che seguono il tema. Token di sessione in `localStorage` (`gym_token`).

## 5. Configurazione (`.env` sul server, non nel repo)

`SECRET_KEY` (obbligatoria, ≥32 caratteri), `BASE_URL`, `REGISTRATION_INVITE_CODE` (opzionale), `REQUIRE_EMAIL_VERIFICATION`,
`SESSION_DAYS`, `ADMIN_EMAILS`, `SMTP_*`, `DATABASE_PATH`, `BACKUP_DIR`, `BACKUP_KEEP`, `BACKUP_REMOTE`, `BACKUP_REMOTE_KEEP_DAYS`.
Esempio commentato in `.env.example`. **Mai** scrivere segreti, password o token reali in file, commit o chat.

## 6. Operazioni

- **Log accessi:** una riga per richiesta (metodo, percorso, esito, durata, id utente, IP; mai email/token):
  `journalctl -u gymbot | grep gymbot.access | grep "uid=3 "`.
- **Admin:** `/admin` (link nella scheda Account) per chi è in `ADMIN_EMAILS`: utenti, attivi, allenamenti, andamento 30 giorni,
  backup, disco, SMTP, **elenco di chi ha un allenamento in corso adesso** (mostra le email: da citare nell'informativa privacy).
- **Backup:** cron notturno 03:15 → `scripts/backup_db.py` (copia verificata, rotazione 14) + copia cifrata su Google Drive con rclone
  (remote `gym_tracker_backups:` + layer crypt `cloudcrypt:`, `BACKUP_REMOTE=cloudcrypt:`). Codici di uscita 0/1/2.
  Le chiavi di cifratura rclone devono stare nel password manager dell'utente, fuori dal server. Ripristino descritto nel README.
- **Query utili** per ispezionare il database: fornite nella chat 1 (utenti, attività, esercizi più usati, workout dimenticati aperti).

## 7. Cronologia di cosa è stato fatto (tutto in `main`)

1. Correzioni, rimozione di Telegram, account multi-utente (email+password, schede per utente, import CSV, cancellazione account,
   newsletter con consenso e disiscrizione), PWA, test, README. Storico a pagine, asset locali (Tailwind/Chart.js), icona propria.
2. Schermata allenamento: modifica/elimina singola serie, note per allenamento, durata.
3. Progressi: peso corporeo, equilibrio muscolare, confronto tra due periodi.
4. Schede: nulla (scelta dell'utente).
5. Interfaccia: tema chiaro/scuro automatico, invito a installare l'app, scorri per eliminare.
6. Operazioni: log con id utente, `/admin`, backup notturno cifrato fuori server.
7. Admin: sezione "In allenamento adesso" (unita in `main`, commit `0f45faa`).

## 8. Da fare / aperto

- **SMTP non configurato** (verifica email, reset password, newsletter non partono). Spiegato Gmail/Brevo, non fatto.
- **`privacy.html` è un modello**: da compilare i campi `[tra parentesi quadre]` prima di invitare altre persone.
- Cambiare `Description=` del servizio systemd (cosmetico).
- Funzioni **rimandate** dall'utente: timer di recupero, avvisi per record personali, peso suggerito per la serie successiva.
- Notifiche: escluse per scelta.
- **Problema aperto:** un'amica su Android non riesce ad aprire l'app/sito (vecchia versione installata?). Servono sintomo preciso e
  se funziona da altri telefoni; non risolto nella chat 1. Possibili cause: copia PWA vecchia, rete/DNS di DuckDNS sul suo operatore.
- Verificare che il backup notturno giri davvero (tile "ultimo backup" in `/admin`) e provare un ripristino su PC almeno una volta.
- Segnalato dall'utente il 18/11: vedeva ancora "allenamento in corso" e non l'email in `/admin`: probabile deploy/riavvio mancante o
  allenamento senza `user_id` (dati della vecchia versione); non confermato.

## 9. Regole tecniche da ricordare

- Tutti i timestamp nel database sono **UTC**; la UI converte. Il fuso dell'utente è Europe/Rome.
- Nuove classi Tailwind nel markup ⇒ ricostruire `src/web/vendor/tailwind.css` sul PC (il sandbox non può) e fare commit.
- Cambiando file serviti dal service worker valutare di incrementare `CACHE_NAME` in `sw.js`.
- I test dell'API non girano nel sandbox: non dichiarare "tutto passa" senza dirlo; chiedere all'utente di lanciare `python -m pytest`.
- Su Windows i test non devono usare script di shell finti (è già successo con rclone): simulare in Python.
- Numeri decimali inseriti dall'utente possono avere la virgola ("78,4"): gestirla.
- Mai committare `.env`, database o backup. Mai riportare email o token di utenti reali nei file di contesto.

## 10. Registro modifiche di questo file

- 2026-12-05: prima versione, scritta alla fine della chat 1.
