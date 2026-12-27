"""Local integration: fake Telegram timestamps, real pinned drand/BLS and separate Node math."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import httpx

from equal_protocol import CHAIN,round_for_registration,round_time
from observer_service import create_app
from witness_client import WitnessClient
import equal_rolls

ROOT=Path(__file__).parent


async def test():
    latest=httpx.get('https://api.drand.sh/'+CHAIN+'/public/latest',timeout=20).json()
    date=round_time(latest['round'])-15
    class FakeTelegram:
        def __init__(self):self.registrations=[];self.reports=[]
        def register(self,seq,eid,payload,h):
            self.registrations.append((seq,eid,payload,h));number=round_for_registration(date)
            return {'chat_id':-100123,'message_id':seq,'date':date,'edit_date':date+1,'round':number,'round_time':round_time(number),'url':'https://t.me/bearlogaroll/'+str(seq)}
        def publish(self,caption,filename,packet):self.reports.append((caption,packet));return {'message_id':100+len(self.reports)}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
        root=Path(temp);data=root/'reputation_data/witness-v2';data.mkdir(parents=True)
        key=Ed25519PrivateKey.generate();(data/'key.pem').write_bytes(key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
        public=key.public_key().public_bytes(serialization.Encoding.Raw,serialization.PublicFormat.Raw).hex()
        common={'data_dir':str(data),'private_key':str(data/'key.pem'),'public_key':public,'api_key':'test-key-only',
                'channel':'@bearlogaroll','node':shutil.which('node'),'math_script':str(ROOT/'observer/math.mjs'),'url':'http://observer'}
        (data/'wheel.json').write_text(json.dumps(common),encoding='utf-8')
        tg=FakeTelegram();observer_app=create_app(common,tg);observer=observer_app.state.observer;observer.initialize()
        class LocalClient(WitnessClient):
            async def request(self,method,path,body=None):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=observer_app),base_url='http://observer') as c:
                    response=await c.request(method,path,headers={'Authorization':'Bearer '+self.config['api_key']},json=body)
                    if response.status_code>=400:raise RuntimeError(response.text)
                    packet=response.json()
                if 'body' in packet and packet['body']['state']=='registered':
                    await observer.calculate(observer.get(packet['body']['event_id']));packet=observer.packet(packet['body']['event_id']);print('Observer state:',packet['body']['state'],packet['body'].get('error'),flush=True)
                if 'body' in packet:self.verify(packet)
                return packet
        for p in (ROOT/'integration-reference').glob('*.py'):shutil.copy2(p,root/p.name)
        (root/'static').mkdir()
        os.environ.update(ROLL_ADMIN_PASSWORD='local-test-long-password',ROLL_OVERLAY_TOKEN='local-test-overlay-token-at-least-24',KICK_USER_ACCESS_TOKEN='',KICK_CLIENT_ID='',KICK_CLIENT_SECRET='')
        sys.path.insert(0,str(root));spec=importlib.util.spec_from_file_location('equal_test_app',root/'roll_app.py')
        host=importlib.util.module_from_spec(spec);spec.loader.exec_module(host);host.init_db();host.require_write=lambda request:None
        async def no_auto(message):return {'status':'disabled'}
        host.auto_post_chat=no_auto
        async def kick_forbidden(message):raise AssertionError('New audit must not post to Kick')
        host.send_kick_chat=kick_forbidden
        fair=equal_rolls.install(vars(host));fair.client=LocalClient(data/'wheel.json');fair.initialize()
        def seed(gid,mode='plus',n=5,k=1):
            with host.db_conn() as db:
                db.execute("INSERT INTO draws(id,title,mode,status,winner_count,created_at) VALUES(?,?,?,'closed',?,0)",(gid,'Test',mode,k))
                for i in range(n):db.execute('INSERT INTO entries VALUES(?,?,?,0)',(gid,str(i),'Player '+str(i)))
        event_ids=[]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=host.app),base_url='http://test') as client:
            for gid,mode in [(1,'plus'),(2,'code')]:
                print('Testing',mode,flush=True)
                seed(gid,mode,k=2);r=await client.post('/api/roll',json={'draw_id':gid,'duration':5});assert r.status_code==200,r.text
                out=r.json();eid=out['fair']['event_id'];event_ids.append(eid)
                packet=(await client.get('/api/equal/events/'+eid)).json();body=fair.client.verify(packet)
                assert [p['name'] for p in body['observer_result']['winners']]==out['animation']['winners']
                assert body['registration']['round']==round_for_registration(body['registration']['date'])
                assert body['list_hash']==tg.registrations[-1][3]
                await client.post('/api/equal/'+eid+'/visual-done')
            await client.post('/api/draws/1/confirmation/start')
            with host.db_conn() as db:
                db.execute("UPDATE winner_checks SET status='expired' WHERE draw_id=1")
                db.execute("UPDATE winner_attempts SET status='expired' WHERE draw_id=1")
            r=await client.post('/api/draws/1/reroll');assert r.status_code==200,r.text
            event_ids.append(r.json()['fair']['event_id'])
            seed(3,n=3)
            r=await client.post('/api/roll',json={'draw_id':3,'duration':5,'wheel_mode':'elimination'});assert r.status_code==200,r.text
            for _ in range(2):
                r=await client.post('/api/draws/3/elimination/step/start');assert r.status_code==200,r.text
                out=r.json();event_ids.append(out['fair']['event_id'])
                r=await client.post('/api/draws/3/elimination/step/complete',json={'step_no':out['step_no']});assert r.status_code==200,r.text
                if 'fair' in r.json():event_ids.append(r.json()['fair']['event_id'])
            request={'names':['Медведь','Whale','Иван'],'duration':3,'request_id':'12345678-1234-1234-1234-123456789012'}
            first=await client.post('/api/equal/custom',json=request);assert first.status_code==200,first.text
            count=len(tg.registrations);again=await client.post('/api/equal/custom',json=request)
            assert first.json()==again.json() and len(tg.registrations)==count
            eid=first.json()['fair']['event_id'];event_ids.append(eid)
            assert observer.packet(eid)['body']['observer_result']['indices']==[first.json()['chosen']]
            bad=await client.post('/api/equal/custom',json={**request,'request_id':'22345678-1234-1234-1234-123456789012','names':['Bear','bear']})
            assert bad.status_code==400 and len(tg.registrations)==count
            # Bad/reused request key cannot change a registered list or round.
            bad=await client.post('/api/equal/custom',json={**request,'names':['Other','Whale','Иван']})
            assert bad.status_code==409 and len(tg.registrations)==count
            # A copied receipt with changed time fails its observer signature.
            packet=observer.packet(eid);packet['body']['registration']['date']-=3
            try:fair.client.verify(packet);raise AssertionError('Changed timestamp accepted')
            except Exception as exc:
                assert not isinstance(exc,AssertionError)
            # Deliver durable visual reports, then publish the observer's own comparison.
            for eid in event_ids:await client.post('/api/equal/'+eid+'/visual-done')
            sync=asyncio.create_task(fair.sync_reports());await asyncio.sleep(.2);sync.cancel();await asyncio.gather(sync,return_exceptions=True)
            for eid in event_ids:
                row=observer.get(eid);assert row['wheel_claim'] and row['visual_done']
                await observer.publish_result(row)
                body=observer.packet(eid)['body'];assert body['comparison']['wheel_matches'] and not body['comparison']['independent_server']
            assert len(tg.reports)==len(event_ids)
            assert (await client.get('/api/equal/events')).json()['events']
        # Save an explicit test fixture for the browser test, never deploy it.
        (ROOT/'test-proof.json').write_text(json.dumps(observer.packet(event_ids[-1]),ensure_ascii=False),encoding='utf-8')
    print('PASS: real FastAPI plus/code, multi-winner, reroll, elimination, equal custom, duplicate rejection, JCS, real BLS, Telegram-time rule, signatures, observer comparison, idempotency and history')


asyncio.run(test())
