"""Preflight and file installation for the existing /opt/berloga-roll only."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil

FILES = ['roll_app.py', 'kick_automation.py', 'static/index.html', 'static/login.html',
         'static/studio.js', 'static/chat-admin.js', 'static/studio-v350.css',
         'static/studio-foundation.css', 'static/login-v350.css',
         'static/studio-v351.css', 'static/login-v351.css', 'static/studio-v360.css',
         'static/custom-wheel-core.js', 'static/custom-wheel.js', 'static/assets/mascots-live.svg', 'shared_wheels.py', 'static/wheel.html',
         'static/wheel-lists.js', 'static/public-wheel-runtime.js', 'static/studio-v370.css']
SOURCE = Path(__file__).resolve().parent

def sha(path):
    return hashlib.sha256(path.read_text(encoding='utf-8-sig').encode('utf-8')).hexdigest()

def preflight(target):
    if not (target / 'kick_roll.db').is_file():
        raise RuntimeError('Не найдена действующая база kick_roll.db')
    if 'STREAM STUDIO 3.9' in (target / 'static/index.html').read_text(encoding='utf-8'):
        raise RuntimeError('Версия 3.9 уже установлена. Повторный запуск не нужен.')
    bases=json.loads((SOURCE/'supported-bases.json').read_text(encoding='utf-8'))
    if not any(all((target/name).is_file() and sha(target/name)==expected
                   for name,expected in base.items()) for base in bases.values()):
        raise RuntimeError('Код отличается от известных v3.3.11–v3.8. Установка остановлена; файлы не менялись.')
    manifest = json.loads((SOURCE / 'update-sha256.json').read_text(encoding='utf-8'))
    for name in FILES:
        if sha(SOURCE / name) != manifest[name]:
            raise RuntimeError('Повреждён файл обновления: ' + name)
    for name in ('roll_app.py', 'kick_automation.py', 'shared_wheels.py'):
        compile((SOURCE / name).read_text(encoding='utf-8'), name, 'exec')

def install(target, backup):
    state = {}
    for name in FILES:
        dest = target / name
        state[name] = dest.exists()
        if dest.exists():
            saved = backup / name
            saved.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dest, saved)
    (backup / 'files.json').write_text(json.dumps(state), encoding='utf-8')
    for name in FILES:
        dest = target / name
        owner = dest.stat() if dest.exists() else (target / 'roll_app.py').stat()
        temporary = dest.with_name('.' + dest.name + '.v371')
        shutil.copyfile(SOURCE / name, temporary)
        os.chmod(temporary, 0o644)
        os.chown(temporary, owner.st_uid, owner.st_gid)
        os.replace(temporary, dest)

def restore(target, backup):
    state = json.loads((backup / 'files.json').read_text(encoding='utf-8'))
    for name, existed in state.items():
        dest = target / name
        if existed:
            owner = dest.stat() if dest.exists() else (target / 'roll_app.py').stat()
            shutil.copy2(backup / name, dest)
            os.chown(dest, owner.st_uid, owner.st_gid)
        else:
            dest.unlink(missing_ok=True)

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['check', 'install', 'restore','current'])
    parser.add_argument('--target', type=Path, default=Path('/opt/berloga-roll'))
    parser.add_argument('--backup', type=Path)
    args = parser.parse_args()
    try:
        if args.action == 'current':
            manifest=json.loads((SOURCE/'update-sha256.json').read_text(encoding='utf-8'))
            if not all((args.target/name).is_file() and sha(args.target/name)==manifest[name] for name in FILES):raise SystemExit(1)
            print('Site 3.9 is current')
        elif args.action == 'check':
            preflight(args.target)
            print('Preflight OK: поддерживаемая версия, архив, синтаксис')
        else:
            if args.target.resolve() != Path('/opt/berloga-roll').resolve():
                raise RuntimeError('Установка разрешена только в /opt/berloga-roll')
            if not args.backup or not args.backup.resolve().is_relative_to((args.target / 'backups').resolve()):
                raise RuntimeError('Резервная копия должна находиться внутри /opt/berloga-roll/backups')
            if args.action == 'install':
                install(args.target, args.backup)
            else:
                restore(args.target, args.backup)
    except Exception as error:
        raise SystemExit(str(error))
