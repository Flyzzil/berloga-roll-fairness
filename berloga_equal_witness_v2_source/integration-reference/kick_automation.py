"""Durable Kick chat commands and timed messages for BERLOGA."""
import asyncio
import contextlib
import logging
import math
import time
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, model_validator

log = logging.getLogger('berloga.chat')
SEND_SPACING = 1.0


class KickRateLimit(RuntimeError):
    def __init__(self, retry_after=30):
        self.retry_after = max(1, retry_after) if math.isfinite(retry_after) else 30
        super().__init__('Kick временно ограничил отправку. Бот дождётся разрешённого времени.')


class Command(BaseModel):
    trigger: str = Field(pattern=r'^![a-zA-Z0-9_]{1,30}$')
    message: str = Field(max_length=480)
    cooldown: int = Field(default=3, ge=1, le=3600)
    enabled: bool = True

    @model_validator(mode='after')
    def valid_message(self):
        self.trigger = self.trigger.lower()
        self.message = self.message.strip()
        if self.enabled and not self.message:
            raise ValueError('Для включённой команды нужен текст ответа')
        if len(self.message.encode('utf-8')) > 2048:
            raise ValueError('Сообщение превышает 2048 байт')
        return self


class Timer(BaseModel):
    id: int | None = Field(default=None, ge=1)
    title: str = Field(min_length=1, max_length=70)
    message: str = Field(min_length=1, max_length=480)
    interval_seconds: int = Field(default=300, ge=60, le=86400)
    min_messages: int = Field(default=1, ge=0, le=1000)
    enabled: bool = True
    live_only: bool = True

    @model_validator(mode='after')
    def valid_message(self):
        self.title = self.title.strip()
        self.message = self.message.strip()
        if not self.title or not self.message or len(self.message.encode('utf-8')) > 2048:
            raise ValueError('Нужны название и текст до 2048 байт')
        return self


class Config(BaseModel):
    enabled: bool
    commands: list[Command] = Field(max_length=40)
    timers: list[Timer] = Field(max_length=20)

    @model_validator(mode='after')
    def unique(self):
        names = [c.trigger for c in self.commands]
        ids = [t.id for t in self.timers if t.id is not None]
        if len(names) != len(set(names)) or len(ids) != len(set(ids)):
            raise ValueError('Команды и ID таймеров не должны повторяться')
        return self


