/* Independent CLI. Never calls the BERLOGA wheel or observer server. */
import {readFileSync} from 'node:fs';
import {createPublicKey,verify} from 'node:crypto';
import canonicalize from 'canonicalize';
import {ALGORITHM,CHAIN,poolHash,calculate} from './math.mjs';

try{
 const [filename,key,expected]=process.argv.slice(2);
 if(!filename||!/^[a-f0-9]{64}$/i.test(key||'')||!/^[a-f0-9]{64}$/i.test(expected||''))throw Error('Usage: node observer/verify.mjs proof.json PINNED_PUBLIC_KEY LIST_HASH_FROM_TELEGRAM');
 const packet=JSON.parse(readFileSync(filename,'utf8')),b=packet.body;
 if(packet.public_key.toLowerCase()!==key.toLowerCase()||b.algorithm!==ALGORITHM||b.chain!==CHAIN)throw Error('Wrong key/algorithm/chain');
 const publicKey=createPublicKey({format:'der',type:'spki',key:Buffer.concat([Buffer.from('302a300506032b6570032100','hex'),Buffer.from(key,'hex')])});
 if(!verify(null,Buffer.from(canonicalize(b)),publicKey,Buffer.from(packet.signature,'hex')))throw Error('Observer receipt signature invalid');
 const hash=poolHash(b.payload.pool,b.payload.mode);
 if(hash!==expected.toLowerCase()||hash!==b.list_hash)throw Error('List hash differs from saved Telegram commitment');
 const reg=b.registration;
 if(!reg||!Number.isInteger(reg.date)||!Number.isInteger(reg.edit_date))throw Error('Registration missing');
 const round=Math.ceil((reg.date+15-1692803367)/3)+1,when=1692803367+(round-1)*3;
 if(reg.round!==round||reg.round_time!==when||reg.edit_date>=when)throw Error('Registration time / first future round rule failed');
 const result=await calculate({pool:b.payload.pool,mode:b.payload.mode,pick_count:b.payload.pick_count,round,list_hash:hash});
 const equal=(a,c)=>canonicalize(a)===canonicalize(c);
 if(b.observer_result&&(!equal(b.observer_result.winners,result.winners)||!equal(b.observer_result.indices,result.indices)||b.observer_result.beacon.signature!==result.beacon.signature))throw Error('Observer calculation differs');
 const matches=b.wheel_claim?equal(b.wheel_claim,{indices:result.indices,winners:result.winners}):null;
 if(matches===false)throw Error('WHEEL RESULT MISMATCH');
 console.log(JSON.stringify({receipt_signature:true,list_hash:true,telegram_round_rule:true,drand_signature:true,
   event_id:b.event_id,sequence:b.sequence,round,winners:result.winners,positions_one_based:result.indices.map(i=>i+1),
   wheel_matches:matches,randomness:result.beacon.randomness,
   limitation:'Telegram timestamps are attested by the observer, not signed by Telegram. Check the original channel message/saved record. Same-host observer is not independent from the server administrator. Eligible roster completeness is outside this calculation.'},null,2));
 if(matches===null)process.exitCode=2;
}catch(error){console.error('VERIFICATION FAILED: '+error.message);process.exitCode=1;}
