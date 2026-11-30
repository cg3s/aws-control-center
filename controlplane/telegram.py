import json
import os
import re
from dataclasses import dataclass
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from fastapi import HTTPException
from pydantic import Field
from .models import Strict


class Channel(Strict):
    chat_id: str = Field(pattern=r'^(@[A-Za-z0-9_]{5,32}|-?[0-9]{1,20})$')
    token: str | None = Field(default=None, max_length=200, repr=False)


def credentials(web):
    with web.db() as c:
        row = c.execute("SELECT value FROM app_settings WHERE name='telegram_channel'").fetchone()
    if row:
        return json.loads(web.vault().decrypt(row['value']))
    prefix = 'AWSCC_TEST_TELEGRAM_' if web.LIVE_TEST else 'TELEGRAM_'
    return {'chat_id': os.getenv(prefix+'CHAT_ID',''), 'token': os.getenv(prefix+'BOT_TOKEN','')}


@dataclass
class Delivery:
    ok: bool
    error: str = ''
    retry_after: int = 0

    def __bool__(self):
        return self.ok


def deliver(web, message):
    config = credentials(web)
    if not config['token'] or not config['chat_id']:
        return Delivery(False,'尚未配置频道或 Bot Token')
    request = Request('https://api.telegram.org/bot'+config['token']+'/sendMessage',
                      data=urlencode({'chat_id':config['chat_id'],'text':message[:3000]}).encode(), method='POST')
    try:
        with urlopen(request, timeout=8) as response:
            ok = bool(json.load(response).get('ok'))
            return Delivery(ok,'' if ok else 'Telegram 未确认投递')
    except HTTPError as exc:
        try:
            retry = int(json.load(exc).get('parameters',{}).get('retry_after',0))
        except (AttributeError,ValueError,TypeError,OSError):
            retry = 0
        return Delivery(False,f'Telegram HTTP {exc.code}',retry)
    except (AttributeError, ValueError, OSError):
        return Delivery(False,'网络异常或回执丢失，重试可能重复投递')


def register(router, web):
    @router.get('/telegram/channel')
    def channel():
        config = credentials(web)
        return {'chat_id': config['chat_id'], 'configured': bool(config['chat_id'] and config['token'])}

    @router.post('/telegram/channel')
    def configure(data: Channel):
        token = data.token or credentials(web)['token']
        if not re.fullmatch(r'[0-9]+:[A-Za-z0-9_-]{20,}', token):
            raise HTTPException(400,'请输入有效的 Bot Token')
        encrypted = web.vault().encrypt(json.dumps({'chat_id':data.chat_id,'token':token}).encode())
        with web.db() as c:
            c.execute("INSERT OR REPLACE INTO app_settings VALUES('telegram_channel',?)",(encrypted,))
        return {'configured':True}

    @router.post('/telegram/channel/test')
    def test_message():
        result = deliver(web, 'AWS Control Center · 频道投递测试')
        if not result:
            retry = f'，请等待 {result.retry_after} 秒后重试' if result.retry_after else ''
            raise HTTPException(502,f'Telegram 投递失败（{result.error}）{retry}')
        return {'delivered':True}
