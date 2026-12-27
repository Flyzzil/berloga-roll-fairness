#!/usr/bin/env bash
set -Eeuo pipefail
cd -- "$(dirname -- "$0")"
[[ $EUID -eq 0 ]] || { echo 'Запусти: sudo bash install.sh'; exit 1; }
root=/opt/berloga-roll
py="$root/.venv/bin/python"
[[ -x "$py" ]] || py="$root/venv/bin/python"
[[ -x "$py" ]] || { echo 'Не найден Python сайта'; exit 1; }
"$py" update.py check
echo 'Подготавливаю зависимости наблюдателя: RFC 8785 и Node.js.'
"$py" -m pip install --disable-pip-version-check 'rfc8785==0.1.4'
node_path=$("$py" install_node.py --root "$root")
export PATH="$(dirname -- "$node_path"):$PATH"
"$py" preflight.py
"$py" configure.py --root "$root"
backup_file=$(mktemp)
since=$(date --iso-8601=seconds)
rollback(){
 trap - ERR
 journalctl -u berloga-roll -u berloga-roll-observer --since "$since" --no-pager -n 60 || true
 systemctl stop berloga-roll || true
 systemctl stop berloga-roll-observer || true
 if [[ -s "$backup_file" ]]; then
  if ! "$py" update.py restore --root "$root" --backup "$(head -n 1 "$backup_file")"; then
   systemctl start berloga-roll-observer || true
   systemctl start berloga-roll || true
   echo 'Откат заблокирован: есть публичная незавершенная регистрация. Нужна проверка журнала.'
   exit 1
  fi
 fi
 systemctl disable berloga-roll-observer || true
 systemctl start berloga-roll
 echo 'Установка остановлена. Старый код восстановлен; базы, история и ключи не откатывались.'
 exit 1
}
trap rollback ERR
systemctl stop berloga-roll
"$py" update.py install --root "$root" > "$backup_file"
systemctl daemon-reload
systemctl enable --now berloga-roll-observer
systemctl restart berloga-roll-observer
"$py" - <<'PY'
import httpx,time,json
from pathlib import Path
expected=json.loads(Path('/opt/berloga-roll/reputation_data/witness-v2/wheel.json').read_text())['public_key']
for _ in range(60):
    try:
        r=httpx.get('http://127.0.0.1:8799/health',timeout=1)
        if r.status_code==200 and r.json().get('ready') and r.json().get('algorithm')=='berloga-equal-v2' and r.json().get('public_key')==expected:break
    except Exception:pass
    time.sleep(1)
else:raise SystemExit('Наблюдатель не подтвердил запуск')
PY
systemctl start berloga-roll
ready=0
for attempt in $(seq 1 60); do
 if systemctl is-active --quiet berloga-roll && journalctl -u berloga-roll --since "$since" --no-pager | grep -F 'EQUAL_ROLLS ready version=2' > /dev/null; then ready=1;break;fi
 sleep 1
done
[[ "$ready" == 1 ]]
trap - ERR
echo 'Готово: регистрация и проверки — @bearlogaroll, правило +15 секунд, равные шансы.'
echo 'Наблюдатель на этом же сервере: это не независимость от администратора сервера.'
echo 'Обнови сайт Ctrl+F5 и сначала проведи тестовый ролл из 3–5 участников.'
echo "Копия кода: $(head -n 1 "$backup_file")"
rm -f -- "$backup_file"
