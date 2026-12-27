"""Wheel adapter: independently verify the registered beacon, then inject the exact selection."""
import asyncio
import json
import logging
from pathlib import Path
import sqlite3

from fastapi import HTTPException,Request
from fastapi.responses import FileResponse,JSONResponse
from fastapi.routing import request_response

import wheel_adapter as legacy
from equal_protocol import ALGORITHM,canonical,digest,validate_pool
from witness_client import WitnessClient

log=logging.getLogger('berloga.equal')


class FixedIndices:
    def __init__(self,n,k,indices):self.n=n;self.k=k;self.indices=indices
    def sample(self,n,k):
        if (n,k)!=(self.n,self.k):raise RuntimeError('Registered selection shape changed')
        return list(self.indices)
    def index(self,n):
        # Cosmetic shuffle of the already excluded users; not a winner selection.
        return legacy.original_secrets.randbelow(n)


class EqualRolls(legacy.FairRolls):
    def __init__(self,host):
        super().__init__(host)
        self.client=WitnessClient(Path(host['BASE'])/'reputation_data/witness-v2/wheel.json')
        self.task=None

    def initialize(self):
        with self.host['db_conn']() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS equal_rolls_v2(
              id INTEGER PRIMARY KEY AUTOINCREMENT,logical_key TEXT UNIQUE NOT NULL,
              payload TEXT NOT NULL,state TEXT NOT NULL,event_id TEXT,receipt TEXT,claim TEXT,response TEXT,
              claim_sent INTEGER NOT NULL DEFAULT 0,visual_done INTEGER NOT NULL DEFAULT 0,
              visual_sent INTEGER NOT NULL DEFAULT 0,error TEXT)''')
        log.warning('EQUAL_ROLLS ready version=2 witness=same-host')

    def local(self,key=None,event_id=None):
        with self.host['db_conn']() as db:
            row=db.execute('SELECT * FROM equal_rolls_v2 WHERE '+('logical_key=?' if key is not None else 'event_id=?'),
                           (key if key is not None else event_id,)).fetchone()
            return dict(row) if row else None

    def save(self,key,**fields):
        assert fields.keys()<=set('state event_id receipt claim response claim_sent visual_done visual_sent error'.split())
        with self.host['db_conn']() as db:
            db.execute('UPDATE equal_rolls_v2 SET '+','.join(k+'=?' for k in fields)+' WHERE logical_key=?',(*fields.values(),key))

    def snapshot(self,name,args):
        value=super().snapshot(name,args)
        if value is None:return None
        key,data=value;data['pool']=validate_pool(data['pool'],data['mode'])
        duration=getattr(args.get('body'),'duration',None)
        if duration is None:
            with self.host['db_conn']() as db:
                run=db.execute('SELECT duration FROM roll_runs WHERE draw_id=?',(data['draw_id'],)).fetchone()
                duration=run[0] if run else 15
        data['duration']=duration
        return key,data

    async def execute(self,key,snapshot,call):
        snapshot={**snapshot,'pool':validate_pool(snapshot['pool'],snapshot['mode'])}
        # Only the published mathematical inputs are sent; no winner or hidden seed.
        payload={k:snapshot[k] for k in ['mode','kind','pool','pick_count','duration'] if k in snapshot}
        payload['duration']=payload.get('duration',15);payload['draw_id']=snapshot.get('draw_id')
        encoded=canonical(payload).decode()
        with self.host['db_conn']() as db:
            db.execute("INSERT OR IGNORE INTO equal_rolls_v2(logical_key,payload,state) VALUES(?,?,'prepared')",(key,encoded))
        record=self.local(key)
        if record['payload']!=encoded:raise HTTPException(409,'Список/условия отличаются от зарегистрированного вращения')
        if record['state']=='done':return json.loads(record['response'])
        if record['state']=='failed':raise HTTPException(409,'Вращение остановлено; запись сохранена в истории наблюдателя')
        try:
            if record['event_id']:
                packet=await self.client.request('GET','/events/'+record['event_id'])
            else:
                packet=await self.client.request('POST','/register',{**payload,'request_key':key})
                self.save(key,event_id=packet['body']['event_id'],receipt=json.dumps(packet))
            body=self.client.verify(packet)
            if body['request_key']!=key or body['payload']!=payload:raise RuntimeError('Observer registered different inputs')
            if body['state'] in ('registration_failed','registration_uncertain'):
                self.save(key,state='failed',error=body['error']);raise HTTPException(409,'Регистрация в Telegram не подтверждена; выбор запрещён')
            if not body['registration']:raise RuntimeError('Registration receipt missing')
            packet=await self.client.wait(body['event_id']);body=self.client.verify(packet)
            own=await asyncio.to_thread(self.client.own_calculation,{'pool':payload['pool'],'mode':payload['mode'],
                'pick_count':payload['pick_count'],'round':body['registration']['round'],'list_hash':digest(payload['pool'])})
            comparison={'indices':own['indices'],'winners':own['winners']}
            observer=body['observer_result']
            if comparison!={'indices':observer['indices'],'winners':observer['winners']} or own['beacon']!=observer['beacon']:
                await self.client.request('POST','/events/'+body['event_id']+'/claim',comparison)
                await self.client.request('POST','/events/'+body['event_id']+'/visual-done',{})
                raise RuntimeError('Wheel and observer calculations differ; no selection executed')
            state={'snapshot':snapshot,'stream':FixedIndices(len(payload['pool']),payload['pick_count'],own['indices']),
                   'used':False,'selected':None}
            token=legacy.CURRENT.set(state)
            try:response=await call(state)
            finally:legacy.CURRENT.reset(token)
            if not state['used'] or state['selected']!=own['winners']:raise RuntimeError('Actual wheel selection differs')
            fair={'id':body['sequence'],'event_id':body['event_id'],'commit':body['list_hash'],
                  'url':'/fair-v2/'+body['event_id'],'algorithm':ALGORITHM,'kind':payload['kind']}
            response=dict(response);response['fair']=fair
            if isinstance(response.get('animation'),dict):response['animation']['fair']=fair
            self.save(key,state='done',receipt=json.dumps(packet),claim=json.dumps(comparison),response=json.dumps(response))
            # Delivery retry is durable and idempotent; never re-run the draw on reporting failure.
            try:
                await self.client.request('POST','/events/'+body['event_id']+'/claim',comparison)
                self.save(key,claim_sent=1)
            except Exception:log.warning('Observer comparison delivery pending event=%s',body['event_id'])
            return response
        except HTTPException:raise
        except Exception as exc:
            self.save(key,error=type(exc).__name__+': '+str(exc)[:300])
            row=self.local(key)
            if row and row['event_id']:
                try:await self.client.request('POST','/events/'+row['event_id']+'/wheel-error',{'error':type(exc).__name__+': '+str(exc)[:200]})
                except Exception:pass
            raise HTTPException(503,'Наблюдатель/проверка пока недоступны. Регистрация сохранена, случайной замены результата нет. '+str(exc)[:200])

    async def sync_reports(self):
        while True:
            try:
                with self.host['db_conn']() as db:
                    rows=[dict(x) for x in db.execute("SELECT * FROM equal_rolls_v2 WHERE state='done' AND (claim_sent=0 OR (visual_done=1 AND visual_sent=0)) LIMIT 20")]
                for row in rows:
                    if not row['claim_sent']:
                        await self.client.request('POST','/events/'+row['event_id']+'/claim',json.loads(row['claim']))
                        self.save(row['logical_key'],claim_sent=1)
                    if row['visual_done'] and not row['visual_sent']:
                        await self.client.request('POST','/events/'+row['event_id']+'/visual-done',{})
                        self.save(row['logical_key'],visual_sent=1)
            except asyncio.CancelledError:raise
            except Exception as exc:log.warning('Observer delivery retry error=%s',type(exc).__name__)
            await asyncio.sleep(3)


def install(host):
    fair=EqualRolls(host);app=host['app'];host['secrets']=legacy.SecretsProxy()
    for route in app.routes:
        if getattr(route,'name','') in ('roll_draw','reroll_draw','start_elimination_step','complete_elimination_step'):
            route.dependant.call=fair.wrap(route.dependant.call,route.name)
            route.app=request_response(route.get_route_handler())
    async def start():
        fair.initialize();fair.task=asyncio.create_task(fair.sync_reports())
    async def stop():
        if fair.task:fair.task.cancel();await asyncio.gather(fair.task,return_exceptions=True)
    app.router.on_startup.append(start);app.router.on_shutdown.insert(0,stop)

    @app.post('/api/equal/custom')
    async def custom(request:Request):
        host['require_write'](request);raw=await request.body()
        if len(raw)>8*1024*1024:raise HTTPException(413,'Список слишком большой')
        body=json.loads(raw);names=body.get('names');nonce=body.get('request_id','')
        if not isinstance(names,list) or not isinstance(nonce,str) or len(nonce)!=36:raise HTTPException(400,'Неверный запрос')
        pool=[{'id':str(i),'name':n} for i,n in enumerate(names)]
        try:validate_pool(pool,'custom')
        except ValueError as exc:raise HTTPException(400,str(exc))
        snapshot={'mode':'custom','kind':'winner','pool':pool,'pick_count':1,'duration':body.get('duration',15)}
        async with fair.locks.setdefault('custom:'+nonce,asyncio.Lock()):
            async def choose(state):
                original_pool=[{'kick_user_id':p['id'],'username':p['name']} for p in pool]
                selected=legacy.SelectedRandom(state).choice(original_pool)
                return {'chosen':int(selected['kick_user_id'])}
            return await fair.execute('custom:'+nonce,snapshot,choose)

    @app.post('/api/equal/{event_id}/visual-done')
    async def visual(event_id:str,request:Request):
        host['require_write'](request);row=fair.local(event_id=event_id)
        if not row or row['state']!='done':raise HTTPException(409,'Вращение ещё не завершено')
        fair.save(row['logical_key'],visual_done=1);return {'queued':True}

    @app.get('/api/equal/events')
    async def events(before:int=2**53-1):return await fair.client.request('GET','/events?before='+str(before))

    @app.get('/api/equal/events/{event_id}')
    async def packet(event_id:str):return JSONResponse(await fair.client.request('GET','/events/'+event_id),headers={'Cache-Control':'no-store'})

    @app.get('/fair-v2/{event_id}')
    async def view(event_id:str):return FileResponse(Path(host['BASE'])/'static/equal-view.html',headers={'Cache-Control':'no-store'})

    @app.get('/fair-v2')
    async def history():return FileResponse(Path(host['BASE'])/'static/equal-view.html',headers={'Cache-Control':'no-store'})

    # Keep old v1 proof files accessible, but do not install any old selection hooks.
    @app.get('/api/fair/{rid}')
    async def old_packet(rid:int):
        try:row=legacy.FairRolls(host).read(rid)
        except sqlite3.Error:row=None
        if not row:raise HTTPException(404,'Старое событие не найдено')
        return {'id':rid,'commit':row['commit_hash'],'snapshot_json':row['snapshot_json'],'status':row['status'],
                'beacon':json.loads(row['beacon_json']) if row['beacon_json'] else None,
                'selected':json.loads(row['selected_json']) if row['selected_json'] else None}
    @app.get('/fair/{rid}')
    async def old_view(rid:int):return FileResponse(Path(host['BASE'])/'static/fair-view.html')
    @app.get('/api/fair-journal')
    async def old_history():
        try:
            with host['db_conn']() as db:
                rows=[dict(x) for x in db.execute('SELECT id,commit_hash,status,announced_at,error FROM fair_rolls_v1 ORDER BY id DESC LIMIT 200')]
        except sqlite3.Error:rows=[]
        return {'events':rows}
    return fair
