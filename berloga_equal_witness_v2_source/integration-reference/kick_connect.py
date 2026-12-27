"""Connect existing Bearloga Roll Control to official Kick chat webhook.

Does not modify the working roll_app.py or the database.
Usage:
 python kick_connect.py check
 python kick_connect.py subscribe
 python kick_connect.py status
"""
import asyncio
import os
import sys
from pathlib import Path
from urllib.parse import urlparse

import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / '.env')
API = 'https://api.kick.com/public/v1'
TOKEN_URL = 'https://id.kick.com/oauth/token'


def config():
    client_id = os.getenv('KICK_CLIENT_ID', '').strip()
    secret = os.getenv('KICK_CLIENT_SECRET', '').strip()
    slug = os.getenv('KICK_CHANNEL_SLUG', '').strip().removeprefix('@')
    if slug.startswith('https://kick.com/'):
        slug = urlparse(slug).path.strip('/').split('/')[0]
    broadcaster = os.getenv('KICK_BROADCASTER_ID', '').strip()
    if not client_id or not secret:
        raise ValueError('Заполни KICK_CLIENT_ID и KICK_CLIENT_SECRET в .env')
    if not slug and not broadcaster:
        raise ValueError('Заполни KICK_CHANNEL_SLUG (например, имя в ссылке kick.com/...) или KICK_BROADCASTER_ID')
    return client_id, secret, slug, broadcaster


async def request_json(client, method, url, **kwargs):
    try:
        rsp = await client.request(method, url, **kwargs)
    except httpx.RequestError as exc:
        raise RuntimeError(f'Сетевая ошибка: {exc}') from exc
    try:
        result = rsp.json()
    except ValueError:
        result = {'raw': rsp.text[:600]}
    if rsp.status_code >= 400:
        raise RuntimeError(f'{method} {url} -> HTTP {rsp.status_code}: {str(result)[:850]}')
    return result


async def main(mode):
    client_id, secret, slug, broadcaster = config()
    async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
        token_obj = await request_json(client, 'POST', TOKEN_URL, data={
            'grant_type': 'client_credentials', 'client_id': client_id, 'client_secret': secret})
        token = token_obj.get('access_token')
        if not token:
            raise RuntimeError('Kick не вернул app access token.')
        headers = {'Authorization': 'Bearer ' + token, 'Accept': 'application/json'}
        if slug:
            channel_result = await request_json(client, 'GET', API + '/channels', headers=headers, params={'slug': slug})
            channels = channel_result.get('data', [])
            if isinstance(channels, dict):
                channels = [channels]
            channel = next((c for c in channels if str(c.get('slug', '')).casefold() == slug.casefold()), None)
            if not channel:
                raise RuntimeError('Kick не нашёл канал ' + slug + '. Ответ: ' + str(channel_result)[:600])
            resolved_id = str(channel.get('broadcaster_user_id', '')).strip()
            if not resolved_id.isdigit():
                raise RuntimeError('Kick не вернул broadcaster_user_id в данных канала')
            if broadcaster and broadcaster != resolved_id:
                raise RuntimeError('KICK_BROADCASTER_ID в .env не совпадает с каналом: ' + broadcaster + ' != ' + resolved_id)
            broadcaster = resolved_id
        if not broadcaster.isdigit():
            raise RuntimeError('Нужен числовой KICK_BROADCASTER_ID')

        print(f'✅ Kick API доступен. Канал: {slug or "(по ID)"}, broadcaster ID: {broadcaster}')
        print('👉 Добавь/проверь в .env строку KICK_BROADCASTER_ID=' + broadcaster)
        if mode == 'check':
            print('Теперь подготовь HTTPS webhook и запусти: python kick_connect.py subscribe')
            return
        if mode == 'status':
            result = await request_json(client, 'GET', API + '/events/subscriptions', headers=headers,
                                        params={'broadcaster_user_id': int(broadcaster)})
            print('Текущие подписки:', str(result)[:2500])
            return
        if mode == 'subscribe':
            payload = {'broadcaster_user_id': int(broadcaster), 'method': 'webhook',
                       'events': [{'name': 'chat.message.sent', 'version': 1}]}
            result = await request_json(client, 'POST', API + '/events/subscriptions',
                                        headers=headers, json=payload)
            print('Ответ Kick:', str(result)[:2500])
            details = result.get('data')
            if isinstance(details, dict) and details.get('events'):
                for item in details['events']:
                    if item.get('error'):
                        print('⚠️ Kick вернул ошибку события:', item)
            print('Проверь доставку: после сообщения + в чате Kick обнови панель Roll Control.')


if __name__ == '__main__':
    mode = sys.argv[1] if len(sys.argv) > 1 else 'check'
    if mode not in {'check', 'status', 'subscribe'}:
        raise SystemExit('Использование: python kick_connect.py check | status | subscribe')
    try:
        asyncio.run(main(mode))
    except (ValueError, RuntimeError) as error:
        print('\n❌', error)
        raise SystemExit(1)
