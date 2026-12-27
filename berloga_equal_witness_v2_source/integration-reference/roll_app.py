"""BERLOGA Stream Studio v3.9. Kick timers gated by confirmed LIVE."""
from __future__ import annotations

import base64
import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager, asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import urlencode

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from pydantic import BaseModel, Field

BASE = Path(__file__).resolve().parent
load_dotenv(BASE / '.env')
DB_FILE = BASE / 'kick_roll.db'
ADMIN_PASSWORD = os.getenv('ROLL_ADMIN_PASSWORD', '')
OVERLAY_TOKEN = os.getenv('ROLL_OVERLAY_TOKEN', '')
SESSION_SECRET = os.getenv('ROLL_SESSION_SECRET', '')
BROADCASTER_ID = os.getenv('KICK_BROADCASTER_ID', '').strip()
KICK_CLIENT_ID = os.getenv('KICK_CLIENT_ID', '').strip()
KICK_CLIENT_SECRET = os.getenv('KICK_CLIENT_SECRET', '').strip()
KICK_USER_TOKEN = os.getenv('KICK_USER_ACCESS_TOKEN', '').strip()
KICK_PUBLIC_KEY_URL = 'https://api.kick.com/public/v1/public-key'
OAUTH_REDIRECT = os.getenv('KICK_OAUTH_REDIRECT_URI', 'https://bearsberlogaroll.space/kick/oauth/callback').strip()
COOKIE_SECURE = os.getenv('ROLL_SECURE_COOKIE', '1') != '0'
COOKIE_NAME = 'berloga_session'
SESSION_TTL = 30 * 86400
KEY_CACHE: dict = {'pem': None, 'until': 0.0}
LOCK = threading.RLock()
LOGIN_TRIES: dict[str, list[float]] = {}
log = logging.getLogger('berloga.roll')
app = FastAPI(title='BERLOGA Roll Studio', docs_url=None, redoc_url=None)
app.add_middleware(GZipMiddleware, minimum_size=1000)
app.mount('/static', StaticFiles(directory=str(BASE / 'static')), name='static')


