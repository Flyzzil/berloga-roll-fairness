"""One library for the studio and trusted Telegram bridge; transactional editor rights."""
import asyncio
import json
import os
import secrets
import time
import unicodedata
from fastapi import HTTPException,Request

MAX_BODY=8*1024*1024
MAX_TOTAL=64*1024*1024
SELECT='''SELECT w.*,COALESCE(m.owner_id,0) owner_id,COALESCE(m.owner_name,'') owner_name,
          COALESCE(m.deleted_at,0) deleted_at FROM wheel_saved_lists w
          LEFT JOIN wheel_list_meta m ON m.id=w.id'''

def parse_list(raw):
    if not isinstance(raw,str):raise HTTPException(400,'Список должен быть текстом.')
    names=[]
    for line in raw.replace('\r\n','\n').replace('\r','\n').split('\n'):
        name=unicodedata.normalize('NFC',line.strip())
        if not name:continue
        if len(name)>100:raise HTTPException(400,'Один пункт — не длиннее 100 символов.')
        try:name.encode('utf-8')
        except UnicodeError:raise HTTPException(400,'В списке есть некорректные символы.')
        names.append(name)
    if not names:raise HTTPException(400,'Добавь хотя бы один пункт.')
    return names

def title_text(title):
    if not isinstance(title,str) or not 1<=len(title.strip())<=100:raise HTTPException(400,'Название — от 1 до 100 символов.')
    try:title.encode('utf-8')
    except UnicodeError:raise HTTPException(400,'В названии есть некорректные символы.')
    return title.strip()

async def body_json(request):
    chunks=[];size=0
    async for chunk in request.stream():
        size+=len(chunk)
        if size>MAX_BODY:raise HTTPException(413,'Запрос должен быть меньше 8 МБ.')
        chunks.append(chunk)
    try:body=json.loads(b''.join(chunks))
    except (ValueError,UnicodeError):raise HTTPException(400,'Некорректный запрос.')
    if not isinstance(body,dict):raise HTTPException(400,'Некорректный запрос.')
    return body

