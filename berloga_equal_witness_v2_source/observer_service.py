"""A separate observer process. Same-host deployment is explicitly not independent."""
import asyncio
from contextlib import contextmanager, asynccontextmanager
import hashlib
import hmac
import json
import logging
from pathlib import Path
import secrets
import sqlite3
import subprocess
import time
import urllib.request
import uuid

from cryptography.hazmat.primitives import serialization
from dotenv import dotenv_values
from fastapi import FastAPI,HTTPException,Request

from equal_protocol import ALGORITHM,CHAIN,canonical,digest,round_for_registration,round_time,validate_pool

log=logging.getLogger('berloga.observer')


class Telegram:
    def __init__(self,env_path,channel):
        token=dotenv_values(env_path).get('BOT_TOKEN')
        if not token:raise RuntimeError('Не найден BOT_TOKEN HelperBerloga')
        self.token=token;self.channel=channel

    def call(self,method,fields,document=None):
        # urllib does not emit HTTP request URLs containing a bot token to INFO logs.
        if document is None:
            data=json.dumps(fields).encode();headers={'Content-Type':'application/json'}
        else:
            name,content=document;boundary='berloga'+secrets.token_hex(16);parts=[]
            for key,value in fields.items():
                parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{name}"\r\nContent-Type: application/json\r\n\r\n'.encode()+content+b'\r\n')
            parts.append(f'--{boundary}--\r\n'.encode());data=b''.join(parts);headers={'Content-Type':'multipart/form-data; boundary='+boundary}
        try:
            request=urllib.request.Request('https://api.telegram.org/bot'+self.token+'/'+method,data=data,headers=headers)
            with urllib.request.urlopen(request,timeout=10) as response:result=json.load(response)
        except Exception as exc:raise RuntimeError('Telegram API transport failure: '+type(exc).__name__) from None
        if not result.get('ok'):raise RuntimeError('Telegram API rejected '+method)
        return result['result']

    def register(self,seq,event_id,payload,list_hash):
        message=self.call('sendDocument',{'chat_id':self.channel,'caption':f'🎡 ВРАЩЕНИЕ #{seq}\n🔐 SHA-256 списка: {list_hash}\nРегистрация. Раунд определяется автоматически по времени этого сообщения.'},
                          (f'berloga-list-{seq}.json',canonical(payload['pool'])))
        date=message.get('date');mid=message.get('message_id');chat=message.get('chat',{}).get('id')
        if type(date) is not int or type(mid) is not int or type(chat) is not int:raise RuntimeError('Invalid Telegram registration response')
        number=round_for_registration(date);due=round_time(number)
        utc=lambda s:time.strftime('%Y-%m-%d %H:%M:%S UTC',time.gmtime(s))
        caption=(f'🎡 ВРАЩЕНИЕ #{seq}\nID: {event_id}\n👥 Участников: {len(payload["pool"])} · один шанс на участника\n'
                 f'🏆 Выборов: {payload["pick_count"]}\nТип: {payload["mode"]} / {payload["kind"]}\n'
                 f'🔐 SHA-256 файла списка: {list_hash}\n⚙️ {ALGORITHM} · JSON RFC 8785, UTF-8\n🌐 drand Quicknet\n'
                 f'🕐 Регистрация Telegram: {utc(date)}\n🎲 Будущий раунд: {number}\n⏳ Выход: {utc(due)}\n'
                 'Полный список — в приложенном JSON. Сохраните сообщение и файл до выхода раунда.\n'
                 f'Проверка: https://bearsberlogaroll.space/fair-v2/{event_id}\n'
                 'ℹ️ Наблюдатель на том же сервере.\nКлюч наблюдателя: '+getattr(self,'public_key',''))
        edited=self.call('editMessageCaption',{'chat_id':chat,'message_id':mid,'caption':caption})
        edited_at=edited.get('edit_date') if isinstance(edited,dict) else None
        if type(edited_at) is not int or edited_at>=due:raise RuntimeError('Registration metadata was not confirmed before the beacon')
        return {'chat_id':chat,'message_id':mid,'date':date,'edit_date':edited_at,'round':number,'round_time':due,
                'url':'https://t.me/'+self.channel.lstrip('@')+'/'+str(mid)}

    def publish(self,caption,filename,packet):
        if len(caption.encode('utf-16-le'))//2>1000:
            caption=caption.encode('utf-16-le')[:1800].decode('utf-16-le',errors='ignore')+'\nПолный отчёт — в JSON: body.comparison.report_text'
        return self.call('sendDocument',{'chat_id':self.channel,'caption':caption},(filename,canonical(packet)))


