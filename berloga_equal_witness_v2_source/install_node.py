"""Use an existing supported Node, or install official Node 24 into this app only."""
import argparse
import hashlib
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tarfile

import httpx


def supported(path):
    try:return int(subprocess.check_output([str(path),'--version'],text=True,stderr=subprocess.DEVNULL).strip().lstrip('v').split('.')[0]) in (22,24,26)
    except Exception:return False


def main(root):
    private=root/'runtime/node24/bin/node'
    if private.is_file() and not private.is_symlink() and supported(private):return private
    current=shutil.which('node')
    if current and supported(current):return Path(current)
    arch={'x86_64':'x64','amd64':'x64','aarch64':'arm64','arm64':'arm64'}.get(platform.machine().lower())
    if platform.system()!='Linux' or not arch:raise RuntimeError('Установи Node.js 22+ для этой системы')
    directory=root/'runtime/node24';directory.mkdir(parents=True,exist_ok=True)
    if directory.is_symlink() or not directory.resolve().is_relative_to(root.resolve()):raise RuntimeError('Unexpected runtime path')
    print('Скачиваю официальный Node.js 24 LTS в каталог приложения; системный Node не заменяется.',file=sys.stderr)
    base='https://nodejs.org/dist/latest-v24.x/'
    with httpx.Client(timeout=60) as client:
        response=client.get(base+'SHASUMS256.txt');response.raise_for_status()
        matches=[]
        for line in response.text.splitlines():
            match=re.fullmatch(r'([a-f0-9]{64})\s+(node-v24\.\d+\.\d+-linux-'+arch+r'\.tar\.xz)',line.strip())
            if match:matches.append(match.groups())
        if len(matches)!=1:raise RuntimeError('Не найден однозначный официальный выпуск Node 24')
        expected,name=matches[0];download=directory/'.node-download.tmp';digest=hashlib.sha256()
        with client.stream('GET',base+name) as response:
            response.raise_for_status()
            with download.open('wb') as output:
                for block in response.iter_bytes():digest.update(block);output.write(block)
    if digest.hexdigest()!=expected:download.unlink(missing_ok=True);raise RuntimeError('Контрольная сумма Node не совпала')
    with tarfile.open(download) as archive:
        prefix=name.removesuffix('.tar.xz');member=archive.getmember(prefix+'/bin/node')
        if not member.isfile():raise RuntimeError('Неожиданный тип бинарного файла Node')
        private.parent.mkdir(parents=True,exist_ok=True);temporary=private.with_name('.node.tmp')
        with archive.extractfile(member) as source,temporary.open('wb') as output:shutil.copyfileobj(source,output)
        os.chmod(temporary,0o755);os.replace(temporary,private)
        (directory/'LICENSE').write_bytes(archive.extractfile(prefix+'/LICENSE').read())
    (directory/'SOURCE.txt').write_text(base+name+'\nSHA256 '+expected+'\n')
    download.unlink(missing_ok=True)
    if not supported(private):raise RuntimeError('Скачанный Node не запускается на этой системе')
    return private


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--root',type=Path,required=True);args=parser.parse_args()
    print(main(args.root))
