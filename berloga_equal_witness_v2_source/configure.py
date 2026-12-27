"""Create same-host observer credentials privately; never print bot tokens/API keys."""
import argparse
import json
import os
from pathlib import Path
import pwd
import secrets
import shutil
import subprocess

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from observer_service import Telegram


def private(path,data,uid,gid):
    path.write_bytes(data);os.chmod(path,0o600);os.chown(path,uid,gid)


def main(root):
    helper=Path(subprocess.check_output(['systemctl','show','berloga-chat-helper','-p','WorkingDirectory','--value'],text=True).strip())
    if not helper.is_absolute() or helper==Path('/') or not (helper/'.env').is_file():raise RuntimeError('Не найден .env действующего HelperBerloga')
    user=subprocess.check_output(['systemctl','show','berloga-roll','-p','User','--value'],text=True).strip() or 'root'
    account=pwd.getpwnam(user);uid,gid=account.pw_uid,account.pw_gid
    node=shutil.which('node')
    if not node:raise RuntimeError('Node.js не найден')
    version=subprocess.check_output([node,'--version'],text=True).strip()
    if int(version.lstrip('v').split('.')[0])<18:raise RuntimeError('Нужен Node.js >=18')
    telegram=Telegram(helper/'.env','@bearlogaroll')
    me=telegram.call('getMe',{});chat=telegram.call('getChat',{'chat_id':'@bearlogaroll'})
    if chat.get('type')!='channel':raise RuntimeError('@bearlogaroll должен быть Telegram-каналом')
    member=telegram.call('getChatMember',{'chat_id':chat['id'],'user_id':me['id']})
    if member.get('status') not in ('creator','administrator') or (member.get('status')=='administrator' and not member.get('can_post_messages')):
        raise RuntimeError('Добавь HelperBerloga администратором @bearlogaroll с правом публикации')
    data=root/'reputation_data/witness-v2';data.mkdir(parents=True,exist_ok=True);os.chmod(data,0o700);os.chown(data,uid,gid)
    private(data/'telegram.env',('BOT_TOKEN='+telegram.token+'\n').encode(),uid,gid)
    if (data/'observer.json').exists():
        existing=json.loads((data/'observer.json').read_text());key=serialization.load_pem_private_key((data/'signing-key.pem').read_bytes(),password=None)
        api_key=existing['api_key']
    else:
        if (data/'signing-key.pem').exists():raise RuntimeError('Неполная конфигурация ключей: автоматическая перегенерация запрещена')
        key=Ed25519PrivateKey.generate();api_key=secrets.token_urlsafe(48)
        private(data/'signing-key.pem',key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()),uid,gid)
    public=key.public_key().public_bytes(serialization.Encoding.Raw,serialization.PublicFormat.Raw).hex()
    if (data/'observer.json').exists() and existing.get('public_key')!=public:
        raise RuntimeError('Открытый ключ не совпадает с сохраненным. Автоматическая смена ключа запрещена.')
    shared={'node':node,'math_script':str(root/'observer/math.mjs'),'api_key':api_key,'public_key':public}
    observer={**shared,'data_dir':str(data),'private_key':str(data/'signing-key.pem'),'helper_env':str(data/'telegram.env'),'channel':'@bearlogaroll'}
    wheel={**shared,'url':'http://127.0.0.1:8799'}
    private(data/'observer.json',json.dumps(observer).encode(),uid,gid);private(data/'wheel.json',json.dumps(wheel).encode(),uid,gid)
    (root/'static/observer-public-key.txt').write_text(public+'\n',encoding='utf-8');os.chmod(root/'static/observer-public-key.txt',0o644)
    unit=f'''[Unit]
Description=BERLOGA equal-chance observer (same-host)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User={user}
WorkingDirectory={root}
Environment=BERLOGA_OBSERVER_CONFIG={data/'observer.json'}
ExecStart={root/'.venv/bin/python'} {root/'observer_service.py'}
Restart=on-failure
RestartSec=5
UMask=0077
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
'''
    # Use the same interpreter as the existing site, including venv named 'venv'.
    site_python=root/'.venv/bin/python'
    if not site_python.exists():site_python=root/'venv/bin/python'
    unit=unit.replace(str(root/'.venv/bin/python'),str(site_python))
    Path('/etc/systemd/system/berloga-roll-observer.service').write_text(unit,encoding='utf-8')
    print('Проверено: @'+me.get('username','HelperBerloga')+' может публиковать в @bearlogaroll.')
    print('Открытый ключ наблюдателя (не секрет): '+public)


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--root',type=Path,default=Path('/opt/berloga-roll'));args=parser.parse_args()
    main(args.root)