@app.middleware('http')
async def cache_policy(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith('/static/') and request.query_params.get('v') in ('350', '351', '360', '361', '370', '371', '380', '390'):
        response.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
    elif request.url.path.startswith('/api/') or request.url.path in ('/', '/login', '/wheel'):
        response.headers['Cache-Control'] = 'no-store'
    return response


def init_db():
    with sqlite3.connect(DB_FILE) as db:
        db.executescript('''
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS draws (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          title TEXT NOT NULL, mode TEXT NOT NULL, keyword TEXT,
          status TEXT NOT NULL DEFAULT 'open', winner_count INTEGER NOT NULL DEFAULT 1,
          created_at INTEGER NOT NULL, closed_at INTEGER, rolled_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS entries (
          draw_id INTEGER NOT NULL, kick_user_id TEXT NOT NULL,
          username TEXT NOT NULL, entered_at INTEGER NOT NULL,
          PRIMARY KEY(draw_id, kick_user_id)
        );
        CREATE TABLE IF NOT EXISTS winners (
          draw_id INTEGER NOT NULL, position INTEGER NOT NULL,
          kick_user_id TEXT NOT NULL, username TEXT NOT NULL,
          PRIMARY KEY(draw_id, position), UNIQUE(draw_id, kick_user_id)
        );
        CREATE TABLE IF NOT EXISTS webhook_seen (event_id TEXT PRIMARY KEY, created_at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS roll_runs (
          draw_id INTEGER PRIMARY KEY, wheel_mode TEXT NOT NULL,
          duration INTEGER NOT NULL, selection_json TEXT NOT NULL,
          eliminated_json TEXT NOT NULL, created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS kick_oauth (
          id INTEGER PRIMARY KEY CHECK(id=1), access_token TEXT NOT NULL,
          refresh_token TEXT, expires_at INTEGER, scope TEXT, updated_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS oauth_pending (
          state TEXT PRIMARY KEY, verifier TEXT NOT NULL, created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS winner_checks (
          draw_id INTEGER PRIMARY KEY,
          kick_user_id TEXT NOT NULL,
          username TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'pending',
          started_at INTEGER NOT NULL,
          expires_at INTEGER NOT NULL,
          confirmed_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS elimination_steps (
          draw_id INTEGER NOT NULL,
          step_no INTEGER NOT NULL,
          kick_user_id TEXT NOT NULL,
          username TEXT NOT NULL,
          state TEXT NOT NULL DEFAULT 'spinning',
          created_at INTEGER NOT NULL,
          completed_at INTEGER,
          PRIMARY KEY(draw_id,step_no),
          UNIQUE(draw_id,kick_user_id)
        );
        CREATE TABLE IF NOT EXISTS winner_attempts (
          draw_id INTEGER NOT NULL,
          attempt_no INTEGER NOT NULL,
          kick_user_id TEXT NOT NULL,
          username TEXT NOT NULL,
          status TEXT NOT NULL,
          kind TEXT NOT NULL,
          selected_at INTEGER NOT NULL,
          started_at INTEGER,
          expires_at INTEGER,
          confirmed_at INTEGER,
          PRIMARY KEY(draw_id,attempt_no)
        );
        ''')
        db.execute('INSERT OR IGNORE INTO app_settings(key,value) VALUES(?,?)',
                   ('chat_auto_post', '1' if os.getenv('KICK_AUTO_POST', '0') == '1' else '0'))
        db.execute('INSERT OR IGNORE INTO app_settings(key,value) VALUES(?,?)',
                   ('winner_reply_timeout', os.getenv('WINNER_REPLY_TIMEOUT', '45')))
        db.commit()


@contextmanager
def db_conn():
    with LOCK:
        db = sqlite3.connect(DB_FILE, timeout=20)
        db.row_factory = sqlite3.Row
        try:
            yield db
            db.commit()
        finally:
            db.close()


@app.on_event('startup')
async def startup():
    if len(ADMIN_PASSWORD) < 12 or len(OVERLAY_TOKEN) < 24:
        raise RuntimeError('Нужны ROLL_ADMIN_PASSWORD (>=12) и ROLL_OVERLAY_TOKEN (>=24) в .env')
    init_db()
    app.state.kick_http = httpx.AsyncClient(timeout=httpx.Timeout(12, connect=5),
                                           limits=httpx.Limits(max_connections=4, max_keepalive_connections=4,
                                                               keepalive_expiry=60))
    shared_wheels.initialize()
    chatbot.initialize()
    chatbot.start()


@app.on_event('shutdown')
async def shutdown():
    await chatbot.stop()
    await app.state.kick_http.aclose()


# ---------------- Sessions ----------------
def session_key() -> bytes:
    material = SESSION_SECRET if SESSION_SECRET else ADMIN_PASSWORD + ':' + OVERLAY_TOKEN
    return hmac.new(material.encode(), b'berloga-session-v3', hashlib.sha256).digest()


def session_token() -> str:
    expiry = str(int(time.time()) + SESSION_TTL)
    salt = secrets.token_urlsafe(12)
    msg = f'{expiry}.{salt}'
    sig = hmac.new(session_key(), msg.encode(), hashlib.sha256).hexdigest()
    return f'{msg}.{sig}'


def valid_session(token: str) -> bool:
    try:
        expiry, salt, signature = token.split('.')
        if not expiry.isdecimal() or int(expiry) < time.time() or len(salt) > 100:
            return False
        msg = f'{expiry}.{salt}'
        expected = hmac.new(session_key(), msg.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(signature, expected)
    except (ValueError, TypeError, AttributeError):
        return False


def is_admin(request: Request) -> bool:
    return valid_session(request.cookies.get(COOKIE_NAME, ''))


def require_admin(request: Request):
    if not is_admin(request):
        raise HTTPException(401, 'Нужно войти в панель')


def require_write(request: Request):
    require_admin(request)
    if request.headers.get('X-Requested-With') != 'BerlogaStudio':
        raise HTTPException(403, 'Нужен заголовок запроса панели')
    origin = request.headers.get('origin')
    if origin:
        from urllib.parse import urlsplit
        parsed = urlsplit(origin)
        if parsed.netloc.lower() != request.url.netloc.lower():
            raise HTTPException(403, 'Неверный Origin')


# ---------------- Models ----------------
class LoginBody(BaseModel):
    password: str = Field(min_length=1, max_length=512)


class StartBody(BaseModel):
    title: str = Field(min_length=1, max_length=100)
    mode: Literal['plus', 'code']
    keyword: str = Field(default='', max_length=40)
    winner_count: int = Field(default=1, ge=1, le=20)


class TestMessage(BaseModel):
    username: str = Field(min_length=1, max_length=50)
    text: str = Field(min_length=1, max_length=200)


class RollBody(BaseModel):
    draw_id: int | None = None
    wheel_mode: Literal['classic', 'elimination'] = 'classic'
    duration: int = Field(default=15, ge=5, le=120)


class SettingBody(BaseModel):
    chat_auto_post: bool | None = None
    winner_reply_timeout: int | None = Field(default=None, ge=10, le=300)


# ---------------- DB helpers ----------------
def api_setting(db, key: str, default=''):
    rec = db.execute('SELECT value FROM app_settings WHERE key=?', (key,)).fetchone()
    return rec['value'] if rec else default


def upsert_setting(db, key: str, value: str):
    db.execute('INSERT INTO app_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
               (key, value))


def current_reply_timeout(db) -> int:
    raw = api_setting(db, 'winner_reply_timeout', '45')
    try:
        val = int(raw)
    except Exception:
        val = 45
    return max(10, min(300, val))


def maybe_expire_confirmation(db, draw_id: int | None = None):
    now = int(time.time())
    if draw_id is None:
        db.execute("UPDATE winner_checks SET status='expired' WHERE status='pending' AND expires_at<?", (now,))
        db.execute("UPDATE winner_attempts SET status='expired' WHERE status='pending' AND expires_at<?", (now,))
    else:
        db.execute("UPDATE winner_checks SET status='expired' WHERE draw_id=? AND status='pending' AND expires_at<?",
                   (draw_id, now))
        db.execute("UPDATE winner_attempts SET status='expired' WHERE draw_id=? AND status='pending' AND expires_at<?",
                   (draw_id, now))


def elimination_progress(db, draw_id: int, total: int, required: int):
    rows = [dict(x) for x in db.execute(
        "SELECT step_no,kick_user_id,username,completed_at FROM elimination_steps "
        "WHERE draw_id=? AND state='completed' ORDER BY step_no", (draw_id,))]
    pending = db.execute("SELECT step_no FROM elimination_steps WHERE draw_id=? AND state='spinning'",
                         (draw_id,)).fetchone()
    return {'total': total, 'remaining': max(0,total-len(rows)), 'required': min(total,required),
            'completed_steps': len(rows), 'pending_step': pending['step_no'] if pending else None,
            'eliminated': rows}


def remaining_entries(db, draw_id: int):
    return [dict(r) for r in db.execute("""SELECT e.kick_user_id,e.username FROM entries e
        WHERE e.draw_id=? AND NOT EXISTS (
          SELECT 1 FROM elimination_steps s
          WHERE s.draw_id=e.draw_id AND s.kick_user_id=e.kick_user_id AND s.state='completed'
        ) ORDER BY e.kick_user_id""", (draw_id,))]


def finalize_elimination(db, draw_id: int, draw, remaining):
    # Only the players still on the wheel can win the initial draw.
    if len(remaining) != min(draw['winner_count'], draw['count']):
        return False
    if db.execute('SELECT 1 FROM winners WHERE draw_id=?', (draw_id,)).fetchone():
        return True
    winners = secrets.SystemRandom().sample(remaining, len(remaining))
    now = int(time.time())
    for position, user in enumerate(winners, 1):
        db.execute('INSERT INTO winners(draw_id,position,kick_user_id,username) VALUES(?,?,?,?)',
                   (draw_id, position, user['kick_user_id'], user['username']))
    eliminated = [r['username'] for r in db.execute(
        "SELECT username FROM elimination_steps WHERE draw_id=? AND state='completed' ORDER BY step_no", (draw_id,))]
    db.execute('UPDATE roll_runs SET selection_json=?,eliminated_json=? WHERE draw_id=?',
               (json.dumps([x['username'] for x in winners],ensure_ascii=False),
                json.dumps(eliminated,ensure_ascii=False), draw_id))
    db.execute("UPDATE draws SET status='rolled',rolled_at=? WHERE id=? AND status='eliminating'", (now,draw_id))
    return True


def read_confirmation(db, draw_id: int):
    maybe_expire_confirmation(db, draw_id)
    row = db.execute('SELECT * FROM winner_checks WHERE draw_id=?', (draw_id,)).fetchone()
    if not row:
        return None
    item = dict(row)
    # Millisecond timestamp lets the browser run a smooth monotonic countdown
    # between polling updates. The server remains authoritative for expiry.
    server_now_ms = int(time.time() * 1000)
    item['server_now_ms'] = server_now_ms
    item['seconds_left'] = max(0, (item['expires_at'] * 1000 - server_now_ms + 999) // 1000) if item['status'] == 'pending' else 0
    return item


def read_draw(db, row):
    if row is None:
        return None
    item = dict(row)
    item['count'] = db.execute('SELECT COUNT(*) FROM entries WHERE draw_id=?', (row['id'],)).fetchone()[0]
    item['winners'] = [dict(r) for r in db.execute(
        'SELECT position, username, kick_user_id FROM winners WHERE draw_id=? ORDER BY position', (row['id'],))]
    run = db.execute('SELECT wheel_mode,duration,created_at FROM roll_runs WHERE draw_id=?', (row['id'],)).fetchone()
    item['wheel'] = dict(run) if run else None
    item['confirmation'] = read_confirmation(db, row['id'])
    item['winner_history'] = [dict(r) for r in db.execute(
        'SELECT attempt_no,username,status,kind,selected_at,started_at,expires_at,confirmed_at '
        'FROM winner_attempts WHERE draw_id=? ORDER BY attempt_no', (row['id'],))]
    item['elimination'] = elimination_progress(db, row['id'], item['count'], row['winner_count']) if (
        row['status'] == 'eliminating' or
        (run and run['wheel_mode'] == 'elimination' and db.execute(
          'SELECT 1 FROM elimination_steps WHERE draw_id=? LIMIT 1', (row['id'],)).fetchone())) else None
    item['can_reroll'] = False
    if item['confirmation'] and item['confirmation']['status'] == 'expired':
        remaining_candidates = db.execute('''SELECT COUNT(*) FROM entries e WHERE e.draw_id=?
          AND NOT EXISTS (SELECT 1 FROM winner_attempts a WHERE a.draw_id=e.draw_id AND a.kick_user_id=e.kick_user_id)
          AND NOT EXISTS (SELECT 1 FROM winners w WHERE w.draw_id=e.draw_id AND w.kick_user_id=e.kick_user_id AND w.position>1)
          AND e.kick_user_id<>?''', (row['id'],item['confirmation']['kick_user_id'])).fetchone()[0]
        item['can_reroll'] = remaining_candidates > 0
    return item


def latest_state(draw_id: int | None = None):
    with db_conn() as db:
        maybe_expire_confirmation(db, draw_id)
        if draw_id is None:
            row = db.execute('SELECT * FROM draws ORDER BY id DESC LIMIT 1').fetchone()
        else:
            row = db.execute('SELECT * FROM draws WHERE id=?', (draw_id,)).fetchone()
        if not row:
            return {'draw': None, 'entries': [], 'recent': [], 'timestamp': int(time.time())}
        entries = [dict(r) for r in db.execute(
            'SELECT kick_user_id,username,entered_at FROM entries WHERE draw_id=? ORDER BY entered_at,username', (row['id'],))]
        return {'draw': read_draw(db, row), 'entries': entries, 'recent': entries[-14:][::-1],
                'timestamp': int(time.time())}


def delete_draw_cascade(db, draw_id: int):
    db.execute('DELETE FROM entries WHERE draw_id=?', (draw_id,))
    db.execute('DELETE FROM winners WHERE draw_id=?', (draw_id,))
    db.execute('DELETE FROM roll_runs WHERE draw_id=?', (draw_id,))
    db.execute('DELETE FROM winner_checks WHERE draw_id=?', (draw_id,))
    db.execute('DELETE FROM elimination_steps WHERE draw_id=?', (draw_id,))
    db.execute('DELETE FROM winner_attempts WHERE draw_id=?', (draw_id,))
    db.execute('DELETE FROM draws WHERE id=?', (draw_id,))


# ---------------- Auth / pages ----------------
@app.get('/')
def home(request: Request):
    if not is_admin(request):
        return RedirectResponse('/login', status_code=303)
    return FileResponse(BASE / 'static' / 'index.html', headers={'Cache-Control': 'no-store'})


@app.get('/login')
def login_page(request: Request):
    if is_admin(request):
        return RedirectResponse('/', status_code=303)
    return FileResponse(BASE / 'static' / 'login.html', headers={'Cache-Control': 'no-store'})


@app.post('/api/login')
def login(request: Request, body: LoginBody):
    ip = request.client.host if request.client else 'unknown'
    now = time.time()
    with LOCK:
        attempts = [t for t in LOGIN_TRIES.get(ip, []) if now - t < 300]
        if len(attempts) >= 12:
            raise HTTPException(429, 'Слишком много попыток. Повтори через 5 минут.')
        if not hmac.compare_digest(body.password.encode(), ADMIN_PASSWORD.encode()):
            attempts.append(now)
            LOGIN_TRIES[ip] = attempts
            raise HTTPException(401, 'Неверный пароль')
        LOGIN_TRIES.pop(ip, None)
    resp = JSONResponse({'ok': True})
    resp.set_cookie(COOKIE_NAME, session_token(), max_age=SESSION_TTL, httponly=True,
                    secure=COOKIE_SECURE, samesite='lax', path='/')
    return resp


@app.post('/api/logout')
def logout(request: Request):
    require_write(request)
    resp = JSONResponse({'ok': True})
    resp.delete_cookie(COOKIE_NAME, path='/')
    return resp


@app.get('/overlay')
def overlay_page(token: str):
    if not hmac.compare_digest(token, OVERLAY_TOKEN):
        raise HTTPException(403)
    return FileResponse(BASE / 'static' / 'overlay.html')


@app.get('/api/overlay-state')
def overlay_state(token: str):
    if not hmac.compare_digest(token, OVERLAY_TOKEN):
        raise HTTPException(403)
    d = latest_state()
    return {'draw': d['draw'], 'recent': d['recent'], 'timestamp': d['timestamp']}


# ---------------- App API ----------------
@app.get('/api/state')
def state(request: Request, draw_id: int | None = None):
    require_admin(request)
    return latest_state(draw_id)


@app.get('/api/dashboard')
def dashboard(request: Request, selected_id: int | None = None):
    require_admin(request)
    current = latest_state()
    selected = (current if current['draw'] and current['draw']['id'] == selected_id
                else latest_state(selected_id)) if selected_id else None
    return {'current': current, 'selected': selected}


@app.get('/api/draws')
def list_draws(request: Request, mode: Literal['plus', 'code'] | None = None):
    require_admin(request)
    with db_conn() as db:
        maybe_expire_confirmation(db)
        if mode:
            rows = db.execute('SELECT * FROM draws WHERE mode=? ORDER BY id DESC LIMIT 120', (mode,)).fetchall()
        else:
            rows = db.execute('SELECT * FROM draws ORDER BY id DESC LIMIT 120').fetchall()
        return {'draws': [read_draw(db, row) for row in rows]}


@app.post('/api/start')
async def start_draw(request: Request, body: StartBody):
    require_write(request)
    keyword = body.keyword.strip().casefold()
    if body.mode == 'code' and not keyword:
        raise HTTPException(400, 'Укажи кодовое слово')
    with db_conn() as db:
        db.execute("UPDATE draws SET status='closed',closed_at=? WHERE status='open'", (int(time.time()),))
        cur = db.execute('INSERT INTO draws(title,mode,keyword,winner_count,created_at) VALUES(?,?,?,?,?)',
                         (body.title.strip(), body.mode, keyword or None, body.winner_count, int(time.time())))
        draw_id = cur.lastrowid
    notice = await auto_post_chat(f"🐻 Розыгрыш #{draw_id} запущен! Пишите "
                                  f"{'+' if body.mode=='plus' else keyword} в чат. Один участник = один шанс.")
    return {'state': latest_state(draw_id), 'notice': notice}


@app.post('/api/close')
async def close_draw(request: Request):
    require_write(request)
    with db_conn() as db:
        draw = db.execute("SELECT * FROM draws WHERE status='open' ORDER BY id DESC LIMIT 1").fetchone()
        if not draw:
            raise HTTPException(409, 'Нет открытого сбора')
        db.execute("UPDATE draws SET status='closed', closed_at=? WHERE id=?", (int(time.time()), draw['id']))
        draw_id = draw['id']
    count = latest_state(draw_id)['draw']['count']
    notice = await auto_post_chat(f'🐻 Сбор #{draw_id} закрыт! Участников: {count}. Скоро ролл!')
    return {'state': latest_state(draw_id), 'notice': notice}


@app.post('/api/roll')
async def roll_draw(request: Request, body: RollBody = RollBody()):
    require_write(request)
    with db_conn() as db:
        draw = db.execute('SELECT * FROM draws WHERE id=?', (body.draw_id,)).fetchone() if body.draw_id is not None else db.execute('SELECT * FROM draws ORDER BY id DESC LIMIT 1').fetchone()
        if not draw or draw['status'] != 'closed':
            raise HTTPException(409, 'Сначала закрой сбор. Этот ролл уже запущен или завершён')
        participants = [dict(row) for row in db.execute(
            'SELECT kick_user_id,username FROM entries WHERE draw_id=? ORDER BY kick_user_id', (draw['id'],))]
        if not participants:
            raise HTTPException(400, 'Участников нет')
        draw_id = draw['id']
        now = int(time.time())
        if body.wheel_mode == 'elimination':
            if db.execute("UPDATE draws SET status='eliminating' WHERE id=? AND status='closed'", (draw_id,)).rowcount != 1:
                raise HTTPException(409, 'Режим выбывания уже запущен')
            db.execute('INSERT INTO roll_runs(draw_id,wheel_mode,duration,selection_json,eliminated_json,created_at) '
                       'VALUES(?,?,?,?,?,?)', (draw_id, 'elimination', body.duration, '[]', '[]', now))
            # Single entrant or requested N winners >= entrants: nothing to eliminate.
            finished = False
            if len(participants) <= draw['winner_count']:
                temp = dict(draw)
                temp['count'] = len(participants)
                finished = finalize_elimination(db, draw_id, temp, participants)
            animation = {'mode': 'elimination', 'duration': body.duration, 'finished': finished}
        else:
            rng = secrets.SystemRandom()
            winners = rng.sample(participants, min(draw['winner_count'], len(participants)))
            win_ids = {p['kick_user_id'] for p in winners}
            eliminated = [p for p in participants if p['kick_user_id'] not in win_ids]
            rng.shuffle(eliminated)
            if db.execute("UPDATE draws SET status='rolled', rolled_at=? WHERE id=? AND status='closed'", (now, draw_id)).rowcount != 1:
                raise HTTPException(409, 'Ролл уже запущен')
            for pos, p in enumerate(winners, 1):
                db.execute('INSERT INTO winners(draw_id,position,kick_user_id,username) VALUES(?,?,?,?)',
                           (draw_id, pos, p['kick_user_id'], p['username']))
            db.execute('INSERT INTO roll_runs(draw_id,wheel_mode,duration,selection_json,eliminated_json,created_at) '
                       'VALUES(?,?,?,?,?,?)', (draw_id, 'classic', body.duration,
                        json.dumps([p['username'] for p in winners], ensure_ascii=False),
                        json.dumps([p['username'] for p in eliminated], ensure_ascii=False), now))
            animation = {'mode': 'classic', 'duration': body.duration,
                         'winners': [p['username'] for p in winners],
                         'participants': [p['username'] for p in participants]}
    # Confirmation timer starts only once an animation is finished on the client.
    return {'state': latest_state(draw_id), 'animation': animation}


@app.post('/api/draws/{draw_id}/elimination/step/start')
def start_elimination_step(request: Request, draw_id: int):
    """One click = exactly one selected loser. A pending step can be resumed safely."""
    require_write(request)
    with db_conn() as db:
        draw = db.execute('SELECT * FROM draws WHERE id=?', (draw_id,)).fetchone()
        if not draw or draw['status'] != 'eliminating':
            raise HTTPException(409, 'Сбор не находится в режиме выбывания')
        run = db.execute('SELECT wheel_mode,duration FROM roll_runs WHERE draw_id=?', (draw_id,)).fetchone()
        if not run or run['wheel_mode'] != 'elimination':
            raise HTTPException(409, 'Режим выбывания не запущен')
        pool = remaining_entries(db, draw_id)
        pending = db.execute("SELECT * FROM elimination_steps WHERE draw_id=? AND state='spinning'", (draw_id,)).fetchone()
        if pending:
            return {'step_no': pending['step_no'], 'selected': pending['username'],
                    'participants': [p['username'] for p in pool], 'duration': run['duration'], 'resumed': True}
        if len(pool) <= draw['winner_count']:
            raise HTTPException(409, 'Все необходимые выбывания уже проведены')
        loser = secrets.choice(pool)
        number = 1 + db.execute('SELECT COUNT(*) FROM elimination_steps WHERE draw_id=?', (draw_id,)).fetchone()[0]
        db.execute('INSERT INTO elimination_steps(draw_id,step_no,kick_user_id,username,state,created_at) '
                   'VALUES(?,?,?,?,?,?)',
                   (draw_id, number, loser['kick_user_id'], loser['username'], 'spinning', int(time.time())))
    return {'step_no': number, 'selected': loser['username'],
            'participants': [p['username'] for p in pool], 'duration': run['duration'], 'resumed': False}


class StepCompleteBody(BaseModel):
    step_no: int = Field(ge=1)


@app.post('/api/draws/{draw_id}/elimination/step/complete')
def complete_elimination_step(request: Request, draw_id: int, body: StepCompleteBody):
    require_write(request)
    with db_conn() as db:
        draw = db.execute('SELECT * FROM draws WHERE id=?', (draw_id,)).fetchone()
        if not draw:
            raise HTTPException(404, 'Розыгрыш не найден')
        row = db.execute('SELECT * FROM elimination_steps WHERE draw_id=? AND step_no=?',
                         (draw_id, body.step_no)).fetchone()
        if not row:
            raise HTTPException(404, 'Шаг выбывания не найден')
        if row['state'] == 'spinning':
            if draw['status'] != 'eliminating':
                raise HTTPException(409, 'Ролл уже завершён')
            db.execute("UPDATE elimination_steps SET state='completed',completed_at=? WHERE draw_id=? AND step_no=? AND state='spinning'",
                       (int(time.time()), draw_id, body.step_no))
            remaining = remaining_entries(db, draw_id)
            draw_data = dict(draw)
            draw_data['count'] = db.execute('SELECT COUNT(*) FROM entries WHERE draw_id=?', (draw_id,)).fetchone()[0]
            finalized = finalize_elimination(db, draw_id, draw_data, remaining)
        else:
            finalized = draw['status'] == 'rolled'
    # Return only after the spin has been acknowledged; refresh state contains updated wheel.
    return {'state': latest_state(draw_id), 'eliminated': row['username'],
            'step_no': body.step_no, 'finalized': finalized}


@app.post('/api/draws/{draw_id}/confirmation/start')
def start_winner_confirmation(request: Request, draw_id: int):
    """Idempotent countdown, including waiting-to-start rerolls."""
    require_write(request)
    with db_conn() as db:
        draw = db.execute('SELECT status FROM draws WHERE id=?', (draw_id,)).fetchone()
        if not draw:
            raise HTTPException(404, 'Розыгрыш не найден')
        if draw['status'] != 'rolled':
            raise HTTPException(409, 'Сначала проведи ролл')
        previous = db.execute('SELECT * FROM winner_checks WHERE draw_id=?', (draw_id,)).fetchone()
        if previous and previous['status'] != 'awaiting':
            return {'confirmation': read_confirmation(db, draw_id), 'already_started': True}
        winner = db.execute('SELECT kick_user_id,username FROM winners WHERE draw_id=? ORDER BY position LIMIT 1',
                            (draw_id,)).fetchone()
        if not winner:
            raise HTTPException(409, 'Победитель не определён')
        now = int(time.time())
        timeout = current_reply_timeout(db)
        if previous:
            db.execute("UPDATE winner_checks SET status='pending',started_at=?,expires_at=?,confirmed_at=NULL WHERE draw_id=? AND status='awaiting'",
                       (now, now + timeout, draw_id))
            db.execute("UPDATE winner_attempts SET status='pending',started_at=?,expires_at=? "
                       "WHERE draw_id=? AND status='awaiting'", (now, now + timeout, draw_id))
        else:
            db.execute('INSERT INTO winner_checks(draw_id,kick_user_id,username,status,started_at,expires_at,confirmed_at) '
                       'VALUES(?,?,?,?,?,?,NULL)',
                       (draw_id, winner['kick_user_id'], winner['username'], 'pending', now, now + timeout))
            db.execute('INSERT INTO winner_attempts(draw_id,attempt_no,kick_user_id,username,status,kind,selected_at,started_at,expires_at) '
                       'VALUES(?,?,?,?,?,?,?,?,?)',
                       (draw_id, 1, winner['kick_user_id'], winner['username'], 'pending', 'initial', now, now, now + timeout))
        return {'confirmation': read_confirmation(db, draw_id), 'already_started': False}


@app.post('/api/draws/{draw_id}/reroll')
async def reroll_draw(request: Request, draw_id: int):
    require_write(request)
    with db_conn() as db:
        maybe_expire_confirmation(db, draw_id)
        draw = db.execute('SELECT * FROM draws WHERE id=?', (draw_id,)).fetchone()
        if not draw or draw['status'] != 'rolled':
            raise HTTPException(409, 'Розыгрыш ещё не завершён')
        check = db.execute('SELECT * FROM winner_checks WHERE draw_id=?', (draw_id,)).fetchone()
        if not check or check['status'] != 'expired':
            raise HTTPException(409, 'Рерол возможен только после истечения таймера')
        # Backfill old v3.3.2 draw attempts on demand, preserving original history.
        old = db.execute('SELECT 1 FROM winner_attempts WHERE draw_id=?', (draw_id,)).fetchone()
        if not old:
            db.execute('INSERT INTO winner_attempts(draw_id,attempt_no,kick_user_id,username,status,kind,selected_at,started_at,expires_at,confirmed_at) '
                       'VALUES(?,?,?,?,?,?,?,?,?,?)',
                       (draw_id,1,check['kick_user_id'],check['username'],'expired','initial',
                        check['started_at'],check['started_at'],check['expires_at'],check['confirmed_at']))
        previous = [dict(r) for r in db.execute('SELECT kick_user_id FROM winner_attempts WHERE draw_id=?', (draw_id,))]
        banned = {r['kick_user_id'] for r in previous}
        other_winners = db.execute('SELECT kick_user_id FROM winners WHERE draw_id=? AND position>1', (draw_id,))
        banned.update(r['kick_user_id'] for r in other_winners)
        candidates = [dict(r) for r in db.execute(
            'SELECT kick_user_id,username FROM entries WHERE draw_id=? ORDER BY kick_user_id', (draw_id,))
            if r['kick_user_id'] not in banned]
        if not candidates:
            raise HTTPException(409, 'Кандидаты закончились: больше некого выбирать')
        new_winner = secrets.choice(candidates)
        db.execute('UPDATE winners SET kick_user_id=?,username=? WHERE draw_id=? AND position=1',
                   (new_winner['kick_user_id'],new_winner['username'],draw_id))
        db.execute("UPDATE winner_checks SET kick_user_id=?,username=?,status='awaiting',started_at=0,expires_at=0,confirmed_at=NULL WHERE draw_id=?",
                   (new_winner['kick_user_id'],new_winner['username'],draw_id))
        number = 1 + db.execute('SELECT COUNT(*) FROM winner_attempts WHERE draw_id=?', (draw_id,)).fetchone()[0]
        db.execute('INSERT INTO winner_attempts(draw_id,attempt_no,kick_user_id,username,status,kind,selected_at) '
                   'VALUES(?,?,?,?,?,?,?)',
                   (draw_id,number,new_winner['kick_user_id'],new_winner['username'],'awaiting','reroll',int(time.time())))
        new_winners = [r['username'] for r in db.execute(
            'SELECT username FROM winners WHERE draw_id=? ORDER BY position', (draw_id,))]
        db.execute('UPDATE roll_runs SET selection_json=? WHERE draw_id=?',
                   (json.dumps(new_winners,ensure_ascii=False),draw_id))
        run = db.execute('SELECT duration FROM roll_runs WHERE draw_id=?', (draw_id,)).fetchone()
        duration = min(22, int(run['duration']) if run else 12)
    announcement = await auto_post_chat('🐻 Победитель не ответил вовремя. Проводим рерол!')
    return {'animation': {'mode':'reroll','duration': duration,
                          'participants':[r['username'] for r in candidates],
                          'winners':[new_winner['username']]},
            'state': latest_state(draw_id), 'notice': announcement}


@app.post('/api/draws/{draw_id}/delete')
def delete_draw(request: Request, draw_id: int):
    require_write(request)
    with db_conn() as db:
        row = db.execute('SELECT id,title FROM draws WHERE id=?', (draw_id,)).fetchone()
        if not row:
            raise HTTPException(404, 'Розыгрыш не найден')
        delete_draw_cascade(db, draw_id)
        title = row['title']
    return {'ok': True, 'deleted_id': draw_id, 'title': title}


# ---------------- Incoming messages ----------------
def record_message(username: str, uid: str, content: str, mid: str | None = None):
    username = username.strip()[:50]
    uid = str(uid).strip()
    if not uid or not username or not content:
        return {'entry_accepted': False, 'winner_confirmed': False}
    now = int(time.time())
    with db_conn() as db:
        if mid:
            try:
                db.execute('INSERT INTO webhook_seen(event_id,created_at) VALUES(?,?)', (mid, now))
            except sqlite3.IntegrityError:
                return {'entry_accepted': False, 'winner_confirmed': False}

        maybe_expire_confirmation(db)
        confirmed = False
        pending = db.execute("SELECT * FROM winner_checks WHERE status='pending' ORDER BY started_at DESC LIMIT 1").fetchone()
        if pending and pending['kick_user_id'] == uid and pending['expires_at'] >= now:
            db.execute("UPDATE winner_checks SET status='confirmed', confirmed_at=? WHERE draw_id=? AND status='pending'",
                       (now, pending['draw_id']))
            db.execute("UPDATE winner_attempts SET status='confirmed', confirmed_at=? "
                       "WHERE draw_id=? AND status='pending' AND kick_user_id=?",
                       (now, pending['draw_id'], uid))
            confirmed = True

        draw = db.execute("SELECT * FROM draws WHERE status='open' ORDER BY id DESC LIMIT 1").fetchone()
        accepted = False
        if draw:
            content = content.strip()
            valid = content == '+' if draw['mode'] == 'plus' else content.casefold() == draw['keyword']
            if valid:
                db.execute('INSERT OR IGNORE INTO entries(draw_id,kick_user_id,username,entered_at) VALUES(?,?,?,?)',
                           (draw['id'], uid, username, now))
                accepted = bool(db.execute('SELECT changes()').fetchone()[0])

        return {'entry_accepted': accepted, 'winner_confirmed': confirmed}


@app.post('/api/test-message')
def test_message(request: Request, body: TestMessage):
    require_write(request)
    username = body.username.strip()
    result = record_message(username, 'test:' + username.casefold(), body.text)
    return {**result, 'state': latest_state()}


# ---------------- Kick webhook ----------------
async def verified_kick_signature(request: Request, raw_body: bytes) -> bool:
    event_id = request.headers.get('Kick-Event-Message-Id', '')
    timestamp = request.headers.get('Kick-Event-Message-Timestamp', '')
    signature = request.headers.get('Kick-Event-Signature', '')
    if not all((event_id, timestamp, signature)):
        return False
    try:
        sent = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
        if abs((datetime.now(timezone.utc) - sent).total_seconds()) > 300:
            return False
        signed = event_id.encode() + b'.' + timestamp.encode() + b'.' + raw_body
        now = time.monotonic()
        if not KEY_CACHE['pem'] or now >= KEY_CACHE['until']:
            async with httpx.AsyncClient(timeout=10) as client:
                res = await client.get(KICK_PUBLIC_KEY_URL)
                res.raise_for_status()
                payload = res.json()
                KEY_CACHE['pem'] = payload['data']['public_key'].encode('utf-8')
                KEY_CACHE['until'] = now + 900
        key = serialization.load_pem_public_key(KEY_CACHE['pem'])
        key.verify(base64.b64decode(signature, validate=True), signed,
                   padding.PKCS1v15(), hashes.SHA256())
        return True
    except (InvalidSignature, ValueError, TypeError, KeyError, httpx.HTTPError):
        return False
    except Exception:
        log.exception('Unexpected Kick signature validation error')
        return False


@app.post('/kick/webhook')
async def kick_webhook(request: Request):
    raw = await request.body()
    if len(raw) > 128_000 or not await verified_kick_signature(request, raw):
        raise HTTPException(401, 'Неверная подпись Kick')
    if request.headers.get('Kick-Event-Type') != 'chat.message.sent':
        return {'ok': True, 'ignored': True}
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(400, 'Bad event JSON')
    sender = data.get('sender') or {}
    broadcaster = data.get('broadcaster') or {}
    if BROADCASTER_ID and str(broadcaster.get('user_id')) != BROADCASTER_ID:
        return {'ok': True, 'ignored': 'other channel'}
    result = record_message(str(sender.get('username') or ''), str(sender.get('user_id') or ''),
                            str(data.get('content') or ''), request.headers.get('Kick-Event-Message-Id'))
    chatbot.incoming(request.headers.get('Kick-Event-Message-Id'), sender,
                     str(data.get('content') or ''), data.get('message_id'))
    return {'ok': True, **result}


# ---------------- OAuth / settings / chat ----------------
def oauth_status():
    with db_conn() as db:
        row = db.execute('SELECT expires_at,scope FROM kick_oauth WHERE id=1').fetchone()
        enabled = api_setting(db, 'chat_auto_post') == '1'
        timeout = current_reply_timeout(db)
        sender_username = api_setting(db, 'kick_sender_username', '')
    return {'sender_username': sender_username, 'connected': bool(row) or bool(KICK_USER_TOKEN), 'auto_post': enabled,
            'configured': bool(KICK_CLIENT_ID and KICK_CLIENT_SECRET),
            'scope': row['scope'] if row else '',
            'expires_at': row['expires_at'] if row else None,
            'channel': os.getenv('KICK_CHANNEL_SLUG', ''), 'broadcaster_id': BROADCASTER_ID,
            'winner_reply_timeout': timeout}


@app.get('/api/health')
def health(request: Request):
    require_admin(request)
    return {'ok': True, 'webhook': '/kick/webhook', **oauth_status()}


@app.post('/api/settings')
def change_settings(request: Request, body: SettingBody):
    require_write(request)
    with db_conn() as db:
        if body.chat_auto_post is not None:
            upsert_setting(db, 'chat_auto_post', '1' if body.chat_auto_post else '0')
        if body.winner_reply_timeout is not None:
            upsert_setting(db, 'winner_reply_timeout', str(body.winner_reply_timeout))
    return oauth_status()


@app.get('/api/kick/connect')
def kick_connect(request: Request):
    require_admin(request)
    if not (KICK_CLIENT_ID and KICK_CLIENT_SECRET):
        raise HTTPException(409, 'Добавь KICK_CLIENT_ID и KICK_CLIENT_SECRET в .env')
    verifier = secrets.token_urlsafe(60)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
    state = secrets.token_urlsafe(32)
    with db_conn() as db:
        db.execute('DELETE FROM oauth_pending WHERE created_at<?', (int(time.time()) - 900,))
        db.execute('INSERT INTO oauth_pending(state,verifier,created_at) VALUES(?,?,?)',
                   (state, verifier, int(time.time())))
    params = {'response_type': 'code', 'client_id': KICK_CLIENT_ID, 'redirect_uri': OAUTH_REDIRECT,
              'scope': 'chat:write user:read', 'state': state,
              'code_challenge': challenge, 'code_challenge_method': 'S256'}
    return {'url': 'https://id.kick.com/oauth/authorize?' + urlencode(params)}


@app.get('/kick/oauth/callback')
async def kick_oauth_callback(code: str = '', state: str = '', error: str = ''):
    if error:
        return HTMLResponse('<h2>Kick отклонил авторизацию. Вернись в панель.</h2>', status_code=400)
    with db_conn() as db:
        rec = db.execute('SELECT * FROM oauth_pending WHERE state=?', (state,)).fetchone()
        if not rec or int(time.time()) - rec['created_at'] > 900:
            raise HTTPException(400, 'OAuth state истёк либо недействителен')
        db.execute('DELETE FROM oauth_pending WHERE state=?', (state,))
        verifier = rec['verifier']
    if not code:
        raise HTTPException(400, 'Kick не вернул OAuth code')
    async with httpx.AsyncClient(timeout=20) as client:
        res = await client.post('https://id.kick.com/oauth/token', data={
            'grant_type': 'authorization_code', 'client_id': KICK_CLIENT_ID,
            'client_secret': KICK_CLIENT_SECRET, 'redirect_uri': OAUTH_REDIRECT,
            'code_verifier': verifier, 'code': code})
    if res.status_code != 200:
        log.warning('Kick OAuth exchange failure HTTP %s', res.status_code)
        raise HTTPException(502, 'Kick не подтвердил авторизацию')
    token = res.json()
    if not token.get('access_token'):
        raise HTTPException(502, 'Kick не вернул access token')
    with db_conn() as db:
        db.execute('INSERT INTO kick_oauth(id,access_token,refresh_token,expires_at,scope,updated_at) '
                   'VALUES(1,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET '
                   'access_token=excluded.access_token, refresh_token=excluded.refresh_token, '
                   'expires_at=excluded.expires_at,scope=excluded.scope,updated_at=excluded.updated_at',
                   (token['access_token'], token.get('refresh_token', ''),
                    int(time.time()) + int(token.get('expires_in') or 3600),
                    token.get('scope', ''), int(time.time())))
    # Display the real sender identity, so nobody accidentally connects the streamer's account.
    try:
        async with httpx.AsyncClient(timeout=12) as client:
            who = await client.get('https://api.kick.com/public/v1/users',
                                   headers={'Authorization': 'Bearer ' + token['access_token']})
            who.raise_for_status()
            info = who.json().get('data') or []
            user = info[0] if isinstance(info, list) and info else (info if isinstance(info, dict) else {})
            nickname = str(user.get('name') or user.get('username') or '').strip()[:70]
            if nickname:
                with db_conn() as db:
                    upsert_setting(db, 'kick_sender_username', nickname)
                    if user.get('user_id'):
                        upsert_setting(db, 'kick_sender_id', str(user['user_id']))
    except Exception:
        log.warning('Kick OAuth connected, but sender username could not be loaded')
    return RedirectResponse('/?kick_connected=1', status_code=303)


TOKEN_REFRESH_LOCK = asyncio.Lock()


async def user_access_token():
    async with TOKEN_REFRESH_LOCK:
        return await refreshed_user_access_token()


async def refreshed_user_access_token():
    with db_conn() as db:
        row = db.execute('SELECT * FROM kick_oauth WHERE id=1').fetchone()
    if not row:
        return KICK_USER_TOKEN or None
    if row['expires_at'] and row['expires_at'] > time.time() + 90:
        return row['access_token']
    if not row['refresh_token']:
        raise RuntimeError('Токен Kick истёк; подключи Kick снова в настройках')
    async with httpx.AsyncClient(timeout=20) as client:
        res = await client.post('https://id.kick.com/oauth/token', data={
            'grant_type': 'refresh_token', 'client_id': KICK_CLIENT_ID,
            'client_secret': KICK_CLIENT_SECRET, 'refresh_token': row['refresh_token']})
    if res.status_code != 200:
        raise RuntimeError('Не удалось обновить OAuth токен; переподключи Kick')
    token = res.json()
    if not token.get('access_token'):
        raise RuntimeError('Kick не вернул новый токен')
    with db_conn() as db:
        db.execute('UPDATE kick_oauth SET access_token=?,refresh_token=?,expires_at=?,updated_at=? WHERE id=1',
                   (token['access_token'], token.get('refresh_token') or row['refresh_token'],
                    int(time.time()) + int(token.get('expires_in') or 3600), int(time.time())))
    return token['access_token']


# Manual one-message smoke test. Does not change the collection channel or automatic notices.
class KickChatTestBody(BaseModel):
    channel_slug: str = Field(min_length=3, max_length=65, pattern=r'^[a-zA-Z0-9_-]+$')


TEST_CHAT_LOCK = threading.Lock()
LAST_KICK_TEST_AT = 0.0


@app.post('/api/kick/test-send')
async def test_kick_chat_send(request: Request, body: KickChatTestBody):
    require_write(request)
    global LAST_KICK_TEST_AT
    if not KICK_CLIENT_ID or not KICK_CLIENT_SECRET:
        raise HTTPException(409, 'Не настроены Kick Client ID/Secret')
    with TEST_CHAT_LOCK:
        now = time.monotonic()
        if now - LAST_KICK_TEST_AT < 30:
            raise HTTPException(429, 'Повторный тест можно отправить через 30 секунд')
        LAST_KICK_TEST_AT = now

    # A user access token identifies whose name the chat message will be sent under.
    try:
        user_token = await user_access_token()
        if not user_token:
            raise HTTPException(409, 'Сначала подключи аккаунт flyzzik через Kick OAuth')
        async with httpx.AsyncClient(timeout=16) as client:
            token_res = await client.post('https://id.kick.com/oauth/token', data={
                'grant_type': 'client_credentials',
                'client_id': KICK_CLIENT_ID, 'client_secret': KICK_CLIENT_SECRET})
            token_res.raise_for_status()
            app_token = token_res.json().get('access_token')
            if not app_token:
                raise HTTPException(502, 'Kick не выдал токен приложения')
            channel_res = await client.get('https://api.kick.com/public/v1/channels',
                                           headers={'Authorization': 'Bearer ' + app_token},
                                           params={'slug': body.channel_slug})
            channel_res.raise_for_status()
            channels = channel_res.json().get('data') or []
            if isinstance(channels, dict):
                channels = [channels]
            channel = next((x for x in channels if str(x.get('slug', '')).casefold() == body.channel_slug.casefold()), None)
            if not channel:
                raise HTTPException(404, 'Kick не нашёл указанный канал')
            target_id = channel.get('broadcaster_user_id')
            if not str(target_id).isdigit():
                raise HTTPException(502, 'Kick не вернул broadcaster_user_id')
            rsp = await client.post('https://api.kick.com/public/v1/chat',
                                    headers={'Authorization': 'Bearer ' + user_token},
                                    json={'type': 'user', 'broadcaster_user_id': int(target_id),
                                          'content': '🐻 BERLOGA Roll Studio: тестовое сообщение через официальный Kick API.'})
        if rsp.status_code >= 400:
            raise HTTPException(502, f'Kick отклонил отправку: HTTP {rsp.status_code}. Проверь авторизацию и права канала.')
        result = rsp.json().get('data') or {}
        if result.get('is_sent') is not True:
            raise HTTPException(502, 'Kick не подтвердил отправку сообщения')
        return {'sent': True, 'channel': body.channel_slug, 'broadcaster_user_id': int(target_id)}
    except HTTPException:
        raise
    except httpx.HTTPError as exc:
        log.warning('Kick chat test HTTP/network failure: %s', type(exc).__name__)
        raise HTTPException(502, 'Сетевая ошибка подключения к Kick API')


@asynccontextmanager
async def chat_http_client():
    existing = getattr(app.state, 'kick_http', None)
    if existing is not None and not existing.is_closed:
        yield existing
    else:
        async with httpx.AsyncClient(timeout=12) as client:
            yield client


async def send_kick_chat(message: str) -> bool:
    token = await user_access_token()
    if not token:
        raise RuntimeError('Подключи Kick через OAuth с правом chat:write')
    if not BROADCASTER_ID.isdecimal():
        raise RuntimeError('Укажи KICK_BROADCASTER_ID')
    async with chat_http_client() as client:
        response = await client.post('https://api.kick.com/public/v1/chat',
                                     headers={'Authorization': 'Bearer ' + token},
                                     json={'type': 'user', 'broadcaster_user_id': int(BROADCASTER_ID),
                                           'content': message[:480]})
    if response.status_code == 429:
        try:
            retry_after = float(response.headers.get('Retry-After', '30'))
        except ValueError:
            try:
                from email.utils import parsedate_to_datetime
                retry_after = parsedate_to_datetime(response.headers['Retry-After']).timestamp() - time.time()
            except (ValueError, KeyError, TypeError, OverflowError):
                retry_after = 30
        raise KickRateLimit(retry_after)
    if response.status_code >= 400:
        log.warning('Kick chat post failed with HTTP %s', response.status_code)
        raise RuntimeError(f'Kick отклонил сообщение (HTTP {response.status_code}). Проверь chat:write.')
    data = response.json().get('data', {})
    if data.get('is_sent') is True:
        chatbot.remember_outgoing(data.get('message_id'))
    return data.get('is_sent') is True


from kick_automation import ChatAutomation, KickRateLimit

STREAM_APP_TOKEN={'token':'','until':0.0}

async def kick_stream_status():
    if not KICK_CLIENT_ID or not KICK_CLIENT_SECRET or not BROADCASTER_ID:
        raise RuntimeError('Kick API not configured')
    async with chat_http_client() as client:
        for attempt in range(2):
            if time.monotonic()>=STREAM_APP_TOKEN['until']:
                res=await client.post('https://id.kick.com/oauth/token',data={'grant_type':'client_credentials','client_id':KICK_CLIENT_ID,'client_secret':KICK_CLIENT_SECRET})
                res.raise_for_status();data=res.json();token=data.get('access_token')
                if not isinstance(token,str) or not token:raise RuntimeError('No app token')
                STREAM_APP_TOKEN.update(token=token,until=time.monotonic()+max(1,float(data.get('expires_in',3600))-60))
            res=await client.get('https://api.kick.com/public/v1/channels',params={'broadcaster_user_id':BROADCASTER_ID},headers={'Authorization':'Bearer '+STREAM_APP_TOKEN['token']})
            if res.status_code==401 and not attempt:
                STREAM_APP_TOKEN['until']=0;continue
            res.raise_for_status();rows=res.json().get('data')
            if not isinstance(rows,list):raise RuntimeError('Invalid channel response')
            channel=next((x for x in rows if str(x.get('broadcaster_user_id'))==BROADCASTER_ID),None)
            stream=channel.get('stream') if channel else None
            if not isinstance(stream,dict) or type(stream.get('is_live')) is not bool:raise RuntimeError('Missing stream status')
            return {'is_live':stream['is_live'],'session_id':stream.get('start_time','')}
    raise RuntimeError('Kick stream status unavailable')

chatbot = ChatAutomation(db_conn, send_kick_chat, require_admin, require_write, kick_stream_status)
app.include_router(chatbot.router)


async def auto_post_chat(message: str):
    with db_conn() as db:
        enabled = api_setting(db, 'chat_auto_post') == '1'
    if not enabled:
        return {'status': 'disabled', 'message': 'Автоанонсы выключены'}
    try:
        if await send_kick_chat(message):
            return {'status': 'sent', 'message': 'Сообщение отправлено в Kick'}
        return {'status': 'error', 'message': 'Kick не подтвердил отправку'}
    except Exception as exc:
        log.warning('Kick auto-post not delivered: %s', exc)
        return {'status': 'error', 'message': str(exc)}


@app.post('/api/announce')
async def announce(request: Request):
    require_write(request)
    d = latest_state()['draw']
    if not d:
        raise HTTPException(400, 'Нет розыгрыша')
    if d['status'] == 'open':
        msg = f"🐻 Сбор #{d['id']} открыт! Пиши {'+' if d['mode']=='plus' else d['keyword']} в чат!"
    elif d['status'] == 'rolled':
        msg = '🏆 Победители: ' + ', '.join(w['username'] for w in d['winners'])
    else:
        msg = f"🐻 Сбор #{d['id']} закрыт, участников: {d['count']}."
    try:
        sent = await send_kick_chat(msg)
        return {'sent': sent, 'message': msg}
    except Exception as exc:
        raise HTTPException(502, str(exc))


# Public local wheel and authenticated snapshot publishing.
from shared_wheels import SharedWheels
shared_wheels=SharedWheels(db_conn,require_admin,require_write,is_admin)
shared_wheels.register(app,lambda:FileResponse(BASE/'static/wheel.html'))
