"""Endpoint adapter only. Winner indices come from equal_rolls after verified observer registration."""
import asyncio
from contextvars import ContextVar
import functools
import inspect
import secrets as original_secrets
from fastapi import HTTPException
CURRENT=ContextVar('berloga-equal-selection',default=None)
def person(value):return {'id':str(value['kick_user_id']),'name':str(value['username'])}

class SelectedRandom:
    def __init__(self,state):self.state=state
    def sample(self,pool,k):
        state=self.state
        if state['used']:raise RuntimeError('Unexpected second choice in one committed draw')
        if [person(x) for x in pool]!=state['snapshot']['pool'] or k!=state['snapshot']['pick_count']:
            raise RuntimeError('Roster or number of winners changed after commitment')
        ids=state['stream'].sample(len(pool),k);state['used']=True
        state['selected']=[person(pool[i]) for i in ids]
        return [pool[i] for i in ids]
    def choice(self,pool):return self.sample(pool,1)[0]
    def shuffle(self,pool):
        # Animation-only loser ordering, after the actual choice; never another winner.
        for i in range(len(pool)-1,0,-1):
            j=self.state['stream'].index(i+1);pool[i],pool[j]=pool[j],pool[i]

class SecretsProxy:
    def __getattr__(self,name):
        state=CURRENT.get()
        if state is not None and name=='SystemRandom':return lambda:SelectedRandom(state)
        if state is not None and name=='choice':return SelectedRandom(state).choice
        return getattr(original_secrets,name)

class FairRolls:

    def __init__(self,host):
        self.host=host;self.locks={}

    def read(self,rid):
        with self.host['db_conn']() as db:
            row=db.execute('SELECT * FROM fair_rolls_v1 WHERE id=?',(rid,)).fetchone()
            return dict(row) if row else None

    def snapshot(self,name,args):
        body=args.get('body');gid=args.get('draw_id') or getattr(body,'draw_id',None)
        with self.host['db_conn']() as db:
            draw=db.execute('SELECT * FROM draws WHERE id=?',(gid,)).fetchone() if gid is not None else db.execute('SELECT * FROM draws ORDER BY id DESC LIMIT 1').fetchone()
            if not draw:raise HTTPException(404,'Розыгрыш не найден')
            gid=draw['id'];key=name+':'+str(gid);kind='winner';k=draw['winner_count']
            pool=[dict(x) for x in db.execute('SELECT kick_user_id,username FROM entries WHERE draw_id=? ORDER BY kick_user_id',(gid,))]
            if name=='roll_draw':
                if draw['status']!='closed':raise HTTPException(409,'Ролл уже запущен или сбор не закрыт')
                if body.wheel_mode=='elimination' and len(pool)>k:return None
                k=min(k,len(pool))
            elif name=='start_elimination_step':
                if draw['status']!='eliminating':raise HTTPException(409,'Выбывание не активно')
                pending=db.execute("SELECT 1 FROM elimination_steps WHERE draw_id=? AND state='spinning'",(gid,)).fetchone()
                if pending:return None
                pool=self.host['remaining_entries'](db,gid)
                step=db.execute('SELECT COUNT(*) FROM elimination_steps WHERE draw_id=?',(gid,)).fetchone()[0]+1
                key+=':'+str(step);kind='elimination';k=1
            elif name=='complete_elimination_step':
                pool=self.host['remaining_entries'](db,gid)
                step=db.execute('SELECT * FROM elimination_steps WHERE draw_id=? AND step_no=?',(gid,body.step_no)).fetchone()
                if not step or step['state']!='spinning':return None
                pool=[x for x in pool if x['kick_user_id']!=step['kick_user_id']]
                if len(pool)>k:return None
                key+=':'+str(body.step_no);k=len(pool);kind='elimination-final-order'
            elif name=='reroll_draw':
                self.host['maybe_expire_confirmation'](db,gid)
                check=db.execute('SELECT * FROM winner_checks WHERE draw_id=?',(gid,)).fetchone()
                if not check or check['status']!='expired':raise HTTPException(409,'Реролл доступен после истечения ответа')
                banned={x[0] for x in db.execute('SELECT kick_user_id FROM winner_attempts WHERE draw_id=?',(gid,))}
                banned.add(check['kick_user_id'])
                banned.update(x[0] for x in db.execute('SELECT kick_user_id FROM winners WHERE draw_id=? AND position>1',(gid,)))
                pool=[x for x in pool if x['kick_user_id'] not in banned]
                key+=':'+str(db.execute('SELECT COUNT(*) FROM winner_attempts WHERE draw_id=?',(gid,)).fetchone()[0]+1)
                k=1;kind='reroll'
            if not pool:raise HTTPException(400,'Нет участников для проверяемого выбора')
            return key,{'mode':draw['mode'],'draw_id':gid,'kind':kind,'pool':[person(x) for x in pool],'pick_count':k}

    def wrap(self,original,name):
        @functools.wraps(original)
        async def endpoint(**args):
            self.host['require_write'](args['request'])
            # Serialize all official draw transitions, including elimination finalization.
            async with self.locks.setdefault('official',asyncio.Lock()):
                snapshot=self.snapshot(name,args)
                async def invoke(state=None):
                    if inspect.iscoroutinefunction(original):return await original(**args)
                    return await asyncio.to_thread(original,**args)
                if snapshot is None:return await invoke()
                return await self.execute(*snapshot,invoke)
        return endpoint
