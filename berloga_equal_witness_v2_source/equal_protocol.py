"""BERLOGA equal-v2: JCS list hash and a published uniform selection rule."""
import hashlib
import math
import unicodedata

import rfc8785

CHAIN='52db9ba70e0cc0f6eaf7803dd07447a1f5477735fd3f661792ba94600c84e971'
PUBLIC_KEY='83cf0f2896adee7eb8b5f01fcad3912212c437e0073e911fb90022d3e760183c8c4b450b6a0a6c3ac6a5776a2d1064510d1fec758c921cc22b0e17e63aaf4bcb5ed66304de9cf809bd274ca73bab4af5a6e9c76a4bc09e76eae8991ef5ece45a'
GENESIS=1692803367
PERIOD=3
ALGORITHM='berloga-equal-v2'
DOMAIN=b'BERLOGA-EQUAL-V2\0'


def canonical(value):return rfc8785.dumps(value)


def digest(value):return hashlib.sha256(canonical(value)).hexdigest()


def round_for_registration(seconds):
    if type(seconds) is not int or seconds<GENESIS:raise ValueError('Invalid registration time')
    return (seconds+15-GENESIS+PERIOD-1)//PERIOD+1


def round_time(number):return GENESIS+(number-1)*PERIOD


def name_key(name):return unicodedata.normalize('NFC',name.strip()).lower()


def validate_pool(pool,mode):
    if not isinstance(pool,list) or not 1<=len(pool)<=100000:raise ValueError('Нужно от 1 до 100000 участников')
    ids=set();names=set();result=[]
    for entry in pool:
        if not isinstance(entry,dict) or set(entry)!={'id','name'}:raise ValueError('Неверные поля участника')
        uid,name=entry['id'],entry['name']
        if not isinstance(uid,str) or not uid or len(uid)>256 or not isinstance(name,str) or not name.strip() or len(name)>100:raise ValueError('Неверный ID/ник')
        if name!=unicodedata.normalize('NFC',name.strip()):raise ValueError('Имена должны быть NFC без крайних пробелов')
        if uid in ids:raise ValueError('Повтор ID участника')
        if mode=='custom' and name_key(name) in names:raise ValueError('В своём колесе разрешён один сектор на ник')
        ids.add(uid);names.add(name_key(name));result.append({'id':uid,'name':name})
    return result


def select(pool,k,randomness):
    if type(k) is not int or not 1<=k<=len(pool):raise ValueError('Invalid winner count')
    raw=bytes.fromhex(randomness)
    if len(raw)!=32:raise ValueError('Invalid randomness')
    remaining=list(range(len(pool)));indices=[];counter=0
    while len(indices)<k:
        block=raw if counter==0 else hashlib.sha256(DOMAIN+raw+counter.to_bytes(8,'big')).digest()
        counter+=1;n=len(remaining);x=int.from_bytes(block,'big');limit=(2**256//n)*n
        if x>=limit:continue
        indices.append(remaining.pop(x%n))
    return indices,[pool[i] for i in indices]
