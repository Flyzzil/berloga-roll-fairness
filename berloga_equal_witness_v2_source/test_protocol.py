import hashlib
import json
from pathlib import Path
import shutil
import subprocess

from equal_protocol import digest,round_for_registration,round_time,select,validate_pool
from observer_service import Telegram

ROOT=Path(__file__).parent
pool=[{'id':str(i),'name':name} for i,name in enumerate(['Медведь','Whale','😀','Иван'])]
def node(body):
    p=subprocess.run([shutil.which('node'),str(ROOT/'observer/math.mjs')],input=json.dumps(body),text=True,capture_output=True,encoding='utf-8')
    assert p.returncode==0,p.stderr
    return json.loads(p.stdout)

assert node({'action':'hash','mode':'custom','pool':pool})['list_hash']==digest(pool)
for raw in ['00'*32,'ff'*32,'ab'*32]:
    indices,winners=select(pool,3,raw)
    assert node({'action':'test-select','pool':pool,'pick_count':3,'randomness':raw})=={'indices':indices,'winners':winners}
for date in range(1790000000,1790000020):
    r=round_for_registration(date)
    assert round_time(r)>=date+15 and round_time(r-1)<date+15
try:validate_pool([{'id':'1','name':'Bear'},{'id':'2','name':'bear'}],'custom');raise AssertionError('duplicate accepted')
except ValueError:pass

telegram=object.__new__(Telegram);telegram.channel='@bearlogaroll';telegram.public_key='a'*64
calls=[];date=1790000000
def api(method,fields,document=None):
    calls.append((method,fields,document))
    return {'chat':{'id':-100123},'date':date,'message_id':7,'edit_date':date+1}
telegram.call=api
reg=telegram.register(1,'00000000-0000-0000-0000-000000000001',{'mode':'custom','kind':'winner','pick_count':1,'pool':pool},digest(pool))
assert hashlib.sha256(calls[0][2][1]).hexdigest()==digest(pool)
assert len(calls[1][1]['caption'])<=1024
assert reg['round']==round_for_registration(date)
def late(method,fields,document=None):return {'chat':{'id':-100123},'date':date,'message_id':7,'edit_date':round_time(round_for_registration(date))}
telegram.call=late
try:telegram.register(2,'x',{'mode':'custom','kind':'winner','pick_count':1,'pool':pool},digest(pool));raise AssertionError('late metadata accepted')
except RuntimeError:pass
print('PASS: Python/Node RFC8785 and selection agree, first +15s round, duplicate rejection, exact Telegram file hash, caption limit and late-publication rejection')
