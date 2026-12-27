"""Version-checked source migration. Secrets stay in reputation_data/witness-v2."""
import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import time

SOURCE=Path(__file__).resolve().parent
MARKER='# BERLOGA EQUAL OBSERVER V2'
OLD_HOOK='\n\n# BERLOGA PUBLIC FAIR ROLLS V1\nfrom fair_rolls import install as _install_public_fair_rolls\npublic_fair_rolls = _install_public_fair_rolls(globals())\n'
HOOK='\n\n'+MARKER+'\nfrom equal_rolls import install as _install_equal_rolls\nequal_rolls = _install_equal_rolls(globals())\n'
HTML=('static/index.html','static/wheel.html')


def sha(path):return hashlib.sha256(path.read_bytes()).hexdigest()


def changes(target):
    manifest=json.loads((SOURCE/'checksums.json').read_text(encoding='utf-8'));supported=json.loads((SOURCE/'supported.json').read_text(encoding='utf-8'))
    for name,value in manifest['files'].items():
        if sha(SOURCE/name)!=value:raise ValueError('РџРѕРІСЂРµР¶РґРµРЅ С„Р°Р№Р» РїР°РєРµС‚Р°: '+name)
    app=(target/'roll_app.py').read_text(encoding='utf-8-sig')
    if MARKER in app:raise ValueError('РќР°Р±Р»СЋРґР°С‚РµР»СЊ v2 СѓР¶Рµ СѓСЃС‚Р°РЅРѕРІР»РµРЅ. РљР»СЋС‡Рё Рё РёСЃС‚РѕСЂРёСЏ РЅРµ РёР·РјРµРЅРµРЅС‹.')
    if '# BERLOGA PUBLIC FAIR ROLLS V1' in app:
        if app.count(OLD_HOOK)!=1:raise ValueError('РќРµРёР·РІРµСЃС‚РЅС‹Р№ Р±Р»РѕРє СЃС‚Р°СЂРѕРіРѕ РјРµС…Р°РЅРёР·РјР° РїСЂРѕРІРµСЂРєРё')
        app=app.replace(OLD_HOOK,'')
    definitions={n.name:ast.dump(n) for n in ast.parse(app).body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef))}
    reference=ast.parse((SOURCE/'integration-reference/roll_app.py').read_text(encoding='utf-8-sig'))
    expected_definitions={n.name:ast.dump(n) for n in reference.body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef))}
    for name in supported['functions']:
        value=expected_definitions[name]
        if (definitions.get(name) or '').replace(', type_params=[]','')!=value.replace(', type_params=[]',''):raise ValueError('Р¤СѓРЅРєС†РёСЏ РѕС‚Р»РёС‡Р°РµС‚СЃСЏ РѕС‚ РІС‹РґР°РЅРЅРѕР№ РІРµСЂСЃРёРё: '+name)
    for name,value in supported['client'].items():
        if hashlib.sha256((target/'static'/name).read_text(encoding='utf-8-sig').encode()).hexdigest()!=value:
            raise ValueError('РљР»РёРµРЅС‚СЃРєРёР№ С„Р°Р№Р» РёР·РјРµРЅРµРЅ: '+name)
    with sqlite3.connect((target/'kick_roll.db').resolve().as_uri()+'?mode=ro',uri=True) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='fair_rolls_v1'").fetchone():
            if db.execute("SELECT 1 FROM fair_rolls_v1 WHERE status IN('prepared','publishing','announced','beacon_ready') LIMIT 1").fetchone():
                raise ValueError('РЎРЅР°С‡Р°Р»Р° Р·Р°РІРµСЂС€РёС‚Рµ/СЂР°Р·Р±РµСЂРёС‚Рµ РЅРµР·Р°РІРµСЂС€РµРЅРЅС‹Рµ С„РёРєСЃР°С†РёРё СЃС‚Р°СЂРѕРіРѕ v1')
    result={'roll_app.py':(app+HOOK).encode()}
    for name in HTML:
        text=(target/name).read_text(encoding='utf-8-sig')
        if hashlib.sha256(text.encode()).hexdigest() not in supported['html'][name]:raise ValueError('РќРµРёР·РІРµСЃС‚РЅР°СЏ РІРµСЂСЃРёСЏ СЂР°Р·РјРµС‚РєРё: '+name)
        text,count=re.subn(r'/static/custom-wheel-core\.js\?v=\d+','/static/custom-wheel-equal-core-v2.js?v=2',text)
        if count!=1:raise ValueError('РќРµ РЅР°Р№РґРµРЅРѕ РїРѕРґРєР»СЋС‡РµРЅРёРµ СЏРґСЂР° СЃРІРѕРµРіРѕ РєРѕР»РµСЃР°')
        text,count=re.subn(r'/static/custom-wheel(?:-verified-v1)?\.js\?v=\d+','/static/custom-wheel-equal-v2.js?v=2',text)
        if count!=1:raise ValueError('РќРµ РЅР°Р№РґРµРЅРѕ РїРѕРґРєР»СЋС‡РµРЅРёРµ СЃРІРѕРµРіРѕ РєРѕР»РµСЃР°')
        text=re.sub(r'<!-- BERLOGA FAIR UI V1 -->\s*<script defer src="/static/fair-ui\.js\?v=1"></script>\s*','',text)
        text=text.replace('</head>','<!-- BERLOGA EQUAL UI V2 -->\n<script defer src="/static/equal-ui-v2.js?v=2"></script>\n</head>')
        replacements={
          'РџРѕРІС‚РѕСЂСЏР№ РЅРёРє, С‡С‚РѕР±С‹ СѓРІРµР»РёС‡РёС‚СЊ РµРіРѕ С€Р°РЅСЃ.':'РљР°Р¶РґС‹Р№ РЅРёРє СѓС‡Р°СЃС‚РІСѓРµС‚ РѕРґРёРЅ СЂР°Р·. РџРѕРІС‚РѕСЂС‹ РёСЃРєР»СЋС‡Р°СЋС‚СЃСЏ.',
          'РџРѕРІС‚РѕСЂС‹ СѓРІРµР»РёС‡РёРІР°СЋС‚ С€Р°РЅСЃ РЅРёРєР°.':'РџРѕРІС‚РѕСЂС‹ РЅРµ СѓРІРµР»РёС‡РёРІР°СЋС‚ С€Р°РЅСЃ: РѕРґРёРЅ РЅРёРє вЂ” РѕРґРЅР° РїРѕР·РёС†РёСЏ.',
          'РџРѕРІС‚РѕСЂСЏР№ РЅРёРє':'РљР°Р¶РґС‹Р№ РЅРёРє РѕРґРёРЅ СЂР°Р·',
          'РћРґРЅР° СЃС‚СЂРѕРєР° вЂ” РѕРґРёРЅ СЃРµРєС‚РѕСЂ':'РћРґРёРЅ СѓС‡Р°СЃС‚РЅРёРє вЂ” РѕРґРЅР° РїРѕР·РёС†РёСЏ',
          'РЁР°РЅСЃ: РµРіРѕ СЃРµРєС‚РѕСЂС‹ / РІСЃРµ СЃРµРєС‚РѕСЂС‹.':'РЁР°РЅСЃ РєР°Р¶РґРѕРіРѕ: 1 / С‡РёСЃР»Рѕ СѓС‡Р°СЃС‚РЅРёРєРѕРІ.'}
        for before,after in replacements.items():text=text.replace(before,after)
        result[name]=text.encode()
    for name in manifest['deploy']:
        path=target/name
        if path.is_symlink() or not path.resolve().is_relative_to(target.resolve()):raise ValueError('РќРµРѕР¶РёРґР°РЅРЅС‹Р№ РїСѓС‚СЊ')
        if path.exists() and name not in supported['existing']:
            raise ValueError('Р¤Р°Р№Р» РґРѕРїРѕР»РЅРµРЅРёСЏ СѓР¶Рµ СЃСѓС‰РµСЃС‚РІСѓРµС‚: '+name)
        if path.exists() and sha(path) not in supported['existing'].get(name,[]):
            raise ValueError('РќРµРёР·РІРµСЃС‚РЅР°СЏ РІРµСЂСЃРёСЏ РјРѕРґСѓР»СЏ: '+name)
        result[name]=(SOURCE/name).read_bytes()
    for name,data in result.items():
        if name.endswith('.py'):compile(data,name,'exec')
    return result