class SharedWheels:
    def __init__(self,db_conn,require_admin,require_write,is_admin):
        self.db_conn=db_conn;self.require_admin=require_admin;self.require_write=require_write;self.is_admin=is_admin

    def initialize(self):
        with self.db_conn() as db:
            db.executescript('''CREATE TABLE IF NOT EXISTS wheel_saved_lists(
              id TEXT PRIMARY KEY,title TEXT NOT NULL,raw TEXT NOT NULL,count INTEGER NOT NULL,
              public INTEGER NOT NULL DEFAULT 1,created_at INTEGER NOT NULL);
              CREATE TABLE IF NOT EXISTS wheel_list_meta(id TEXT PRIMARY KEY,owner_id INTEGER NOT NULL DEFAULT 0,
                owner_name TEXT NOT NULL DEFAULT '',deleted_at INTEGER NOT NULL DEFAULT 0,submission_key TEXT UNIQUE);
              CREATE TABLE IF NOT EXISTS wheel_editors(user_id INTEGER PRIMARY KEY,name TEXT NOT NULL,
                granted_by INTEGER NOT NULL,created_at INTEGER NOT NULL);
              CREATE TABLE IF NOT EXISTS wheel_audit(id INTEGER PRIMARY KEY,actor INTEGER NOT NULL,
                action TEXT NOT NULL,target TEXT NOT NULL,created_at INTEGER NOT NULL);''')

    def _library(self,db,admin=False,trash=False,owner=None):
        sql=SELECT+' WHERE COALESCE(m.deleted_at,0)'+('>0' if trash else '=0');args=[]
        if not admin:sql+=' AND w.public=1'
        if owner is not None:sql+=' AND COALESCE(m.owner_id,0)=?';args.append(owner)
        rows=db.execute(sql+' ORDER BY w.created_at DESC,w.id DESC',args)
        return [{k:row[k] for k in ('id','title','count','public','created_at','owner_id','owner_name','deleted_at')} for row in rows]

    def library(self,admin=False,trash=False):
        with self.db_conn() as db:return self._library(db,admin,trash)

    def _get(self,db,slug,admin=False,trash=False):
        if not isinstance(slug,str) or len(slug)!=24 or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_' for c in slug):
            raise HTTPException(404,'Список не найден.')
        row=db.execute(SELECT+' WHERE w.id=?',(slug,)).fetchone()
        if not row or (not trash and row['deleted_at']) or (not admin and (not row['public'] or row['deleted_at'])):
            raise HTTPException(404,'Список не найден, скрыт или удалён.')
        return dict(row)

    def get(self,slug,admin=False):
        with self.db_conn() as db:return self._get(db,slug,admin)

    def _save(self,db,title,raw,owner=0,name='',key=None):
        title=title_text(title);names=parse_list(raw);raw='\n'.join(names);size=len(raw.encode('utf-8'))
        if size>MAX_BODY:raise HTTPException(413,'Список должен быть меньше 8 МБ.')
        if key:
            prior=db.execute('SELECT id,owner_id FROM wheel_list_meta WHERE submission_key=?',(key,)).fetchone()
            if prior:
                item=self._get(db,prior['id'],True,True)
                if prior['owner_id']!=owner or item['title']!=title or item['raw']!=raw:
                    raise HTTPException(409,'Это сохранение уже было использовано. Начни новый список.')
                return item
        used,count=db.execute('SELECT COALESCE(SUM(LENGTH(CAST(raw AS BLOB))),0),COUNT(*) FROM wheel_saved_lists').fetchone()
        if used+size>MAX_TOTAL or count>=1000:raise HTTPException(409,'Хранилище списков заполнено. Обратись к владельцу сайта.')
        slug=secrets.token_urlsafe(18)
        db.execute('INSERT INTO wheel_saved_lists VALUES(?,?,?,?,1,?)',(slug,title,raw,len(names),time.time_ns()))
        db.execute('INSERT INTO wheel_list_meta(id,owner_id,owner_name,submission_key) VALUES(?,?,?,?)',(slug,owner,str(name)[:100],key))
        return self._get(db,slug,True)

    def save(self,title,raw):
        with self.db_conn() as db:
            db.execute('BEGIN IMMEDIATE');return self._save(db,title,raw)

    def _change(self,db,slug,action,body):
        item=self._get(db,slug,True,True)
        if action=='restore':
            db.execute('UPDATE wheel_list_meta SET deleted_at=0 WHERE id=?',(slug,))
        elif action=='delete':
            db.execute('INSERT INTO wheel_list_meta(id,deleted_at) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET deleted_at=excluded.deleted_at',(slug,int(time.time())))
        else:
            if item['deleted_at']:raise HTTPException(409,'Сначала восстанови список из корзины.')
            if action=='toggle':db.execute('UPDATE wheel_saved_lists SET public=1-public WHERE id=?',(slug,))
            elif action=='rename':db.execute('UPDATE wheel_saved_lists SET title=? WHERE id=?',(title_text(body.get('title')),slug))
            elif action=='replace':
                names=parse_list(body.get('raw'));raw='\n'.join(names);size=len(raw.encode('utf-8'))
                used=db.execute('SELECT COALESCE(SUM(LENGTH(CAST(raw AS BLOB))),0) FROM wheel_saved_lists WHERE id<>?',(slug,)).fetchone()[0]
                if size>MAX_BODY or used+size>MAX_TOTAL:raise HTTPException(413,'Список превышает лимит хранилища.')
                db.execute('UPDATE wheel_saved_lists SET raw=?,count=? WHERE id=?',(raw,len(names),slug))
            else:raise HTTPException(400,'Неизвестное действие.')
        return self._get(db,slug,True,True)

    def change(self,slug,action):
        with self.db_conn() as db:
            db.execute('BEGIN IMMEDIATE');return self._change(db,slug,action,{})

    def toggle(self,slug):return self.change(slug,'toggle')

    def bot_action(self,body):
        uid=body.get('actor');manager=body.get('manager') is True;action=body.get('action')
        if type(uid) is not int or not 0<uid<2**52:raise HTTPException(400,'Некорректный пользователь.')
        with self.db_conn() as db:
            # Rights and writes share the same transaction, including revoke versus publish races.
            db.execute('BEGIN IMMEDIATE')
            editor=bool(db.execute('SELECT 1 FROM wheel_editors WHERE user_id=?',(uid,)).fetchone())
            if action=='access':return {'can_publish':manager or editor,'manager':manager}
            if not (manager or editor):raise HTTPException(403,'Доступ к спискам не выдан или уже снят.')
            if action in ('grant','revoke','editors'):
                if not manager:raise HTTPException(403,'Только администратор бота может выдавать доступ.')
                if action=='editors':return {'editors':[dict(x) for x in db.execute('SELECT * FROM wheel_editors ORDER BY created_at DESC,user_id')]}
                target=body.get('target')
                if type(target) is not int or not 0<target<2**52:raise HTTPException(400,'Некорректный Telegram ID.')
                if action=='grant':
                    total=db.execute('SELECT COUNT(*) FROM wheel_editors').fetchone()[0]
                    if total>=1000 and not db.execute('SELECT 1 FROM wheel_editors WHERE user_id=?',(target,)).fetchone():raise HTTPException(409,'Достигнут лимит редакторов.')
                    db.execute('INSERT INTO wheel_editors VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET name=excluded.name,granted_by=excluded.granted_by',(target,str(body.get('name') or target)[:100],uid,int(time.time())))
                else:db.execute('DELETE FROM wheel_editors WHERE user_id=?',(target,))
                result={'ok':True}
            elif action=='library':return {'lists':self._library(db,True,body.get('trash') is True,None if manager else uid)}
            elif action=='save':
                key=body.get('submission_key')
                if not isinstance(key,str) or not 16<=len(key)<=64:raise HTTPException(400,'Нужен ключ сохранения.')
                result=self._save(db,body.get('title'),body.get('raw'),uid,body.get('name',''),key)
            else:
                slug=body.get('id');item=self._get(db,slug,True,True)
                if not manager and item['owner_id']!=uid:raise HTTPException(403,'Можно изменять только свои списки.')
                if action=='get':return item
                result=self._change(db,slug,action,body)
            db.execute('INSERT INTO wheel_audit(actor,action,target,created_at) VALUES(?,?,?,?)',(uid,action,str(body.get('target') or result.get('id') or ''),int(time.time())))
            return result

    def register(self,app,public_page):
        @app.get('/wheel')
        def wheel_page():return public_page()

        @app.post('/api/wheel-bot')
        async def bridge(request:Request):
            token=os.getenv('WHEEL_BRIDGE_TOKEN','')
            if len(token)<32 or not secrets.compare_digest(request.headers.get('authorization',''),'Bearer '+token):raise HTTPException(401,'Нет доступа.')
            return await asyncio.to_thread(self.bot_action,await body_json(request))

        @app.get('/api/wheel-lists/access')
        def access(request:Request):return {'can_publish':self.is_admin(request)}

        @app.get('/api/wheel-lists')
        def library(request:Request,trash:bool=False):
            admin=self.is_admin(request)
            if trash and not admin:raise HTTPException(401,'Нужен вход в студию.')
            items=self.library(admin,trash)
            if not admin:
                items=[{k:v for k,v in x.items() if k not in ('owner_id','owner_name','deleted_at')} for x in items]
            return {'lists':items}

        @app.post('/api/wheel-lists')
        async def save(request:Request):
            self.require_write(request);body=await body_json(request)
            return await asyncio.to_thread(self.save,body.get('title'),body.get('raw'))

        @app.get('/api/wheel-lists/{slug}')
        def get_list(slug:str,request:Request):
            admin=self.is_admin(request);item=self.get(slug,admin)
            return item if admin else {k:v for k,v in item.items() if k not in ('owner_id','owner_name','deleted_at')}

        @app.post('/api/wheel-lists/{slug}/{action}')
        def change(slug:str,action:str,request:Request):
            self.require_write(request)
            if action not in ('toggle','delete','restore'):raise HTTPException(404,'Действие не найдено.')
            return self.change(slug,action)