class ChatAutomation:
    def __init__(self, db_conn, send, require_admin, require_write, live_status=None):
        self.db = db_conn
        self.send = send
        self.task = None
        self.live_task = None
        self.live_status = live_status
        self.loop = None
        self.wakeup = None
        self.router = APIRouter()

        @self.router.get('/api/chatbot')
        def get_config(request: Request):
            require_admin(request)
            return self.snapshot()

        @self.router.post('/api/chatbot')
        def save_config(request: Request, body: Config):
            require_write(request)
            return self.configure(body)

    @staticmethod
    def value(db, key, default='0'):
        row = db.execute('SELECT value FROM chat_runtime WHERE key=?', (key,)).fetchone()
        return row['value'] if row else default

    @staticmethod
    def put(db, key, value):
        db.execute('INSERT INTO chat_runtime(key,value) VALUES(?,?) ON CONFLICT(key) '
                   'DO UPDATE SET value=excluded.value', (key, str(value)))

    def initialize(self):
        with self.db() as db:
            db.executescript('''
              CREATE TABLE IF NOT EXISTS chat_runtime(key TEXT PRIMARY KEY, value TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS chat_commands(
                trigger TEXT PRIMARY KEY, message TEXT NOT NULL, cooldown INTEGER NOT NULL,
                enabled INTEGER NOT NULL, last_queued REAL NOT NULL DEFAULT 0);
              CREATE TABLE IF NOT EXISTS chat_timers(
                id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, message TEXT NOT NULL,
                interval_seconds INTEGER NOT NULL, min_messages INTEGER NOT NULL,
                enabled INTEGER NOT NULL, next_due REAL NOT NULL, last_activity INTEGER NOT NULL DEFAULT 0);
              CREATE TABLE IF NOT EXISTS chat_jobs(
                id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL UNIQUE,
                kind TEXT NOT NULL, ref TEXT NOT NULL, message TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued', created_at REAL NOT NULL,
                claimed_at REAL, finished_at REAL, error TEXT);
              CREATE INDEX IF NOT EXISTS chat_jobs_status ON chat_jobs(status,id);
              CREATE TABLE IF NOT EXISTS chat_events(id TEXT PRIMARY KEY, created_at REAL NOT NULL);
              CREATE INDEX IF NOT EXISTS chat_events_created_at ON chat_events(created_at);
              CREATE TABLE IF NOT EXISTS chat_outgoing(id TEXT PRIMARY KEY, created_at REAL NOT NULL);
              CREATE INDEX IF NOT EXISTS chat_outgoing_created ON chat_outgoing(created_at);
              CREATE TABLE IF NOT EXISTS chat_timer_modes(timer_id INTEGER PRIMARY KEY,live_only INTEGER NOT NULL DEFAULT 1);
            ''')
            if self.value(db, 'initialized') != '1':
                message = 'Наша Берлога в Telegram: https://t.me/bearsberlogachat'
                db.execute('INSERT OR IGNORE INTO chat_commands VALUES(?,?,?,?,0)', ('!tg', message, 3, 1))
                db.execute('INSERT OR IGNORE INTO chat_commands VALUES(?,?,?,?,0)', ('!whale', '', 3, 0))
                db.execute('INSERT INTO chat_timers(title,message,interval_seconds,min_messages,enabled,next_due) '
                           'VALUES(?,?,300,0,1,?)', ('Telegram', message, time.time() + 300))
                self.put(db, 'initialized', 1)
                self.put(db, 'enabled', 0)
            if self.value(db, 'fast_commands_v350') != '1':
                db.execute('UPDATE chat_commands SET cooldown=3 WHERE cooldown=30')
                self.put(db, 'fast_commands_v350', 1)
            db.execute('INSERT OR IGNORE INTO chat_timer_modes SELECT id,1 FROM chat_timers')
            # Never trust a LIVE observation from before a process restart.
            self.put(db,'stream_state','unknown');self.put(db,'stream_checked_at',0)

    def notify(self):
        if self.loop and self.wakeup and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self.wakeup.set)

    def remember_outgoing(self, message_id):
        if message_id:
            with self.db() as db:
                db.execute('INSERT OR IGNORE INTO chat_outgoing VALUES(?,?)', (str(message_id), time.time()))

    def snapshot(self):
        with self.db() as db:
            commands = [dict(r) for r in db.execute('SELECT trigger,message,cooldown,enabled FROM chat_commands ORDER BY trigger')]
            timers = [dict(r) for r in db.execute('SELECT t.id,title,message,interval_seconds,min_messages,enabled,next_due,COALESCE(m.live_only,1) live_only FROM chat_timers t LEFT JOIN chat_timer_modes m ON m.timer_id=t.id ORDER BY t.id')]
            logs = [dict(r) for r in db.execute('SELECT kind,ref,message,status,created_at,finished_at,error FROM chat_jobs ORDER BY id DESC LIMIT 30')]
            return {'enabled': self.value(db, 'enabled') == '1', 'commands': commands,
                    'timers': timers, 'logs': logs, 'server_time': time.time(),
                    'last_event_at': float(self.value(db, 'last_event_at')),
                    'blocked_until': float(self.value(db, 'blocked_until')),
                    'stream_state': self.value(db,'stream_state','unknown') if time.time()-float(self.value(db,'stream_checked_at'))<=90 else 'unknown',
                    'stream_checked_at':float(self.value(db,'stream_checked_at'))}

    def configure(self, config):
        now = time.time()
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            previous_enabled = self.value(db, 'enabled') == '1'
            old_timers = {r['id']: dict(r) for r in db.execute('SELECT * FROM chat_timers')}
            old_modes = {r['timer_id']: bool(r['live_only']) for r in db.execute('SELECT * FROM chat_timer_modes')}
            if any(t.id is not None and t.id not in old_timers for t in config.timers):
                raise HTTPException(409, 'Таймер уже удалён. Обнови настройки.')
            self.put(db, 'enabled', int(config.enabled))
            existing = {r['trigger']: r['last_queued'] for r in db.execute('SELECT trigger,last_queued FROM chat_commands')}
            db.execute('DELETE FROM chat_commands')
            for c in config.commands:
                db.execute('INSERT INTO chat_commands VALUES(?,?,?,?,?)',
                           (c.trigger, c.message, c.cooldown, int(c.enabled), existing.get(c.trigger, 0)))
            keep = []
            activity = int(self.value(db, 'activity'))
            for t in config.timers:
                old = old_timers.get(t.id)
                reset = not old or not previous_enabled or not old['enabled'] or old['interval_seconds'] != t.interval_seconds or old_modes.get(t.id,True)!=t.live_only
                due = now + t.interval_seconds if reset else old['next_due']
                consumed = activity if reset else old['last_activity']
                if old:
                    db.execute('UPDATE chat_timers SET title=?,message=?,interval_seconds=?,min_messages=?,enabled=?,next_due=?,last_activity=? WHERE id=?',
                               (t.title, t.message, t.interval_seconds, t.min_messages, int(t.enabled), due, consumed, t.id))
                    keep.append(t.id)
                else:
                    cursor = db.execute('INSERT INTO chat_timers(title,message,interval_seconds,min_messages,enabled,next_due,last_activity) VALUES(?,?,?,?,?,?,?)',
                                        (t.title, t.message, t.interval_seconds, t.min_messages, int(t.enabled), due, consumed))
                    keep.append(cursor.lastrowid)
                db.execute('INSERT INTO chat_timer_modes VALUES(?,?) ON CONFLICT(timer_id) DO UPDATE SET live_only=excluded.live_only',(keep[-1],int(t.live_only)))
            if keep:
                db.execute('DELETE FROM chat_timers WHERE id NOT IN (' + ','.join('?' for _ in keep) + ')', keep)
            else:
                db.execute('DELETE FROM chat_timers')
            db.execute('DELETE FROM chat_timer_modes WHERE timer_id NOT IN (SELECT id FROM chat_timers)')
            if not previous_enabled:
                self.put(db,'stream_state','unknown');self.put(db,'stream_checked_at',0)
            # A saved change invalidates pending old texts immediately.
            db.execute("UPDATE chat_jobs SET status='cancelled',finished_at=? WHERE status='queued'", (now,))
        self.notify()
        return self.snapshot()

    def enqueue(self, db, source, kind, ref, message, now):
        if db.execute("SELECT COUNT(*) FROM chat_jobs WHERE status='queued'").fetchone()[0] >= 100:
            return False
        db.execute('INSERT OR IGNORE INTO chat_jobs(source,kind,ref,message,created_at) VALUES(?,?,?,?,?)',
                   (source, kind, str(ref), message, now))
        return bool(db.execute('SELECT changes()').fetchone()[0])

    def incoming(self, event_id, sender, content, message_id=None):
        """Called only for signed chat events from the configured channel."""
        if not event_id or not sender.get('user_id'):
            return
        now = time.time()
        queued = False
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            own = db.execute("SELECT value FROM app_settings WHERE key='kick_sender_username'").fetchone()
            own_id = db.execute("SELECT value FROM app_settings WHERE key='kick_sender_id'").fetchone()
            is_own = ((own and own['value'].casefold() == str(sender.get('username', '')).casefold()) or
                      (own_id and own_id['value'] == str(sender['user_id'])))
            if message_id and db.execute('SELECT 1 FROM chat_outgoing WHERE id=?', (str(message_id),)).fetchone():
                return
            # Cover an echo arriving before the HTTP response supplies its message ID.
            # Once sent, IDs distinguish a bot response from a later manual command.
            if (is_own or not (own or own_id)) and db.execute("SELECT 1 FROM chat_jobs WHERE message=? AND status='sending' AND created_at>? LIMIT 1",
                          (content.strip(), now - 120)).fetchone():
                return
            trigger = content.strip().split(maxsplit=1)[0].lower() if content.strip() else ''
            command = db.execute('SELECT * FROM chat_commands WHERE trigger=? AND enabled=1', (trigger,)).fetchone()
            if is_own and not command:
                return
            db.execute('INSERT OR IGNORE INTO chat_events VALUES(?,?)', ('message:' + str(message_id) if message_id else event_id, now))
            if not db.execute('SELECT changes()').fetchone()[0]:
                return
            self.put(db, 'activity', int(self.value(db, 'activity')) + 1)
            self.put(db, 'last_event_at', now)
            if self.value(db, 'enabled') != '1':
                return
            if command and now - command['last_queued'] >= command['cooldown']:
                queued = self.enqueue(db, 'event:' + event_id, 'command', trigger, command['message'], now)
                if queued:
                    db.execute('UPDATE chat_commands SET last_queued=? WHERE trigger=?', (now, trigger))
        if queued:
            self.notify()

    def schedule(self, now=None):
        now = time.time() if now is None else now
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            # Unknown delivery after a process crash is visible, never blindly retried.
            db.execute("UPDATE chat_jobs SET status='unknown',finished_at=?,error='Процесс прерван во время отправки; проверь чат' WHERE status='sending' AND claimed_at<?", (now, now - 120))
            if self.value(db, 'enabled') == '1':
                activity = int(self.value(db, 'activity'))
                for t in db.execute('SELECT * FROM chat_timers WHERE enabled=1 AND next_due<=?', (now,)).fetchall():
                    db.execute('UPDATE chat_timers SET next_due=? WHERE id=?', (now + t['interval_seconds'], t['id']))
                    if self.only_live(db,t['id']) and not self.live_valid(db,now):continue
                    if activity - t['last_activity'] >= t['min_messages']:
                        if self.enqueue(db, f"timer:{t['id']}:{t['next_due']}", 'timer', t['id'], t['message'], now):
                            db.execute('UPDATE chat_timers SET last_activity=? WHERE id=?', (activity, t['id']))
            if now - float(self.value(db, 'last_cleanup')) >= 60:
                db.execute('DELETE FROM chat_events WHERE created_at<?', (now - 86400,))
                db.execute('DELETE FROM chat_outgoing WHERE created_at<?', (now - 86400,))
                db.execute("DELETE FROM chat_jobs WHERE status NOT IN ('queued','sending') AND id NOT IN (SELECT id FROM chat_jobs ORDER BY id DESC LIMIT 200)")
                self.put(db, 'last_cleanup', now)

    async def dispatch_one(self):
        now = time.time()
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            if (self.value(db, 'enabled') != '1' or now < float(self.value(db, 'blocked_until')) or
                    now - float(self.value(db, 'last_dispatch')) < SEND_SPACING):
                return
            job = db.execute("SELECT * FROM chat_jobs WHERE status='queued' ORDER BY CASE kind WHEN 'command' THEN 0 ELSE 1 END,id LIMIT 1").fetchone()
            if not job:
                return
            if job['kind']=='timer' and self.only_live(db,job['ref']) and not self.live_valid(db,now):
                db.execute("UPDATE chat_jobs SET status='cancelled',finished_at=?,error='Таймер ждёт подтверждённого LIVE' WHERE id=?",(now,job['id']))
                return
            # Don't deliver stale replies after downtime or during a later stream.
            if now - job['created_at'] > (120 if job['kind'] == 'command' else 300):
                db.execute("UPDATE chat_jobs SET status='expired',finished_at=? WHERE id=?", (now, job['id']))
                return
            self.put(db, 'last_dispatch', now)
            db.execute("UPDATE chat_jobs SET status='sending',claimed_at=? WHERE id=?", (now, job['id']))
            live_job=job['kind']=='timer' and self.only_live(db,job['ref'])
            expected_session=self.value(db,'stream_session','')
        if live_job:
            try:
                if not self.live_status:raise RuntimeError('No stream checker')
                state=await self.live_status()
                if type(state.get('is_live')) is not bool:raise ValueError('Unknown LIVE status')
                session=str(state.get('session_id') or '')
                self.observe_stream('live' if state['is_live'] else 'offline',session)
            except Exception:
                session='';self.observe_stream('unknown')
            with self.db() as db:
                timer=db.execute('SELECT enabled,message FROM chat_timers WHERE id=?',(job['ref'],)).fetchone()
                if not self.live_valid(db,time.time()) or (expected_session and session!=expected_session) or self.value(db,'enabled')!='1' or not timer or not timer['enabled'] or timer['message']!=job['message']:
                    db.execute("UPDATE chat_jobs SET status='cancelled',finished_at=?,error='Нет подтверждённого LIVE или таймер изменён' WHERE id=?",(time.time(),job['id']))
                    return
        error = None
        rate_limited = False
        try:
            sent = await self.send(job['message'])
            if not sent:
                error = 'Kick не подтвердил отправку'
        except KickRateLimit as exc:
            rate_limited = True
            error = str(exc)
            with self.db() as db:
                self.put(db, 'blocked_until', time.time() + exc.retry_after)
        except Exception:
            # API errors can include credentials or returned third-party data.
            error = 'Не удалось отправить. Проверь подключение Kick и права аккаунта.'
            log.warning('Chat job %s failed', job['id'])
        with self.db() as db:
            db.execute('UPDATE chat_jobs SET status=?,finished_at=?,error=? WHERE id=?',
                       ('queued' if rate_limited else 'error' if error else 'sent',
                        None if rate_limited else time.time(), error, job['id']))

    def next_delay(self):
        now = time.time()
        with self.db() as db:
            if self.value(db, 'enabled') != '1':
                return 5
            if db.execute("SELECT 1 FROM chat_jobs WHERE status='queued' LIMIT 1").fetchone():
                return max(.01, min(5, max(float(self.value(db, 'blocked_until')) - now,
                                         SEND_SPACING - (now - float(self.value(db, 'last_dispatch'))))))
            row = db.execute('SELECT MIN(next_due) FROM chat_timers t LEFT JOIN chat_timer_modes m ON m.timer_id=t.id WHERE enabled=1 AND (COALESCE(m.live_only,1)=0 OR ?)',(int(self.live_valid(db,now)),)).fetchone()
            return max(.01, min(5, row[0] - now)) if row and row[0] else 5

    async def run(self):
        while True:
            self.wakeup.clear()
            try:
                self.schedule()
                await self.dispatch_one()
            except Exception:
                log.exception('Chat automation tick failed')
            try:
                await asyncio.wait_for(self.wakeup.wait(), timeout=self.next_delay())
            except asyncio.TimeoutError:
                pass

    @staticmethod
    def only_live(db,timer_id):
        row=db.execute('SELECT live_only FROM chat_timer_modes WHERE timer_id=?',(timer_id,)).fetchone()
        return bool(row['live_only']) if row else True

    def live_valid(self,db,now):
        age=now-float(self.value(db,'stream_checked_at'))
        return self.value(db,'stream_state','unknown')=='live' and 0<=age<=90

    def observe_stream(self,state,session='',now=None):
        now=time.time() if now is None else now
        if state not in ('live','offline','unknown'):raise ValueError('Invalid stream state')
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            was_live=self.live_valid(db,now)
            changed=state=='live' and (not was_live or (session and session!=self.value(db,'stream_session','')))
            self.put(db,'stream_state',state);self.put(db,'stream_checked_at',now);self.put(db,'stream_session',session)
            if state!='live' or changed:
                db.execute("UPDATE chat_jobs SET status='cancelled',finished_at=? WHERE kind='timer' AND status='queued' AND ref IN (SELECT CAST(timer_id AS TEXT) FROM chat_timer_modes WHERE live_only=1)",(now,))
                db.execute('UPDATE chat_timers SET next_due=?+interval_seconds,last_activity=? WHERE id IN (SELECT timer_id FROM chat_timer_modes WHERE live_only=1)',(now,int(self.value(db,'activity'))))
        self.notify()

    async def monitor_live(self):
        while True:
            with self.db() as db:
                needed=self.value(db,'enabled')=='1' and db.execute('SELECT 1 FROM chat_timers t JOIN chat_timer_modes m ON m.timer_id=t.id WHERE t.enabled=1 AND m.live_only=1 LIMIT 1').fetchone()
            if needed:
                try:
                    state=await self.live_status()
                    if type(state.get('is_live')) is not bool:raise ValueError('Unknown LIVE status')
                    self.observe_stream('live' if state['is_live'] else 'offline',str(state.get('session_id') or ''))
                except Exception:self.observe_stream('unknown')
            await asyncio.sleep(30 if needed else 5)

    def start(self):
        self.loop = asyncio.get_running_loop()
        self.wakeup = asyncio.Event()
        self.task = asyncio.create_task(self.run())
        if self.live_status:self.live_task=asyncio.create_task(self.monitor_live())

    async def stop(self):
        if self.live_task:
            self.live_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):await self.live_task
        if self.task:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
