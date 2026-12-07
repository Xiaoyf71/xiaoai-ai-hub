#!/usr/bin/env python3
"""migpt edge-tts 合成服务：POST /s/<secret>/synth {text} -> {url, ms}；GET /f/<secret>/<file> 供音箱拉流。
文件 10 分钟后自动清理。仅合成大模型正文，垫话仍走小爱原生。"""
import asyncio
import os
import secrets as pysecrets
import time

import edge_tts
from aiohttp import web

BASE = '/opt/tts-service'
FILES = os.path.join(BASE, 'files')
os.makedirs(FILES, exist_ok=True)
SECRET = open(os.path.join(BASE, 'secret.txt'), encoding='utf-8').read().strip()
VOICE = 'zh-CN-XiaoxiaoNeural'


async def synth(request):
    # 合成接口只允许本机与 Docker 内网调用（音箱拉文件走 /f/，不受此限）
    remote = request.remote or ''
    if not (remote.startswith('127.') or remote.startswith('172.17.')):
        return web.json_response({'error': 'forbidden'}, status=403)
    try:
        body = await request.json()
        text = (body.get('text') or '').strip()
        if not text or len(text) > 600:
            return web.json_response({'error': 'bad text'}, status=400)
        name = pysecrets.token_hex(8) + '.mp3'
        path = os.path.join(FILES, name)
        t0 = time.time()
        try:
            await edge_tts.Communicate(text, VOICE).save(path)
        except Exception:
            # 微软免费端点偶发 503（如 Invalid response status），短暂等待后重试一次，可显著降低回退率
            await asyncio.sleep(0.4)
            await edge_tts.Communicate(text, VOICE).save(path)
        ms = int((time.time() - t0) * 1000)
        # edge-tts 输出为 48kbps 恒定码率 MP3，文件大小可精确换算真实音频时长（供主程序按真实时长排唤醒）
        duration_ms = round(os.path.getsize(path) * 8 / 48)
        print(f'[tts] synth ok len={len(text)} ms={ms} dur={duration_ms} file={name}', flush=True)
        return web.json_response({'url': f'/f/{SECRET}/{name}', 'ms': ms, 'durationMs': duration_ms})
    except Exception as e:  # noqa: BLE001
        print(f'[tts] synth failed: {e}', flush=True)
        return web.json_response({'error': str(e)[:120]}, status=502)


async def serve_file(request):
    name = os.path.basename(request.match_info['name'])
    path = os.path.join(FILES, name)
    if not os.path.exists(path):
        return web.Response(status=404)
    return web.FileResponse(path)


async def sweeper(app):
    async def run():
        while True:
            now = time.time()
            for f in os.listdir(FILES):
                p = os.path.join(FILES, f)
                try:
                    if now - os.path.getmtime(p) > 600:
                        os.remove(p)
                except OSError:
                    pass
            await asyncio.sleep(60)

    asyncio.create_task(run())


app = web.Application()
app.router.add_post(f'/s/{SECRET}/synth', synth)
app.router.add_get(f'/f/{SECRET}/{{name}}', serve_file)
app.on_startup.append(sweeper)

if __name__ == '__main__':
    web.run_app(app, host='0.0.0.0', port=8091, print=None)