class Observer:
    def __init__(self,config,telegram=None):
        self.config=config;self.path=Path(config['data_dir'])/'observer.sqlite';self.lock=asyncio.Lock()
        self.telegram=telegram or Telegram(config['helper_env'],config['channel'])
        self.key=serialization.load_pem_private_key(Path(config['private_key']).read_bytes(),password=None)
        self.public_key=self.key.public_key().public_bytes(serialization.Encoding.Raw,serialization.PublicFormat.Raw).hex()
        self.telegram.public_key=self.public_key
        self.task=None

    @contextmanager
    def db(self):
        db=sqlite3.connect(self.path,timeout=20);db.row_factory=sqlite3.Row
        try:
            yield db;db.commit()
        except BaseException:db.rollback();raise
        finally:db.close()

    def initialize(self):
        self.path.parent.mkdir(parents=True,exist_ok=True)
        with self.db() as db:
            db.executescript('''PRAGMA journal_mode=WAL;
              CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT,
                id TEXT UNIQUE NOT NULL,request_key TEXT UNIQUE NOT NULL,payload TEXT NOT NULL,
                list_hash TEXT NOT NULL,state TEXT NOT NULL,registration TEXT,result TEXT,
                wheel_claim TEXT,visual_done INTEGER NOT NULL DEFAULT 0,comparison TEXT,
                published_id INTEGER,error TEXT,attempts INTEGER NOT NULL DEFAULT 0);
              CREATE INDEX IF NOT EXISTS observer_state ON events(state);''')
            if 'wheel_error' not in {r[1] for r in db.execute('PRAGMA table_info(events)')}:
                db.execute('ALTER TABLE events ADD COLUMN wheel_error TEXT')
            # A send may have reached Telegram before a crash. Never assign a new round to it.
            db.execute("UPDATE events SET state='registration_uncertain',error='Observer restarted during registration; no draw allowed' WHERE state='publishing'")
            db.execute("UPDATE events SET state='report_uncertain',error='Observer restarted while sending the report; delivery uncertain' WHERE state='report_sending'")
        log.warning('BERLOGA_OBSERVER ready algorithm=%s deployment=same-host',ALGORITHM)

    def get(self,event_id):
        with self.db() as db:
            row=db.execute('SELECT * FROM events WHERE id=?',(event_id,)).fetchone()
            return dict(row) if row else None

    def update(self,event_id,**fields):
        allowed={'state','registration','result','wheel_claim','visual_done','comparison','published_id','error','attempts','wheel_error'}
        assert fields.keys()<=allowed
        with self.db() as db:db.execute('UPDATE events SET '+','.join(k+'=?' for k in fields)+' WHERE id=?',(*fields.values(),event_id))

    def sign(self,body):
        return {'body':body,'signature':self.key.sign(canonical(body)).hex(),'public_key':self.public_key}

    def packet(self,event_id):
        row=self.get(event_id)
        if not row:return None
        return self.sign({'event_id':row['id'],'sequence':row['seq'],'algorithm':ALGORITHM,'chain':CHAIN,
            'request_key':row['request_key'],
            'list_hash':row['list_hash'],'payload':json.loads(row['payload']),'state':row['state'],
            'registration':json.loads(row['registration']) if row['registration'] else None,
            'observer_result':json.loads(row['result']) if row['result'] else None,
            'wheel_claim':json.loads(row['wheel_claim']) if row['wheel_claim'] else None,
            'comparison':json.loads(row['comparison']) if row['comparison'] else None,
            'error':row['error'],'wheel_error':row['wheel_error'],'deployment':'same-host; server administrator can access both systems'})

    def node(self,request):
        process=subprocess.run([self.config['node'],self.config['math_script']],input=json.dumps(request),text=True,
                               capture_output=True,timeout=35,encoding='utf-8')
        if process.returncode:raise RuntimeError('drand/JCS verification: '+process.stderr.strip()[:500])
        return json.loads(process.stdout)

    async def register(self,body):
        if not isinstance(body,dict) or body.get('mode') not in ('custom','plus','code'):raise HTTPException(400,'Invalid request')
        if set(body)-{'mode','kind','pool','pick_count','duration','draw_id','request_key'}:raise HTTPException(400,'Unknown fields; seeds/weights are not accepted')
        try:pool=validate_pool(body.get('pool'),body['mode'])
        except ValueError as exc:raise HTTPException(400,str(exc))
        k=body.get('pick_count');key=body.get('request_key')
        if type(k) is not int or not 1<=k<=min(20,len(pool)) or not isinstance(key,str) or not 1<=len(key)<=256:raise HTTPException(400,'Invalid request key/count')
        duration=body.get('duration',15);kind=body.get('kind','winner')
        if type(duration) is not int or not 3<=duration<=120 or kind not in ('winner','reroll','elimination','elimination-final-order'):raise HTTPException(400,'Invalid duration/kind')
        payload={'mode':body['mode'],'kind':kind,'pool':pool,'pick_count':k,
                 'duration':duration,'draw_id':body.get('draw_id')}
        list_hash=digest(pool)
        # Independently use Node's RFC8785 implementation before registering anything.
        calculated=await asyncio.to_thread(self.node,{'action':'hash','pool':pool,'mode':payload['mode']})
        if calculated['list_hash']!=list_hash:raise HTTPException(500,'JCS implementations disagree')
        async with self.lock:
            with self.db() as db:
                previous=db.execute('SELECT * FROM events WHERE request_key=?',(key,)).fetchone()
                if previous:
                    if previous['payload']!=canonical(payload).decode():raise HTTPException(409,'Request ID reused with different roster/rules')
                    return self.packet(previous['id'])
                event_id=str(uuid.uuid4())
                db.execute("INSERT INTO events(id,request_key,payload,list_hash,state) VALUES(?,?,?,?,'publishing')",
                           (event_id,key,canonical(payload).decode(),list_hash))
                seq=db.execute('SELECT seq FROM events WHERE id=?',(event_id,)).fetchone()[0]
            try:
                registration=await asyncio.to_thread(self.telegram.register,seq,event_id,payload,list_hash)
                self.update(event_id,state='registered',registration=canonical(registration).decode())
            except Exception as exc:
                self.update(event_id,state='registration_failed',error=type(exc).__name__+': '+str(exc)[:500])
                self.update(event_id,published_id=-1)
                try:
                    stopped=await asyncio.to_thread(self.telegram.publish,f'❌ ВРАЩЕНИЕ #{seq}: регистрация не подтверждена до случайности. Выбор запрещён.',
                                                    f'berloga-stopped-{seq}.json',self.packet(event_id))
                    self.update(event_id,published_id=stopped['message_id'])
                except Exception:pass
            return self.packet(event_id)

    async def calculate(self,row):
        payload=json.loads(row['payload']);registration=json.loads(row['registration'])
        try:
            result=await asyncio.to_thread(self.node,{'pool':payload['pool'],'mode':payload['mode'],
                'pick_count':payload['pick_count'],'round':registration['round'],'list_hash':row['list_hash']})
            if result.get('list_hash')!=row['list_hash'] or result.get('signature_verified') is not True:raise RuntimeError('Observer verification mismatch')
            self.update(row['id'],state='calculated',result=canonical(result).decode(),error=None)
        except Exception as exc:
            attempts=row['attempts']+1
            self.update(row['id'],state='verification_failed' if attempts>=5 else 'registered',attempts=attempts,
                        error=type(exc).__name__+': '+str(exc)[:500])

    def claim(self,event_id,claim,visual=False):
        row=self.get(event_id)
        if not row:raise HTTPException(404,'Unknown event')
        if visual:
            if not row['visual_done']:
                self.update(event_id,visual_done=1,**({'state':'calculated','published_id':None} if row['state'] in ('reported','report_uncertain') else {}))
        else:
            if not isinstance(claim,dict) or set(claim)!={'indices','winners'}:raise HTTPException(400,'Invalid wheel claim')
            count=json.loads(row['payload'])['pick_count']
            if not isinstance(claim['indices'],list) or not isinstance(claim['winners'],list) or len(claim['indices'])!=count or len(claim['winners'])!=count:
                raise HTTPException(400,'Invalid wheel claim count')
            if any(type(x) is not int for x in claim['indices']) or any(
                not isinstance(p,dict) or set(p)!={'id','name'} or not isinstance(p['id'],str) or not isinstance(p['name'],str) or len(p['id'])>256 or len(p['name'])>100 for p in claim['winners']):
                raise HTTPException(400,'Invalid wheel claim fields')
            if row['wheel_claim'] and json.loads(row['wheel_claim'])!=claim:raise HTTPException(409,'Wheel claim already fixed')
            if not row['wheel_claim']:
                self.update(event_id,wheel_claim=canonical(claim).decode(),wheel_error=None,**({'state':'calculated','published_id':None} if row['state'] in ('reported','report_uncertain') else {}))
        return self.packet(event_id)

    async def publish_result(self,row):
        payload=json.loads(row['payload']);result=json.loads(row['result']) if row['result'] else None
        claim=json.loads(row['wheel_claim']) if row['wheel_claim'] else None
        reg=json.loads(row['registration']) if row['registration'] else None
        comparison={
            'list_hash':digest(payload['pool'])==row['list_hash'],
            'registration_from_telegram_api':bool(reg and type(reg.get('date')) is int),
            'round_rule':bool(reg and reg['round']==round_for_registration(reg['date']) and reg['edit_date']<round_time(reg['round'])),
            'drand_signature':bool(result and result.get('signature_verified')),
            'separate_recalculation':bool(result),
            'wheel_matches':None if not claim or not result else claim=={'indices':result['indices'],'winners':result['winners']},
            'independent_server':False,'visual_completion_reported':bool(row['visual_done'])}
        self.update(row['id'],comparison=canonical(comparison).decode())
        mark=lambda value:'✅' if value is True else '❌' if value is False else '⏳'
        lines=[f'🎡 ВРАЩЕНИЕ #{row["seq"]}',f'ID: {row["id"]}']
        if result:
            clean=lambda text:str(text).replace('\n',' ').replace('\r',' ').replace('\u2028',' ').replace('\u2029',' ')
            lines+=['🏆 Расчёт наблюдателя: '+', '.join(clean(p['name']) for p in result['winners']),
                    '🔢 Позиции (с 1): '+', '.join(str(i+1) for i in result['indices'])]
            if comparison['wheel_matches'] is False:lines+=['❌ Колесо заявило: '+', '.join(clean(p.get('name','?')) for p in claim['winners'])]
        for key,label in [('list_hash','Хеш списка'),('registration_from_telegram_api','Время регистрации из Telegram API'),
                          ('round_rule','Будущий раунд по правилу +15 секунд'),('drand_signature','Подпись drand подтверждена'),
                          ('separate_recalculation','Отдельный пересчёт'),('wheel_matches','Результат колеса совпадает')]:
            lines.append(mark(comparison[key])+' '+label)
        lines+=['ℹ️ Наблюдатель на том же сервере: это не независимый от администратора сервер.',
                '👥 Участников: '+str(len(payload['pool'])),'🔐 SHA-256: '+row['list_hash']]
        if reg:lines+=['🎲 Раунд: '+str(reg['round']),'📋 Регистрация: '+reg['url'],f'🌐 drand: https://api.drand.sh/{CHAIN}/public/{reg["round"]}']
        if result:lines+=['Randomness: '+result['beacon']['randomness']]
        if row['error']:lines+=['Ошибка: '+row['error'][:200]]
        if row['wheel_error']:lines+=['❌ Колесо сообщает ошибку: '+row['wheel_error'][:200]]
        if not row['visual_done']:lines+=['⏳ Колесо не подтвердило завершение анимации в отведённое время.']
        comparison['report_text']='\n'.join(lines)
        self.update(row['id'],comparison=canonical(comparison).decode())
        packet=self.packet(row['id'])
        try:
            # Mark before the send; ambiguous failures never cause duplicate reports.
            self.update(row['id'],state='report_sending')
            sent=await asyncio.to_thread(self.telegram.publish,'\n'.join(lines),f'berloga-proof-{row["seq"]}.json',packet)
            latest=self.get(row['id'])
            changed=any(latest[k]!=row[k] for k in ('wheel_claim','visual_done','wheel_error'))
            self.update(row['id'],state='calculated' if changed else 'reported',published_id=sent['message_id'])
        except Exception as exc:self.update(row['id'],state='report_uncertain',error=type(exc).__name__)

    async def tick(self):
        with self.db() as db:
            rows=[dict(x) for x in db.execute("SELECT * FROM events WHERE state IN('registered','calculated','verification_failed') OR (state='registration_uncertain' AND published_id IS NULL) ORDER BY seq LIMIT 20")]
        for row in rows:
            if row['state']=='registration_uncertain':
                self.update(row['id'],published_id=-1)
                try:
                    sent=await asyncio.to_thread(self.telegram.publish,f'❌ ВРАЩЕНИЕ #{row["seq"]}: результат регистрации неизвестен после перезапуска. Выбора не было.',
                                                f'berloga-stopped-{row["seq"]}.json',self.packet(row['id']))
                    self.update(row['id'],published_id=sent['message_id'])
                except Exception:pass
                continue
            if row['state']=='registered' and round_time(json.loads(row['registration'])['round'])<=time.time():
                await self.calculate(row);row=self.get(row['id'])
            if row['state'] in ('calculated','verification_failed'):
                due=round_time(json.loads(row['registration'])['round'])+json.loads(row['payload'])['duration']+60
                if row['visual_done'] or row['wheel_error'] or row['state']=='verification_failed' or time.time()>=due:await self.publish_result(row)

    async def loop(self):
        while True:
            try:await self.tick()
            except asyncio.CancelledError:raise
            except Exception as exc:log.warning('Observer tick error=%s',type(exc).__name__)
            await asyncio.sleep(2)


