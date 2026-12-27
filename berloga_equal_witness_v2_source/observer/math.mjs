/* Independent implementation: JCS and verified drand, never a wheel-supplied winner. */
import canonicalize from 'canonicalize';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';
import { HttpCachingChain, HttpChainClient, fetchBeacon } from 'drand-client';

export const CHAIN='52db9ba70e0cc0f6eaf7803dd07447a1f5477735fd3f661792ba94600c84e971';
export const KEY='83cf0f2896adee7eb8b5f01fcad3912212c437e0073e911fb90022d3e760183c8c4b450b6a0a6c3ac6a5776a2d1064510d1fec758c921cc22b0e17e63aaf4bcb5ed66304de9cf809bd274ca73bab4af5a6e9c76a4bc09e76eae8991ef5ece45a';
export const ALGORITHM='berloga-equal-v2';
const hash=b=>createHash('sha256').update(b).digest();
export function poolHash(pool,mode){
 if(!['custom','plus','code'].includes(mode))throw Error('Unknown wheel mode');
 if(!Array.isArray(pool)||!pool.length||pool.length>100000)throw Error('Invalid pool');
 const ids=new Set(),names=new Set();
 for(const x of pool){
  if(Object.keys(x).sort().join(',')!=='id,name'||typeof x.id!=='string'||!x.id||typeof x.name!=='string'||!x.name.trim()||[...x.name].length>100)throw Error('Invalid entry');
  if(x.name!==x.name.trim().normalize('NFC')||ids.has(x.id))throw Error('Non-canonical or duplicate ID');
  const name=x.name.normalize('NFC').toLocaleLowerCase('ru-RU');
  if(mode==='custom'&&names.has(name))throw Error('Duplicate nickname');
  ids.add(x.id);names.add(name);
 }
 return hash(Buffer.from(canonicalize(pool),'utf8')).toString('hex');
}
export function choose(pool,k,randomness){
 if(!Number.isInteger(k)||k<1||k>pool.length||!/^[a-f0-9]{64}$/i.test(randomness))throw Error('Invalid selection');
 const raw=Buffer.from(randomness,'hex'),remaining=pool.map((_,i)=>i),indices=[];let counter=0n;
 while(indices.length<k){
  const count=BigInt(remaining.length),c=Buffer.alloc(8);c.writeBigUInt64BE(counter);
  const block=counter===0n?raw:hash(Buffer.concat([Buffer.from('BERLOGA-EQUAL-V2\0'),raw,c]));counter++;
  const x=BigInt('0x'+block.toString('hex')),limit=((1n<<256n)/count)*count;
  if(x>=limit)continue;
  indices.push(remaining.splice(Number(x%count),1)[0]);
 }
 return {indices,winners:indices.map(i=>pool[i])};
}
export async function calculate(input){
 const list_hash=poolHash(input.pool,input.mode);
 if(input.list_hash&&input.list_hash!==list_hash)throw Error('List hash mismatch');
 if(!Number.isSafeInteger(input.round)||input.round<1)throw Error('Invalid round');
 const options={disableBeaconVerification:false,noCache:true,chainVerificationParams:{chainHash:CHAIN,publicKey:KEY}};
 const client=new HttpChainClient(new HttpCachingChain('https://api.drand.sh/'+CHAIN,options),options);
 const beacon=await fetchBeacon(client,input.round);
 return {algorithm:ALGORITHM,list_hash,signature_verified:true,beacon,...choose(input.pool,input.pick_count,beacon.randomness)};
}
if(process.argv[1]&&import.meta.url===pathToFileURL(process.argv[1]).href){
 try{
  const input=JSON.parse(readFileSync(process.argv[2]||0,'utf8'));
  const result=input.action==='hash'?{list_hash:poolHash(input.pool,input.mode)}:
    input.action==='test-select'?choose(input.pool,input.pick_count,input.randomness):await calculate(input);
  console.log(JSON.stringify(result));
 }catch(error){console.error(error.message);process.exitCode=1;}
}
