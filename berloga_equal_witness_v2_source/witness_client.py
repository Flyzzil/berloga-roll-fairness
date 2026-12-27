import asyncio
import json
from pathlib import Path
import subprocess
import time

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
import httpx

from equal_protocol import ALGORITHM,CHAIN,canonical,digest,round_for_registration,round_time,select


class WitnessClient:
    def __init__(self,path):
        self.config=json.loads(Path(path).read_text(encoding='utf-8'))
        self.public_key=self.config['public_key']

    def verify(self,packet):
        if packet.get('public_key')!=self.public_key:raise RuntimeError('Observer public key differs from configured key')
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(self.public_key)).verify(bytes.fromhex(packet['signature']),canonical(packet['body']))
        body=packet['body']
        if body.get('algorithm')!=ALGORITHM or body.get('chain')!=CHAIN:raise RuntimeError('Unknown observer protocol')
        if digest(body['payload']['pool'])!=body['list_hash']:raise RuntimeError('Observer list hash differs')
        reg=body.get('registration')
        if reg and (reg['round']!=round_for_registration(reg['date']) or reg['edit_date']>=round_time(reg['round'])):
            raise RuntimeError('Registration/round rule failed')
        return body

    async def request(self,method,path,body=None):
        async with httpx.AsyncClient(timeout=35) as client:
            response=await client.request(method,self.config['url']+path,headers={'Authorization':'Bearer '+self.config['api_key']},json=body)
            if response.status_code>=400:
                try:detail=response.json().get('detail','')
                except Exception:detail=''
                raise RuntimeError('Observer HTTP '+str(response.status_code)+': '+str(detail)[:300])
            packet=response.json()
        if 'body' in packet:self.verify(packet)
        return packet

    def own_calculation(self,request):
        process=subprocess.run([self.config['node'],self.config['math_script']],input=json.dumps(request),text=True,
                               capture_output=True,encoding='utf-8',timeout=35)
        if process.returncode:raise RuntimeError('Wheel drand signature verification failed: '+process.stderr.strip()[:300])
        value=json.loads(process.stdout)
        if value.get('signature_verified') is not True:raise RuntimeError('Wheel did not verify drand signature')
        indices,winners=select(request['pool'],request['pick_count'],value['beacon']['randomness'])
        if value['indices']!=indices or value['winners']!=winners:raise RuntimeError('Python/Node selection implementations disagree')
        value['indices']=indices;value['winners']=winners
        return value

    async def wait(self,event_id):
        # Fixed registered round; no replacement randomness on retries.
        for _ in range(90):
            packet=await self.request('GET','/events/'+event_id);body=packet['body']
            if body['state'] in ('registration_failed','registration_uncertain','verification_failed') or (
                body['state'] in ('reported','report_uncertain') and not body.get('observer_result') and body.get('error')):
                raise RuntimeError('Observer stopped event: '+str(body.get('error')))
            if body.get('observer_result'):return packet
            await asyncio.sleep(1)
        raise RuntimeError('Observer not ready yet. Event preserved with its original round; no replacement draw.')