def create_app(config,telegram=None):
    observer=Observer(config,telegram)
    @asynccontextmanager
    async def lifespan(app):
        observer.initialize();observer.task=asyncio.create_task(observer.loop())
        try:yield
        finally:observer.task.cancel();await asyncio.gather(observer.task,return_exceptions=True)
    app=FastAPI(lifespan=lifespan,docs_url=None,redoc_url=None);app.state.observer=observer
    def authorize(request):
        if not hmac.compare_digest(request.headers.get('authorization',''),'Bearer '+config['api_key']):raise HTTPException(403,'Forbidden')
    @app.get('/health')
    async def health():return {'ready':True,'algorithm':ALGORITHM,'deployment':'same-host','public_key':observer.public_key}
    @app.post('/register')
    async def register(request:Request):
        authorize(request);raw=await request.body()
        if len(raw)>8*1024*1024:raise HTTPException(413,'Too large')
        return await observer.register(json.loads(raw))
    @app.get('/events/{event_id}')
    async def event(event_id:str,request:Request):
        authorize(request);packet=observer.packet(event_id)
        if packet is None:raise HTTPException(404,'Unknown event')
        return packet
    @app.post('/events/{event_id}/{action}')
    async def claim(event_id:str,action:str,request:Request):
        authorize(request)
        if action=='wheel-error':
            row=observer.get(event_id)
            if not row:raise HTTPException(404,'Unknown event')
            body=await request.json();message=str(body.get('error','Wheel error'))[:500]
            if row['wheel_error']!=message:
                observer.update(event_id,wheel_error=message,**({'state':'calculated','published_id':None} if row['state']=='reported' else {}))
            return observer.packet(event_id)
        if action not in ('claim','visual-done'):raise HTTPException(404,'Unknown action')
        return observer.claim(event_id,await request.json() if action=='claim' else None,action=='visual-done')
    @app.get('/events')
    async def events(request:Request,before:int=2**53-1):
        authorize(request)
        with observer.db() as db:
            return {'events':[dict(x) for x in db.execute('SELECT seq,id,state,list_hash,error FROM events WHERE seq<? ORDER BY seq DESC LIMIT 100',(before,))]}
    return app


if __name__=='__main__':
    import os,uvicorn
    config=json.loads(Path(os.environ['BERLOGA_OBSERVER_CONFIG']).read_text())
    uvicorn.run(create_app(config),host='127.0.0.1',port=8799,log_level='warning')