def install(target):
    files=changes(target);backup=target/'backups'/('equal-observer-v2-'+str(time.time_ns()));backup.mkdir(parents=True,mode=0o700)
    existed={name:(target/name).exists() for name in files}
    for name,present in existed.items():
        if present:
            dest=backup/name;dest.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(target/name,dest)
    (backup/'files.json').write_text(json.dumps(existed),encoding='utf-8');print(backup,flush=True)
    owner=(target/'roll_app.py').stat()
    # New modules/static files first, application hook last.
    for name in [n for n in files if n!='roll_app.py']+['roll_app.py']:
        path=target/name;path.parent.mkdir(parents=True,exist_ok=True);temporary=path.with_name('.'+path.name+'.equal.tmp')
        temporary.write_bytes(files[name]);os.chmod(temporary,owner.st_mode&0o777)
        if hasattr(os,'chown'):os.chown(temporary,owner.st_uid,owner.st_gid)
        os.replace(temporary,path)


def restore(target,backup):
    if not backup.resolve().is_relative_to((target/'backups').resolve()):raise ValueError('РќРµРёР·РІРµСЃС‚РЅР°СЏ РєРѕРїРёСЏ')
    if not (backup/'files.json').exists():return
    database=target/'reputation_data/witness-v2/observer.sqlite'
    if database.exists():
        with sqlite3.connect(database) as db:
            if db.execute("SELECT 1 FROM events WHERE state IN('publishing','registered','calculated','report_sending') LIMIT 1").fetchone():
                raise ValueError('Р•СЃС‚СЊ РЅРµР·Р°РІРµСЂС€РµРЅРЅР°СЏ РїСѓР±Р»РёС‡РЅР°СЏ СЂРµРіРёСЃС‚СЂР°С†РёСЏ v2: Р°РІС‚РѕРјР°С‚РёС‡РµСЃРєРёР№ РѕС‚РєР°С‚ Р·Р°РїСЂРµС‰РµРЅ')
    expected=set(json.loads((SOURCE/'checksums.json').read_text())['deploy'])|set(HTML)|{'roll_app.py'}
    for name,present in json.loads((backup/'files.json').read_text()).items():
        if name not in expected:raise ValueError('РќРµРёР·РІРµСЃС‚РЅС‹Р№ С„Р°Р№Р» РєРѕРїРёРё')
        if present:shutil.copy2(backup/name,target/name)
        else:(target/name).unlink(missing_ok=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('action',choices=['check','install','restore']);parser.add_argument('--root',type=Path,default=Path('/opt/berloga-roll'));parser.add_argument('--backup',type=Path);args=parser.parse_args()
    if args.action=='check':changes(args.root);print('РџСЂРѕРІРµСЂРµРЅРѕ: С‚РѕС‡РєРё РІС‹Р±РѕСЂР°/РєР»РёРµРЅС‚ СЃРѕРІРјРµСЃС‚РёРјС‹; РїРµСЂРµС…РѕРґ РЅР° СЂР°РІРЅС‹Рµ С€Р°РЅСЃС‹ РІРѕР·РјРѕР¶РµРЅ.')
    elif args.action=='install':install(args.root)
    else:restore(args.root,args.backup)
