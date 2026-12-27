import json
from pathlib import Path
import shutil
import subprocess
import time
import httpx
from equal_protocol import CHAIN,digest,select,round_time

root=Path(__file__).resolve().parent
pool=[{'id':'0','name':'Медведь'},{'id':'1','name':'Whale'},{'id':'2','name':'😀'}]
node=shutil.which('node')
if not node:raise SystemExit('Node.js не найден')
latest=httpx.get('https://api.drand.sh/'+CHAIN+'/public/latest',timeout=20);latest.raise_for_status();latest=latest.json()
if abs(time.time()-round_time(latest['round']))>60:raise SystemExit('Проверь время/NTP сервера: часы отличаются от свежего drand более чем на минуту.')
request={'pool':pool,'mode':'custom','pick_count':1,'list_hash':digest(pool),'round':latest['round']}
process=subprocess.run([node,str(root/'observer/math.mjs')],input=json.dumps(request),text=True,capture_output=True,timeout=40)
if process.returncode:raise SystemExit('Проверка drand/JCS не прошла: '+process.stderr[:500])
value=json.loads(process.stdout)
if not value.get('signature_verified') or value['list_hash']!=digest(pool) or value['indices']!=select(pool,1,value['beacon']['randomness'])[0]:
    raise SystemExit('Реализации JCS/выбора расходятся')
print('Проверено: RFC 8785 Python/Node совпали, подпись настоящего выпуска drand проверена.')
