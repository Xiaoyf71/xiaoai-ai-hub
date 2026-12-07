#!/usr/bin/env python3
"""wx-relay: 小爱音箱传声筒中继（方案 v2.4 §3.2/§3.3/§5）
- 手机网页上行（/m/<口令>，传声筒 + 记忆本两个 Tab），队列租约下发（/q/<口令>），容器失联看门狗。
- 下行推送除看门狗外一律由主进程 pushWx 完成：本服务只在 pending 响应里附带 notices。
- 看门狗走企业微信（读 /opt/migpt/secrets.json 的 WECOM_*），只发失联/恢复两类。
- 记忆本与主进程双写同一 notes.json：本服务每次请求现读、原子替换写回（mtime 解耦）。
"""
import asyncio
import hashlib
import ssl
import json
import os
import re
import time
import urllib.request
import urllib.parse
import email.utils
from collections import deque
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from aiohttp import web

BASE = '/opt/wx-relay'
PORT = 8092
TZ = ZoneInfo('Asia/Shanghai')
SECRET = open(os.path.join(BASE, 'secret.txt')).read().strip()
QUEUE_PATH = os.path.join(BASE, 'queue.jsonl')
ARCHIVE_PATH = os.path.join(BASE, 'archive.jsonl')
HISTORY_PATH = os.path.join(BASE, 'history.jsonl')
PEOPLE_PATH = os.path.join(BASE, 'people.json')
STATE_PATH = os.path.join(BASE, 'state.json')
NOTES_PATH = '/opt/migpt/data/notes.json'
MIGPT_SECRETS = '/opt/migpt/secrets.json'
LEASE_S = 60
# 看门狗节流：2026-12-05 为省 Server酱 额度定版；2026-12-07 企微无额度限制，恢复 v2.5 口径（每天 ≤3 条、恢复与告警配对），防抖动部分保留
WD_STALE_S = 180              # 心跳断超过 3 分钟判失联
WD_MIN_ALERT_INTERVAL = 7200  # 两次失联告警至少间隔 2 小时
WD_MAX_ALERTS_PER_DAY = 3     # 失联告警每天最多 3 条（2026-12-07 由 1 条恢复，企微无额度限制）
WD_STABLE_S = 300             # 心跳连续稳定 5 分钟才算真恢复（防抖动反复报；v10 由 10 分钟缩短）
DAY_EXPIRE_S = 2 * 3600
HELD_EXPIRE_S = 24 * 3600
OVERDUE_NOTICE_S = 900        # 留言待播超过 15 分钟未播出，提醒发信人一次（v10 由 30 分钟收紧，并覆盖日间立即播报件）
NIGHT_START = 21 * 60 + 30  # 21:30
NIGHT_END = 7 * 60          # 07:00

# ---------- pure helpers (unit-tested) ----------
def is_night(dt):
    t = dt.hour * 60 + dt.minute
    return t >= NIGHT_START or t < NIGHT_END

def deliver_at_in_night(ts):
    """预约时间是否落在夜间免打扰时段（21:30–07:00）。"""
    return is_night(datetime.fromtimestamp(ts, TZ))

def public_pending(entries):
    """待播列表的公开视图（所有人可见）：按创建时间排序，只带展示字段。"""
    return [{'id': e['id'], 'fromName': e['fromName'], 'text': e['text'],
             'at': e['at'], 'state': e['state'], 'deliverAt': e.get('deliverAt')}
            for e in sorted(entries, key=lambda x: x['at'])]

def history_append(hist, item, cap=30):
    return (list(hist) + [item])[-cap:]

def public_history(hist):
    def key(h):
        return max(h.get('replyAt') or 0, h.get('spokenAt') or 0, h.get('at') or 0)
    return [{'id': h['id'], 'fromName': h['fromName'], 'text': h['text'],
             'at': h['at'], 'spokenAt': h.get('spokenAt'), 'status': h['status'],
             'replyText': h.get('replyText'), 'replyAt': h.get('replyAt')}
            for h in sorted(hist, key=key, reverse=True)[:10]]

def _excerpt(text):
    t = (text or '').strip()
    return t[:20] + ('…' if len(t) > 20 else '')

def sweep(entries, now_ts):
    """过期归档：queued 超 2h（不分昼夜）、夜间 held 超 24h。返回 (kept, archived, notices)。"""
    kept, archived, notices = [], [], []
    for e in entries:
        dat = e.get('deliverAt')
        if dat:
            if now_ts < dat:
                kept.append(e)
            elif now_ts - dat > DAY_EXPIRE_S:
                archived.append(e)
                notices.append({'to': e['fromName'], 'title': '📭 留言未送达（已过期）',
                                'desp': f"「{_excerpt(e['text'])}」\n\n预约 {fmt_time(dat)} 的留言超过 2 小时未能播报，已归档至留言板历史。"})
            else:
                kept.append(e)
            continue
        age = now_ts - e['at']
        if e['state'] == 'held' and age > HELD_EXPIRE_S:
            archived.append(e)
            notices.append({'to': e['fromName'], 'title': '📭 留言已过期',
                            'desp': f"「{_excerpt(e['text'])}」\n\n你 {fmt_time(e['at'])} 的留言超过 24 小时未播报，已归档至留言板历史。"})
        elif e['state'] == 'queued' and age > DAY_EXPIRE_S:
            archived.append(e)
            notices.append({'to': e['fromName'], 'title': '📭 留言未送达（已过期）',
                            'desp': f"「{_excerpt(e['text'])}」\n\n你 {fmt_time(e['at'])} 的留言超过 2 小时未能播报，已归档至留言板历史。"})
        else:
            kept.append(e)
    return kept, archived, notices

def _overdue_reason(now_ts):
    """逾时原因按时段区分：夜间是免打扰硬锁，白天多为音箱忙或重启后尚未唤醒。"""
    if is_night(datetime.fromtimestamp(now_ts, TZ)):
        return '已进入夜间免打扰时段，暂时无法播报'
    return '可能客厅音箱正忙，或重启后尚未有人唤醒'

def overdue_notices(entries, now_ts):
    """留言播报延迟提醒（2026-12-07 定版；v10 收紧至 15 分钟并扩展日间立即播报件）：
    预约留言（deliverAt）到点后、日间立即播报留言（queued）发出后，超过
    OVERDUE_NOTICE_S 仍未播出，给发信人提醒一次（overdueNotified 打标落盘）。
    夜间 held 件不提醒（无固定目标时间，靠 24 小时过期通知兜底）。返回 (notices, changed)。"""
    notices = []
    changed = False
    for e in entries:
        if e.get('overdueNotified'):
            continue
        dat = e.get('deliverAt')
        if dat:
            if now_ts - dat >= OVERDUE_NOTICE_S:
                e['overdueNotified'] = True
                changed = True
                notices.append({'to': e['fromName'], 'title': '⏰ 留言播报延迟',
                                'desp': f"「{_excerpt(e['text'])}」\n\n预约 {fmt_time(dat)} 的留言已超过 15 分钟仍未播出，{_overdue_reason(now_ts)}。\n\n系统会继续尝试，到点超过 2 小时将自动过期。"})
        elif e.get('state') == 'queued' and now_ts - e['at'] >= OVERDUE_NOTICE_S:
            e['overdueNotified'] = True
            changed = True
            notices.append({'to': e['fromName'], 'title': '⏰ 留言播报延迟',
                            'desp': f"「{_excerpt(e['text'])}」\n\n你 {fmt_time(e['at'])} 的留言已超过 15 分钟仍未播出，{_overdue_reason(now_ts)}。\n\n系统会继续尝试，超过 2 小时将自动过期。"})
    return notices, changed

def pick_deliverable(entries, now_ts, night, last_turn_ts=0):
    """最旧的一条可下发留言（夜间硬锁一律不下发；租约未到期的跳过）。
    夜间暂存（held）另须满足：当天 07:00 之后家里有人开口说过话（last_turn_ts），
    且那次开口晚于本条留言的创建时间——07:00 整不会自动播报。"""
    if night:
        return None
    morning = datetime.fromtimestamp(now_ts, TZ).replace(hour=7, minute=0, second=0, microsecond=0).timestamp()
    for e in sorted(entries, key=lambda x: x['at']):
        if e.get('deliverAt') and e['deliverAt'] > now_ts:
            continue
        if e.get('state') == 'held' and not (last_turn_ts >= morning and last_turn_ts > e['at']):
            continue
        if e.get('inflightUntil', 0) <= now_ts:
            return e
    return None

def prune_rate_dicts(now_ts):
    """清理爆破/限流计数：窗口外的计数丢弃，空桶删键，防字典无界增长。"""
    for d in (code_miss, rate_ip):
        for ip in list(d.keys()):
            dq = d[ip]
            while dq and now_ts - dq[0] > 900:
                dq.popleft()
            if not dq:
                del d[ip]


def decide_watchdog(state, now_ts):
    """看门狗状态机（纯函数）：返回 (action, new_state)，action ∈ 'alert'/'recover'/None。
    仅在见过首次心跳后布防。心跳断 >3 分钟进入故障：受「距上次告警 ≥2 小时」与
    「每天 ≤3 条」约束才发告警，超限的故障静默登记；心跳恢复后须连续稳定 5 分钟
    才结案；结案时只要本次故障发过告警，就发一条恢复通知（与告警配对，不设每日上限）。"""
    last = state.get('lastPollAt')
    if not last:
        return None, state
    ns = dict(state)
    day = datetime.fromtimestamp(now_ts, TZ).strftime('%Y-%m-%d')
    if ns.get('wdDay') != day:
        ns['wdDay'] = day
        ns['wdAlertsDay'] = 0
    stale = now_ts - last > WD_STALE_S
    if stale:
        ns['wdHealthySince'] = None
        if not ns.get('wdIncidentHandled'):
            ns['wdIncidentHandled'] = True
            ns['wdOutageStart'] = last
            last_alert = ns.get('wdAlertSentAt')
            interval_ok = last_alert is None or (now_ts - last_alert) >= WD_MIN_ALERT_INTERVAL
            cap_ok = ns.get('wdAlertsDay', 0) < WD_MAX_ALERTS_PER_DAY
            ns['wdIncidentAlerted'] = bool(interval_ok and cap_ok)
            if ns['wdIncidentAlerted']:
                ns['wdAlertSentAt'] = now_ts
                ns['wdAlertsDay'] = ns.get('wdAlertsDay', 0) + 1
                return 'alert', ns
        return None, ns
    # 心跳新鲜
    if ns.get('wdIncidentHandled'):
        if ns.get('wdHealthySince') is None:
            ns['wdHealthySince'] = now_ts
            return None, ns
        if now_ts - ns['wdHealthySince'] >= WD_STABLE_S:
            alerted = ns.get('wdIncidentAlerted')
            ns['wdIncidentHandled'] = False
            ns['wdIncidentAlerted'] = False
            ns['wdHealthySince'] = None
            ns['wdOutageStart'] = None
            if alerted:
                return 'recover', ns
        return None, ns
    return None, ns

def fmt_time(ts):
    return datetime.fromtimestamp(ts, TZ).strftime('%m-%d %H:%M')

# ---------- notes（与 config.js NOTES-PURE 同逻辑的 Python 移植） ----------
NOTE_SENSITIVE_RE = re.compile(r'(密码|验证码|银行卡号|身份证号)')
NOTE_POS_RE = re.compile(r'(放|停|塞|搁|藏|丢|在|是)')

def is_sensitive_note(text):
    if NOTE_SENSITIVE_RE.search(text):
        return True
    return re.search(r'\d{10,}', re.sub(r'[\s-]', '', text)) is not None

def extract_note_key(text):
    t = re.sub(r'^(?:我)?把', '', text or '')
    m = NOTE_POS_RE.search(t)
    if not m or m.start() == 0:
        return None
    return t[:m.start()] or None

def dedupe_key_of(key):
    return re.sub(r'^我的', '', key) if key else None

def now_str():
    return datetime.now(TZ).strftime('%Y-%m-%d %H:%M:%S')

def load_notes():
    try:
        if os.path.exists(NOTES_PATH):
            return json.load(open(NOTES_PATH, encoding='utf8'))
    except Exception as e:
        log(f'notes load failed: {e}')
    return {'notes': []}

def save_notes(book):
    os.makedirs(os.path.dirname(NOTES_PATH), exist_ok=True)
    tmp = NOTES_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf8') as f:
        json.dump(book, f, ensure_ascii=False, indent=2)
    os.replace(tmp, NOTES_PATH)
    os.chmod(NOTES_PATH, 0o600)

def apply_note_write(book, content, ts):
    """与 config.js applyNoteWrite 同语义：同 dedupeKey 更新（保留 prevText），否则新增。"""
    key = extract_note_key(content)
    dk = dedupe_key_of(key)
    existing = None
    if dk:
        for n in book['notes']:
            if n.get('key') and dedupe_key_of(n['key']) == dk:
                existing = n
                break
    if existing:
        prev_text = existing['text']
        existing['prevText'] = prev_text
        existing['prevAt'] = existing['updatedAt']
        existing['text'] = content
        existing['key'] = key
        existing['updatedAt'] = ts
        return {'action': 'updated', 'note': existing}
    nid = max([n.get('id', 0) for n in book['notes']], default=0) + 1
    note = {'id': nid, 'text': content, 'key': key,
            'createdAt': ts, 'updatedAt': ts, 'prevText': None, 'prevAt': None}
    book['notes'].append(note)
    return {'action': 'created', 'note': note}

# ---------- state ----------
def load_jsonl(path):
    out = []
    if os.path.exists(path):
        for line in open(path, encoding='utf8'):
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out

def save_jsonl(path, rows):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf8') as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + '\n')
    os.replace(tmp, path)
    os.chmod(path, 0o600)

def load_state():
    if os.path.exists(STATE_PATH):
        return json.load(open(STATE_PATH, encoding='utf8'))
    return {'lastPollAt': None}

def save_state(st):
    tmp = STATE_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf8') as f:
        json.dump(st, f)
    os.replace(tmp, STATE_PATH)
    os.chmod(STATE_PATH, 0o600)

entries = load_jsonl(QUEUE_PATH)
history = load_jsonl(HISTORY_PATH)[-30:]
state = load_state()
_last_state_save = 0.0
people = json.load(open(PEOPLE_PATH, encoding='utf8')) if os.path.exists(PEOPLE_PATH) else []
rate_ip = {}
rate_global = deque()
code_miss = {}

def code_miss_blocked(ip):
    now = time.time()
    dq = code_miss.setdefault(ip, deque())
    while dq and now - dq[0] > 600:
        dq.popleft()
    return len(dq) >= 30

def code_miss_hit(ip):
    code_miss.setdefault(ip, deque()).append(time.time())

def log(msg):
    print(f"[{datetime.now(TZ).strftime('%H:%M:%S')}] {msg}", flush=True)

_wecom_token_cache = {'token': '', 'exp': 0, 'fp': ''}

def _wecom_cfg():
    try:
        with open(MIGPT_SECRETS, encoding='utf8') as f:
            d = json.load(f)
        users = d.get('WECOM_USERS') or {}
        return {
            'corpid': d.get('WECOM_CORPID'), 'secret': d.get('WECOM_SECRET'),
            'agentid': d.get('WECOM_AGENTID'),
            'self_userid': users.get('我') or next(iter(users.values()), None),
        }
    except Exception:
        return {}

def _wecom_token(cfg):
    now = time.time()
    fp = (cfg.get('corpid') or '') + '|' + (cfg.get('secret') or '')
    if _wecom_token_cache.get('fp') != fp:
        _wecom_token_cache.update({'token': '', 'exp': 0, 'fp': fp})
    if _wecom_token_cache['token'] and now < _wecom_token_cache['exp']:
        return _wecom_token_cache['token']
    url = ('https://qyapi.weixin.qq.com/cgi-bin/gettoken?corpid=' +
           urllib.parse.quote(cfg['corpid']) + '&corpsecret=' + urllib.parse.quote(cfg['secret']))
    r = json.load(urllib.request.urlopen(url, timeout=10))
    if r.get('errcode') == 0 and r.get('access_token'):
        _wecom_token_cache['token'] = r['access_token']
        _wecom_token_cache['exp'] = now + max(60, int(r.get('expires_in', 7200)) - 300)
        return r['access_token']
    return ''

def _wecom_send_once(cfg, token, content):
    body = json.dumps({'touser': cfg['self_userid'], 'msgtype': 'text',
                       'agentid': int(cfg['agentid']),
                       'text': {'content': content}}).encode()
    req = urllib.request.Request(
        f'https://qyapi.weixin.qq.com/cgi-bin/message/send?access_token={token}',
        data=body, headers={'Content-Type': 'application/json'})
    return json.load(urllib.request.urlopen(req, timeout=10))

def watchdog_push(title, desp):
    # 主容器失联/恢复告警：2026-12-07 起改走企业微信（原 Server酱已停用）
    cfg = _wecom_cfg()
    if not (cfg.get('corpid') and cfg.get('secret') and cfg.get('agentid') and cfg.get('self_userid')):
        log('watchdog push skipped: no wecom cfg')
        return
    try:
        content = f"{title}\n{desp}" if title else desp
        token = _wecom_token(cfg)
        if not token:
            log('watchdog push failed: gettoken')
            return
        r = _wecom_send_once(cfg, token, content)
        if r.get('errcode') in (42001, 40014):
            _wecom_token_cache['token'] = ''
            _wecom_token_cache['exp'] = 0
            token = _wecom_token(cfg)
            if token:
                r = _wecom_send_once(cfg, token, content)
        ok = r.get('errcode') == 0 and not r.get('invaliduser')
        log(f"watchdog push errcode={r.get('errcode')} invaliduser={r.get('invaliduser') or '-'} ok={ok} title={title}")
    except Exception as e:
        log(f'watchdog push failed: {e}')

# ---------- handlers ----------
def check_secret(req):
    return req.match_info.get('secret') == SECRET

def find_person_by_token(plist, token):
    if not token:
        return None
    for p in plist:
        if p.get('token') and p['token'] == token:
            return p
    return None

def locked_person(req):
    token = req.match_info.get('ptoken')
    if token is None:
        return None
    return find_person_by_token(people, token)

def ptoken_invalid(req):
    return req.match_info.get('ptoken') is not None and locked_person(req) is None

def find_person_by_code(plist, code):
    if not code:
        return None
    for p in plist:
        if p.get('code') and p['code'] == code:
            return p
    return None

SHARED_CODE_PATH = os.path.join(BASE, 'shared-code.txt')

def shared_code_value():
    try:
        return open(SHARED_CODE_PATH).read().strip() or None
    except Exception:
        return None

def resolve_code(req):
    code = req.match_info.get('code')
    if code is None:
        return None, None
    person = find_person_by_code(people, code)
    if person:
        return 'person', person
    if shared_code_value() and code == shared_code_value():
        return 'shared', None
    return None, None

def code_invalid(req):
    return req.match_info.get('code') is not None and resolve_code(req)[0] is None

def ip_allowed(req):
    ip = req.remote or ''
    return ip.startswith('127.') or ip.startswith('172.17.')

PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="format-detection" content="telephone=no">
<meta name="theme-color" content="#F6F3ED" media="(prefers-color-scheme: light)">
<meta name="theme-color" content="#151412" media="(prefers-color-scheme: dark)">
<title>家里留言板 · 客厅小爱音箱</title>
<style>
  [hidden] { display: none !important; }
  :root {
    --bg: #F6F3ED;
    --bg-accent: radial-gradient(120% 55% at 50% 0%, rgba(22, 152, 89, 0.08) 0%, rgba(246, 243, 237, 0) 70%);
    --surface: #FFFFFF;
    --surface-soft: #FAF8F4;
    --surface-subtle: #EFEAE1;
    --surface-hover: #EAE3D7;
    --border: rgba(84, 68, 48, 0.10);
    --border-strong: rgba(84, 68, 48, 0.18);

    --text: #1D1A17;
    --text-secondary: #574F46;
    --text-muted: #847A6E;

    --primary: #158F54;
    --primary-2: #19A462;
    --primary-active: #0F7343;
    --primary-soft: #E8F6EE;
    --primary-border: #B6E3C9;
    --primary-text: #0E693D;

    --amber: #D97706;
    --amber-soft: #FEF6E6;
    --amber-border: #F5D49B;
    --amber-text: #9A5506;

    --info: #2563EB;
    --info-soft: #EEF4FF;
    --info-border: #C5DBFC;
    --info-text: #1D4F91;

    --danger: #C82830;
    --danger-soft: #FDF0F0;
    --danger-border: #F4C3C6;
    --danger-text: #A61C24;

    --shadow-xs: 0 1px 2px rgba(45, 34, 20, 0.04);
    --shadow-sm: 0 4px 14px rgba(45, 34, 20, 0.055), 0 1px 2px rgba(45, 34, 20, 0.04);
    --shadow-md: 0 10px 28px rgba(45, 34, 20, 0.09), 0 2px 6px rgba(45, 34, 20, 0.04);
    --shadow-primary: 0 8px 20px rgba(21, 143, 84, 0.24), 0 2px 6px rgba(21, 143, 84, 0.16);
    --shadow-toast: 0 12px 30px rgba(22, 18, 14, 0.22);

    --radius-sm: 10px;
    --radius-md: 14px;
    --radius-lg: 20px;
    --radius-pill: 999px;

    --ease-spring: cubic-bezier(0.22, 1, 0.36, 1);
    --ease-tab: cubic-bezier(0.32, 0.72, 0, 1);
  }

  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #151412;
      --bg-accent: radial-gradient(120% 55% at 50% 0%, rgba(34, 178, 108, 0.12) 0%, rgba(21, 20, 18, 0) 70%);
      --surface: #211F1C;
      --surface-soft: #282521;
      --surface-subtle: #302C27;
      --surface-hover: #3A352F;
      --border: rgba(255, 244, 230, 0.08);
      --border-strong: rgba(255, 244, 230, 0.15);

      --text: #F4EFE8;
      --text-secondary: #C5BDB3;
      --text-muted: #93897E;

      --primary: #21A666;
      --primary-2: #28BA73;
      --primary-active: #198852;
      --primary-soft: rgba(33, 166, 102, 0.16);
      --primary-border: rgba(52, 211, 134, 0.30);
      --primary-text: #7BE2AE;

      --amber: #F59E0B;
      --amber-soft: rgba(245, 158, 11, 0.14);
      --amber-border: rgba(245, 158, 11, 0.34);
      --amber-text: #F7C76F;

      --info: #60A5FA;
      --info-soft: rgba(96, 165, 250, 0.14);
      --info-border: rgba(96, 165, 250, 0.30);
      --info-text: #93C5FD;

      --danger: #EF5350;
      --danger-soft: rgba(239, 83, 80, 0.14);
      --danger-border: rgba(239, 83, 80, 0.32);
      --danger-text: #FF9A9C;

      --shadow-xs: 0 1px 2px rgba(0, 0, 0, 0.25);
      --shadow-sm: 0 4px 16px rgba(0, 0, 0, 0.28);
      --shadow-md: 0 12px 32px rgba(0, 0, 0, 0.42);
      --shadow-primary: 0 8px 22px rgba(20, 130, 76, 0.34);
      --shadow-toast: 0 14px 36px rgba(0, 0, 0, 0.55);
    }
  }

  * {
    box-sizing: border-box;
    -webkit-tap-highlight-color: transparent;
  }

  html, body {
    margin: 0;
    padding: 0;
    background-color: var(--bg);
    background-image: var(--bg-accent);
    background-attachment: fixed;
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "HarmonyOS Sans SC", "MiSans", "Hiragino Sans GB", "Noto Sans CJK SC", "Microsoft YaHei", sans-serif;
    font-size: 16px;
    line-height: 1.55;
    -webkit-font-smoothing: antialiased;
    text-rendering: optimizeLegibility;
    min-height: 100%;
  }

  button, input, textarea, select {
    font-family: inherit;
    font-size: inherit;
    color: inherit;
  }

  .app {
    max-width: 520px;
    margin: 0 auto;
    padding-top: calc(14px + env(safe-area-inset-top));
    padding-left: calc(16px + env(safe-area-inset-left));
    padding-right: calc(16px + env(safe-area-inset-right));
    padding-bottom: calc(36px + env(safe-area-inset-bottom));
  }

  /* ===== 顶部标题栏 ===== */
  .header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    margin-bottom: 14px;
  }

  .brand {
    display: flex;
    align-items: center;
    gap: 11px;
    min-width: 0;
  }

  .brand-badge {
    width: 42px;
    height: 42px;
    border-radius: 14px;
    background: linear-gradient(145deg, var(--primary-2), var(--primary));
    color: #FFFFFF;
    display: flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
    box-shadow: 0 6px 14px rgba(21, 143, 84, 0.24);
  }

  .brand-text {
    min-width: 0;
  }

  .brand-text h1 {
    margin: 0;
    font-size: 20px;
    font-weight: 700;
    letter-spacing: -0.01em;
    line-height: 1.22;
  }

  .live-status {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    margin-top: 3px;
    font-size: 13px;
    color: var(--text-muted);
    line-height: 1.2;
    max-width: 100%;
  }

  .live-status.night {
    color: var(--amber-text);
    font-weight: 500;
  }

  .pulse-dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: var(--primary);
    flex-shrink: 0;
    position: relative;
  }

  .pulse-dot::after {
    content: "";
    position: absolute;
    inset: -3px;
    border-radius: 50%;
    background: var(--primary);
    opacity: 0.32;
    animation: breathe 2.4s ease-out infinite;
  }

  .pulse-dot.amber {
    background: var(--amber);
  }

  .pulse-dot.amber::after {
    background: var(--amber);
    animation: none;
    opacity: 0.2;
  }

  .pulse-dot.blue {
    background: var(--info);
  }

  .pulse-dot.blue::after {
    background: var(--info);
  }

  @keyframes breathe {
    0% { transform: scale(0.85); opacity: 0.42; }
    65% { transform: scale(1.75); opacity: 0; }
    100% { transform: scale(1.75); opacity: 0; }
  }

  /* 右上角身份胶囊 */
  .user-pill {
    display: inline-flex;
    align-items: center;
    gap: 7px;
    padding: 5px 12px 5px 6px;
    border-radius: var(--radius-pill);
    background: var(--surface);
    border: 1px solid var(--border-strong);
    box-shadow: var(--shadow-xs);
    flex-shrink: 0;
    position: relative;
  }

  .user-avatar {
    width: 26px;
    height: 26px;
    border-radius: 50%;
    background: var(--primary-soft);
    color: var(--primary-text);
    font-size: 13px;
    font-weight: 700;
    display: flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
  }

  .user-name {
    font-size: 14px;
    font-weight: 600;
    color: var(--text);
    max-width: 72px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .user-pill.multi {
    padding-right: 10px;
    cursor: pointer;
  }

  .user-pill select {
    position: absolute;
    inset: 0;
    opacity: 0;
    width: 100%;
    height: 100%;
    cursor: pointer;
  }

  .user-chevron {
    width: 14px;
    height: 14px;
    color: var(--text-muted);
    display: none;
  }

  .user-pill.multi .user-chevron {
    display: block;
  }

  /* ===== 顶部三合一滑动分段导航 ===== */
  .tabs-wrap {
    position: sticky;
    top: calc(8px + env(safe-area-inset-top));
    z-index: 30;
    margin-bottom: 14px;
  }

  .tabs {
    position: relative;
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    padding: 4px;
    background: rgba(239, 234, 225, 0.86);
    -webkit-backdrop-filter: blur(14px);
    backdrop-filter: blur(14px);
    border: 1px solid var(--border);
    border-radius: 16px;
    box-shadow: var(--shadow-xs);
  }

  @media (prefers-color-scheme: dark) {
    .tabs {
      background: rgba(42, 38, 34, 0.86);
    }
  }

  .tab-indicator {
    position: absolute;
    top: 4px;
    bottom: 4px;
    left: 4px;
    width: calc((100% - 8px) / 3);
    border-radius: 12px;
    background: var(--surface);
    box-shadow: 0 3px 10px rgba(34, 26, 16, 0.08), 0 1px 2px rgba(34, 26, 16, 0.04);
    transition: transform 0.30s var(--ease-tab);
    will-change: transform;
    pointer-events: none;
    z-index: 0;
  }

  @media (prefers-color-scheme: dark) {
    .tab-indicator {
      box-shadow: 0 3px 12px rgba(0, 0, 0, 0.36);
    }
  }

  .tabs[data-idx="0"] .tab-indicator { transform: translateX(0%); }
  .tabs[data-idx="1"] .tab-indicator { transform: translateX(100%); }
  .tabs[data-idx="2"] .tab-indicator { transform: translateX(200%); }

  .tab-btn {
    position: relative;
    z-index: 1;
    min-height: 44px;
    padding: 8px 4px;
    border: none;
    border-radius: 12px;
    background: transparent;
    color: var(--text-secondary);
    font-size: 15px;
    font-weight: 600;
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
    cursor: pointer;
    white-space: nowrap;
    transition: color 0.2s ease, transform 0.12s var(--ease-spring);
  }

  .tab-btn:active {
    transform: scale(0.96);
  }

  .tab-btn.on {
    color: var(--primary-text);
  }

  .tab-icon {
    width: 18px;
    height: 18px;
    flex-shrink: 0;
    transition: color 0.2s ease, transform 0.25s var(--ease-spring);
  }

  .tab-btn.on .tab-icon {
    color: var(--primary);
    transform: scale(1.06);
  }

  .tab-badge {
    min-width: 18px;
    height: 18px;
    padding: 0 5px;
    border-radius: var(--radius-pill);
    background: var(--amber);
    color: #FFFFFF;
    font-size: 11px;
    font-weight: 700;
    line-height: 18px;
    text-align: center;
    font-variant-numeric: tabular-nums;
  }

  .tab-badge[hidden] {
    display: none;
  }

  /* ===== 面板动效 ===== */
  .panel {
    animation: panelIn 0.28s var(--ease-spring) both;
  }

  .panel[hidden] {
    display: none;
  }

  @keyframes panelIn {
    from { opacity: 0; transform: translateY(8px); }
    to { opacity: 1; transform: translateY(0); }
  }

  @keyframes cardPop {
    from { opacity: 0; transform: translateY(10px) scale(0.99); }
    to { opacity: 1; transform: translateY(0) scale(1); }
  }

  /* ===== 通用卡片 ===== */
  .card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius-lg);
    padding: 16px;
    box-shadow: var(--shadow-sm);
    margin-bottom: 14px;
    transition: border-color 0.2s ease, box-shadow 0.2s ease;
  }

  .card-composer {
    padding: 16px;
  }

  .card-edit-active {
    border-color: var(--amber-border);
    box-shadow: 0 0 0 3px var(--amber-soft), var(--shadow-sm);
  }

  .card-pending {
    border-color: var(--amber-border);
    background: linear-gradient(180deg, var(--amber-soft) 0%, var(--surface) 54px);
    padding: 0;
    overflow: hidden;
  }

  .pending-toggle {
    width: 100%;
    min-height: 48px;
    padding: 11px 14px;
    border: none;
    background: transparent;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    cursor: pointer;
    text-align: left;
    transition: background-color 0.15s ease;
  }

  .pending-toggle:active {
    background: rgba(217, 119, 6, 0.08);
  }

  .pending-toggle-left {
    display: flex;
    align-items: center;
    gap: 8px;
    min-width: 0;
  }

  .pending-toggle-title {
    font-size: 14.5px;
    font-weight: 700;
    color: var(--amber-text);
    white-space: nowrap;
  }

  .pending-toggle-sub {
    font-size: 12.5px;
    color: var(--text-secondary);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .pending-toggle-right {
    display: inline-flex;
    align-items: center;
    gap: 4px;
    font-size: 12.5px;
    font-weight: 600;
    color: var(--amber-text);
    flex-shrink: 0;
  }

  .pending-chevron {
    width: 16px;
    height: 16px;
    transition: transform 0.24s var(--ease-spring);
  }

  .card-pending.open .pending-chevron {
    transform: rotate(180deg);
  }

  .pending-collapse {
    display: grid;
    grid-template-rows: 0fr;
    transition: grid-template-rows 0.26s var(--ease-spring);
  }

  .card-pending.open .pending-collapse {
    grid-template-rows: 1fr;
  }

  .pending-collapse-inner {
    overflow: hidden;
  }

  .hist-collapse {
    display: grid;
    grid-template-rows: 0fr;
    transition: grid-template-rows 0.26s var(--ease-spring);
  }

  .card-hist.older-open .hist-collapse {
    grid-template-rows: 1fr;
  }

  .card-hist.older-open .pending-chevron {
    transform: rotate(180deg);
  }

  .hist-older-toggle {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    width: 100%;
    margin-top: 10px;
    padding: 10px 12px;
    background: var(--surface-soft);
    border: 1px solid var(--border);
    border-radius: 12px;
    color: var(--text-muted);
    font-size: 13px;
    cursor: pointer;
  }

  .older-list {
    border-top: 1px solid var(--border);
    margin-top: 10px;
    padding-top: 4px;
  }

  .older-list .feed-item {
    opacity: 0.72;
  }

  .pending-list-pad {
    padding: 2px 16px 14px;
    border-top: 1px solid var(--amber-border);
    background: var(--surface);
  }

  .card-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    margin-bottom: 12px;
  }

  .card-title {
    margin: 0;
    font-size: 16.5px;
    font-weight: 700;
    color: var(--text);
    display: inline-flex;
    align-items: center;
    gap: 7px;
  }

  .card-title svg {
    width: 18px;
    height: 18px;
    color: var(--primary);
    flex-shrink: 0;
  }

  .card-title.amber svg {
    color: var(--amber);
  }

  .muted {
    font-size: 13px;
    color: var(--text-muted);
  }

  .count-pill {
    padding: 2px 9px;
    border-radius: var(--radius-pill);
    background: var(--surface-subtle);
    color: var(--text-secondary);
    font-size: 12.5px;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
  }

  .count-pill.amber {
    background: var(--amber-soft);
    color: var(--amber-text);
    border: 1px solid var(--amber-border);
  }

  /* ===== 夜间温馨提醒条（仅夜间在输入卡内展示） ===== */
  .night-strip {
    display: flex;
    align-items: flex-start;
    gap: 8px;
    padding: 10px 12px;
    border-radius: var(--radius-md);
    background: var(--amber-soft);
    border: 1px solid var(--amber-border);
    color: var(--amber-text);
    font-size: 13.5px;
    font-weight: 500;
    line-height: 1.45;
    margin-bottom: 12px;
  }

  .night-strip[hidden] {
    display: none;
  }

  .night-strip svg {
    width: 17px;
    height: 17px;
    flex-shrink: 0;
    margin-top: 2px;
  }

  /* ===== 文本输入域 ===== */
  .input-box {
    position: relative;
    border-radius: 16px;
    background: var(--surface-soft);
    border: 1.5px solid var(--border-strong);
    transition: border-color 0.18s ease, box-shadow 0.18s ease, background-color 0.18s ease;
  }

  .input-box:focus-within {
    border-color: var(--primary);
    background: var(--surface);
    box-shadow: 0 0 0 3.5px var(--primary-soft);
  }

  textarea.control {
    display: block;
    width: 100%;
    min-height: 98px;
    max-height: 220px;
    padding: 13px 14px 8px;
    border: none;
    background: transparent;
    color: var(--text);
    font-size: 17px;
    line-height: 1.55;
    resize: none;
    outline: none;
  }

  textarea.control.note-input {
    min-height: 82px;
  }

  textarea.control::placeholder {
    color: var(--text-muted);
  }

  .input-foot {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 4px 12px 9px 14px;
    gap: 8px;
  }

  .input-hint {
    font-size: 12.5px;
    color: var(--text-muted);
    display: inline-flex;
    align-items: center;
    gap: 4px;
  }

  .input-meta-right {
    display: inline-flex;
    align-items: center;
    gap: 8px;
  }

  .char-count {
    font-size: 12.5px;
    color: var(--text-muted);
    font-variant-numeric: tabular-nums;
  }

  .char-count.near-limit {
    color: var(--amber-text);
    font-weight: 600;
  }

  .clear-pill {
    border: none;
    padding: 4px 9px;
    border-radius: var(--radius-pill);
    background: var(--surface-subtle);
    color: var(--text-secondary);
    font-size: 12.5px;
    font-weight: 500;
    cursor: pointer;
    transition: background-color 0.15s ease, transform 0.12s var(--ease-spring);
  }

  .clear-pill:active {
    transform: scale(0.94);
    background: var(--surface-hover);
  }

  .clear-pill[hidden] {
    display: none;
  }

  /* ===== 快捷短语 & 播报时间条 ===== */
  .sub-block {
    margin-top: 12px;
  }

  .sub-label {
    font-size: 13px;
    font-weight: 600;
    color: var(--text-muted);
    margin: 0 0 8px;
    display: flex;
    align-items: center;
    gap: 5px;
  }

  .sub-label svg {
    width: 14px;
    height: 14px;
  }

  .chip-scroll {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
  }

  .chip-btn,
  .time-chip {
    min-height: 36px;
    padding: 6px 13px;
    border: 1px solid var(--border-strong);
    border-radius: var(--radius-pill);
    background: var(--surface-soft);
    color: var(--text-secondary);
    font-size: 14px;
    font-weight: 500;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 5px;
    cursor: pointer;
    transition: background-color 0.16s ease, border-color 0.16s ease, color 0.16s ease, transform 0.12s var(--ease-spring);
  }

  .chip-btn:active,
  .time-chip:active {
    transform: scale(0.95);
  }

  .chip-btn.picked,
  .time-chip.picked {
    background: var(--primary-soft);
    border-color: var(--primary);
    color: var(--primary-text);
    font-weight: 600;
  }

  .time-pick-wrap {
    margin-top: 10px;
    padding: 10px 12px;
    border-radius: var(--radius-md);
    background: var(--surface-soft);
    border: 1px solid var(--border);
    animation: panelIn 0.2s var(--ease-spring);
  }

  .time-pick-wrap[hidden] {
    display: none;
  }

  #timePick {
    width: 100%;
    min-height: 44px;
    padding: 8px 12px;
    border-radius: var(--radius-sm);
    border: 1.5px solid var(--border-strong);
    background: var(--surface);
    color: var(--text);
    font-size: 16px;
    font-weight: 600;
    margin-bottom: 6px;
  }

  #timePick:focus {
    outline: none;
    border-color: var(--primary);
  }

  /* ===== 主次按钮 ===== */
  .btn-primary {
    width: 100%;
    min-height: 50px;
    padding: 12px 18px;
    border: none;
    border-radius: 15px;
    background: linear-gradient(180deg, var(--primary-2) 0%, var(--primary) 100%);
    color: #FFFFFF;
    font-size: 16.5px;
    font-weight: 700;
    letter-spacing: 0.015em;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 8px;
    cursor: pointer;
    box-shadow: var(--shadow-primary);
    transition: transform 0.14s var(--ease-spring), filter 0.15s ease, opacity 0.15s ease;
  }

  .btn-primary:active:not(:disabled) {
    transform: scale(0.98);
    filter: brightness(0.94);
  }

  .btn-primary:disabled {
    opacity: 0.65;
    cursor: not-allowed;
    box-shadow: none;
  }

  .btn-secondary {
    min-height: 48px;
    padding: 10px 15px;
    border: 1px solid var(--border-strong);
    border-radius: 14px;
    background: var(--surface-soft);
    color: var(--text-secondary);
    font-size: 15px;
    font-weight: 600;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
    cursor: pointer;
    transition: background-color 0.15s ease, transform 0.12s var(--ease-spring);
  }

  .btn-secondary:active {
    transform: scale(0.96);
    background: var(--surface-subtle);
  }

  .btn-row {
    display: flex;
    gap: 10px;
    margin-top: 14px;
  }

  .btn-row .btn-primary {
    flex: 1;
  }

  /* ===== 状态提示条 ===== */
  .status-box {
    display: none;
    align-items: flex-start;
    gap: 9px;
    padding: 11px 13px;
    margin-top: 12px;
    border-radius: var(--radius-md);
    border: 1px solid transparent;
    font-size: 14.5px;
    font-weight: 600;
    line-height: 1.45;
  }

  .status-box.show {
    display: flex;
    animation: panelIn 0.2s var(--ease-spring);
  }

  .status-box svg {
    width: 19px;
    height: 19px;
    flex-shrink: 0;
    margin-top: 1px;
  }

  .status-box.loading { background: var(--info-soft); border-color: var(--info-border); color: var(--info-text); }
  .status-box.success { background: var(--primary-soft); border-color: var(--primary-border); color: var(--primary-text); }
  .status-box.held    { background: var(--amber-soft); border-color: var(--amber-border); color: var(--amber-text); }
  .status-box.error   { background: var(--danger-soft); border-color: var(--danger-border); color: var(--danger-text); }

  /* ===== 待播报 & 最近记录 ===== */
  .feed-item {
    padding: 12px 0;
    border-bottom: 1px solid var(--border);
    animation: cardPop 0.24s var(--ease-spring) both;
  }

  .feed-item:first-child { padding-top: 2px; }
  .feed-item:last-child  { padding-bottom: 2px; border-bottom: none; }

  .feed-top {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    margin-bottom: 6px;
  }

  .feed-sender {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    font-size: 13.5px;
    font-weight: 700;
    color: var(--text-secondary);
  }

  .sender-dot {
    width: 6px;
    height: 6px;
    border-radius: 50%;
    background: var(--primary);
  }

  .tag-pill {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    padding: 2px 9px;
    border-radius: var(--radius-pill);
    font-size: 12px;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
  }

  .tag-pill.replied { background: var(--primary-soft); color: var(--primary-text); }
  .tag-pill.waiting { background: var(--info-soft); color: var(--info-text); }
  .tag-pill.noreply { background: var(--surface-subtle); color: var(--text-muted); }
  .tag-pill.expired { background: var(--amber-soft); color: var(--amber-text); }
  .tag-pill.sched   { background: var(--amber-soft); color: var(--amber-text); border: 1px solid var(--amber-border); }

  .feed-body {
    font-size: 16px;
    color: var(--text);
    line-height: 1.5;
    word-break: break-word;
  }

  .feed-actions {
    display: flex;
    justify-content: flex-end;
    margin-top: 8px;
  }

  .reply-bubble {
    margin-top: 8px;
    padding: 9px 12px;
    border-radius: 12px;
    background: var(--primary-soft);
    border-left: 3px solid var(--primary);
    color: var(--primary-text);
    font-size: 14.5px;
    line-height: 1.5;
    word-break: break-word;
  }

  .reply-label {
    font-size: 12px;
    font-weight: 700;
    opacity: 0.85;
    display: block;
    margin-bottom: 2px;
  }

  .compact-empty {
    display: flex;
    align-items: center;
    gap: 8px;
    padding: 6px 2px 2px;
    color: var(--text-muted);
    font-size: 14px;
  }

  .compact-empty svg {
    width: 17px;
    height: 17px;
    opacity: 0.7;
    flex-shrink: 0;
  }

  /* 轻操作按钮 */
  .mini-btn {
    min-height: 36px;
    padding: 6px 12px;
    border-radius: var(--radius-pill);
    border: 1px solid var(--border-strong);
    background: var(--surface-soft);
    color: var(--text-secondary);
    font-size: 13.5px;
    font-weight: 600;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 5px;
    cursor: pointer;
    transition: background-color 0.14s ease, transform 0.12s var(--ease-spring);
  }

  .mini-btn svg {
    width: 15px;
    height: 15px;
  }

  .mini-btn:active:not(:disabled) {
    transform: scale(0.95);
    background: var(--surface-subtle);
  }

  .mini-btn:disabled {
    opacity: 0.55;
    cursor: not-allowed;
  }

  .mini-btn.danger {
    border-color: var(--danger-border);
    background: var(--danger-soft);
    color: var(--danger-text);
  }

  /* 底部极简说明 */
  .foot-note {
    text-align: center;
    font-size: 12.5px;
    color: var(--text-muted);
    padding: 4px 12px 0;
    line-height: 1.55;
  }

  /* ===== Tab 2: 记忆本 ===== */
  .edit-banner {
    display: none;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding: 9px 12px;
    margin-bottom: 12px;
    border-radius: var(--radius-sm);
    background: var(--amber-soft);
    border: 1px solid var(--amber-border);
    color: var(--amber-text);
    font-size: 14px;
    font-weight: 600;
  }

  .edit-banner.show {
    display: flex;
    animation: panelIn 0.2s var(--ease-spring);
  }

  .edit-banner-left {
    display: inline-flex;
    align-items: center;
    gap: 6px;
  }

  .list-toolbar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    margin: 16px 2px 10px;
  }

  .list-title {
    font-size: 15px;
    font-weight: 700;
    color: var(--text-secondary);
    display: inline-flex;
    align-items: center;
    gap: 7px;
  }

  .search-wrap {
    position: relative;
    margin-bottom: 12px;
  }

  .search-wrap[hidden] {
    display: none;
  }

  .search-wrap svg {
    position: absolute;
    left: 12px;
    top: 50%;
    transform: translateY(-50%);
    width: 16px;
    height: 16px;
    color: var(--text-muted);
    pointer-events: none;
  }

  .search-input {
    width: 100%;
    min-height: 42px;
    padding: 8px 14px 8px 36px;
    border-radius: var(--radius-pill);
    border: 1px solid var(--border-strong);
    background: var(--surface);
    color: var(--text);
    font-size: 15px;
    outline: none;
    transition: border-color 0.16s ease, box-shadow 0.16s ease;
  }

  .search-input:focus {
    border-color: var(--primary);
    box-shadow: 0 0 0 3px var(--primary-soft);
  }

  .note-card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 18px;
    padding: 15px 16px 12px;
    margin-bottom: 10px;
    box-shadow: var(--shadow-sm);
    transition: border-color 0.18s ease, background-color 0.18s ease, transform 0.15s var(--ease-spring);
    animation: cardPop 0.26s var(--ease-spring) both;
  }

  .note-card.is-editing {
    border-color: var(--amber-border);
    background: var(--amber-soft);
  }

  .note-body {
    font-size: 17px;
    font-weight: 500;
    color: var(--text);
    line-height: 1.58;
    word-break: break-word;
    white-space: pre-wrap;
  }

  .note-foot {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    margin-top: 12px;
    padding-top: 10px;
    border-top: 1px solid var(--border);
  }

  .note-time {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    font-size: 12.5px;
    color: var(--text-muted);
    font-variant-numeric: tabular-nums;
  }

  .note-time svg {
    width: 14px;
    height: 14px;
  }

  .note-ops {
    display: inline-flex;
    align-items: center;
    gap: 8px;
  }

  .empty-state {
    text-align: center;
    padding: 32px 20px;
    background: var(--surface);
    border: 1px dashed var(--border-strong);
    border-radius: var(--radius-lg);
    color: var(--text-muted);
  }

  .empty-state svg {
    width: 40px;
    height: 40px;
    color: var(--text-muted);
    opacity: 0.55;
    margin-bottom: 8px;
  }

  .empty-state p {
    margin: 0;
    font-size: 15px;
    line-height: 1.6;
  }

  /* ===== Tab 3: 节目单 ===== */
  .media-hero {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 13px 15px;
    border-radius: 18px;
    background: linear-gradient(135deg, var(--primary-soft) 0%, var(--surface) 100%);
    border: 1px solid var(--primary-border);
    margin-bottom: 14px;
  }

  .media-hero-text strong {
    display: block;
    font-size: 15px;
    color: var(--primary-text);
    margin-bottom: 2px;
  }

  .media-hero-text span {
    font-size: 13px;
    color: var(--text-secondary);
  }

  .media-section-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin: 16px 2px 10px;
  }

  .media-section-head:first-of-type {
    margin-top: 4px;
  }

  .media-section-title {
    margin: 0;
    font-size: 15.5px;
    font-weight: 700;
    color: var(--text);
    display: inline-flex;
    align-items: center;
    gap: 7px;
  }

  .media-section-title svg {
    width: 18px;
    height: 18px;
    color: var(--primary);
  }

  .radio-grid {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 10px;
  }

  @media (max-width: 339px) {
    .radio-grid {
      grid-template-columns: 1fr;
    }
  }

  .radio-card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 16px;
    padding: 13px 13px 12px;
    box-shadow: var(--shadow-sm);
    text-align: left;
    cursor: pointer;
    display: flex;
    flex-direction: column;
    gap: 8px;
    transition: transform 0.14s var(--ease-spring), border-color 0.16s ease, box-shadow 0.16s ease;
    animation: cardPop 0.26s var(--ease-spring) both;
  }

  .radio-card:active {
    transform: scale(0.97);
    border-color: var(--primary-border);
  }

  .radio-top {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
  }

  .radio-icon {
    width: 32px;
    height: 32px;
    border-radius: 10px;
    background: var(--primary-soft);
    color: var(--primary);
    display: flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
  }

  .radio-icon.off {
    background: var(--amber-soft);
    color: var(--amber);
  }

  .status-chip {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    padding: 2px 8px;
    border-radius: var(--radius-pill);
    font-size: 11.5px;
    font-weight: 600;
  }

  .status-chip.on {
    background: var(--primary-soft);
    color: var(--primary-text);
  }

  .status-chip.off {
    background: var(--amber-soft);
    color: var(--amber-text);
  }

  .radio-name {
    font-size: 16px;
    font-weight: 700;
    color: var(--text);
    line-height: 1.3;
  }

  .voice-cue {
    font-size: 12px;
    color: var(--text-muted);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .radio-epg {
    font-size: 12.5px;
    font-weight: 500;
    color: var(--text-secondary);
    line-height: 1.4;
    display: -webkit-box;
    -webkit-line-clamp: 2;
    -webkit-box-orient: vertical;
    overflow: hidden;
  }

  .radio-epg-tag {
    color: var(--primary-text);
    font-weight: 600;
    margin-right: 4px;
  }

  .radio-epg-slot {
    display: block;
    font-size: 11.5px;
    color: var(--text-muted);
    margin-top: 2px;
    font-variant-numeric: tabular-nums;
  }

  .podcast-list {
    display: flex;
    flex-direction: column;
    gap: 10px;
  }

  .podcast-card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 16px;
    padding: 14px 15px;
    box-shadow: var(--shadow-sm);
    text-align: left;
    cursor: pointer;
    display: flex;
    align-items: flex-start;
    gap: 12px;
    transition: transform 0.14s var(--ease-spring), border-color 0.16s ease;
    animation: cardPop 0.26s var(--ease-spring) both;
  }

  .podcast-card:active {
    transform: scale(0.985);
    border-color: var(--primary-border);
  }

  .podcast-icon {
    width: 38px;
    height: 38px;
    border-radius: 12px;
    background: var(--info-soft);
    color: var(--info-text);
    display: flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
    margin-top: 1px;
  }

  .podcast-main {
    flex: 1;
    min-width: 0;
  }

  .podcast-top {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    margin-bottom: 4px;
  }

  .podcast-name {
    font-size: 16px;
    font-weight: 700;
    color: var(--text);
  }

  .date-pill {
    padding: 2px 8px;
    border-radius: var(--radius-pill);
    background: var(--surface-subtle);
    color: var(--text-secondary);
    font-size: 11.5px;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
    flex-shrink: 0;
  }

  .podcast-ep {
    font-size: 14px;
    color: var(--text-secondary);
    line-height: 1.48;
    display: -webkit-box;
    -webkit-line-clamp: 2;
    -webkit-box-orient: vertical;
    overflow: hidden;
  }

  .podcast-ep.empty {
    color: var(--text-muted);
    font-size: 13.5px;
  }

  /* 骨架屏加载动效 */
  .skeleton {
    border-radius: 16px;
    height: 92px;
    background: linear-gradient(90deg, var(--surface-subtle) 25%, var(--surface) 50%, var(--surface-subtle) 75%);
    background-size: 200% 100%;
    animation: shimmer 1.25s ease-in-out infinite;
  }

  .skeleton.tall {
    height: 76px;
  }

  @keyframes shimmer {
    0% { background-position: 200% 0; }
    100% { background-position: -200% 0; }
  }

  /* ===== 顶部轻提示 Toast ===== */
  .toast {
    position: fixed;
    left: 50%;
    bottom: calc(22px + env(safe-area-inset-bottom));
    transform: translate(-50%, 16px) scale(0.96);
    opacity: 0;
    pointer-events: none;
    z-index: 60;
    max-width: min(420px, calc(100vw - 32px));
    padding: 11px 16px;
    border-radius: var(--radius-pill);
    background: rgba(29, 26, 23, 0.92);
    -webkit-backdrop-filter: blur(12px);
    backdrop-filter: blur(12px);
    color: #FAF7F2;
    font-size: 14.5px;
    font-weight: 600;
    line-height: 1.4;
    box-shadow: var(--shadow-toast);
    display: inline-flex;
    align-items: center;
    gap: 8px;
    transition: opacity 0.22s ease, transform 0.28s var(--ease-spring);
  }

  @media (prefers-color-scheme: dark) {
    .toast {
      background: rgba(244, 239, 232, 0.94);
      color: #1A1815;
    }
  }

  .toast.show {
    opacity: 1;
    transform: translate(-50%, 0) scale(1);
  }

  .toast svg {
    width: 17px;
    height: 17px;
    flex-shrink: 0;
  }

  /* ===== 底部确认抽屉（替代原生 confirm 弹窗） ===== */
  .sheet-backdrop {
    position: fixed;
    inset: 0;
    background: rgba(15, 13, 11, 0.44);
    -webkit-backdrop-filter: blur(4px);
    backdrop-filter: blur(4px);
    z-index: 80;
    display: flex;
    align-items: flex-end;
    justify-content: center;
    opacity: 0;
    pointer-events: none;
    transition: opacity 0.2s ease;
  }

  .sheet-backdrop.show {
    opacity: 1;
    pointer-events: auto;
  }

  .sheet {
    width: 100%;
    max-width: 520px;
    background: var(--surface);
    border-top-left-radius: 24px;
    border-top-right-radius: 24px;
    padding: 12px 20px calc(22px + env(safe-area-inset-bottom));
    box-shadow: 0 -12px 36px rgba(0, 0, 0, 0.18);
    transform: translateY(100%);
    transition: transform 0.28s var(--ease-spring);
  }

  .sheet-backdrop.show .sheet {
    transform: translateY(0);
  }

  .sheet-handle {
    width: 38px;
    height: 4px;
    border-radius: 99px;
    background: var(--border-strong);
    margin: 0 auto 14px;
  }

  .sheet-title {
    margin: 0 0 6px;
    font-size: 18px;
    font-weight: 700;
    color: var(--text);
  }

  .sheet-desc {
    margin: 0 0 18px;
    font-size: 14.5px;
    color: var(--text-secondary);
    line-height: 1.5;
  }

  .sheet-actions {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 10px;
  }

  .btn-danger-solid {
    min-height: 48px;
    padding: 10px 16px;
    border: none;
    border-radius: 14px;
    background: var(--danger);
    color: #FFFFFF;
    font-size: 15.5px;
    font-weight: 700;
    cursor: pointer;
    transition: transform 0.12s var(--ease-spring), filter 0.14s ease;
  }

  .btn-danger-solid:active {
    transform: scale(0.97);
    filter: brightness(0.92);
  }

  /* ===== 旋转动画与减弱动效适配 ===== */
  .spin {
    animation: spin 0.85s linear infinite;
  }

  @keyframes spin {
    to { transform: rotate(360deg); }
  }

  @media (prefers-reduced-motion: reduce) {
    *, *::before, *::after {
      animation-duration: 0.01ms !important;
      animation-iteration-count: 1 !important;
      transition-duration: 0.01ms !important;
    }
  }
</style>
</head>
<body>
<main class="app" id="appRoot">
  <!-- 顶部标题 + 实时播报状态 + 个人身份胶囊 -->
  <header class="header">
    <div class="brand">
      <div class="brand-badge" aria-hidden="true">
        <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M3 10.5L12 3l9 7.5"></path>
          <path d="M5.5 9.5V20a1 1 0 0 0 1 1h11a1 1 0 0 0 1-1V9.5"></path>
          <path d="M9.5 15a2.5 2.5 0 0 1 5 0"></path>
          <circle cx="12" cy="18" r="0.85" fill="currentColor" stroke="none"></circle>
        </svg>
      </div>
      <div class="brand-text">
        <h1>家里留言板</h1>
        <div id="liveStatus" class="live-status">
          <span id="liveDot" class="pulse-dot"></span>
          <span id="liveStatusText">客厅音箱在线 · 留言立即播报</span>
        </div>
      </div>
    </div>

    <div id="userPill" class="user-pill" title="当前发信身份">
      <span id="userAvatar" class="user-avatar">家</span>
      <span id="userName" class="user-name">家里人</span>
      <svg class="user-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
        <polyline points="6 9 12 15 18 9"></polyline>
      </svg>
      <select id="from" aria-label="选择发信人"></select>
    </div>
  </header>

  <!-- 顶部 3-Tab 滑动分段控制器 -->
  <div class="tabs-wrap">
    <nav id="tabBar" class="tabs" data-idx="0" role="tablist" aria-label="功能切换">
      <div class="tab-indicator" aria-hidden="true"></div>
      <button id="tabMsg" class="tab-btn on" type="button" role="tab" aria-selected="true" aria-controls="panelMsg">
        <svg class="tab-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <path d="M11 5L6 9H3v6h3l5 4V5z"></path>
          <path d="M15.5 8.5a5 5 0 0 1 0 7"></path>
          <path d="M18.5 5.5a9.5 9.5 0 0 1 0 13"></path>
        </svg>
        <span>传声筒</span>
        <span id="tabPendingBadge" class="tab-badge" hidden>0</span>
      </button>
      <button id="tabNote" class="tab-btn" type="button" role="tab" aria-selected="false" aria-controls="panelNote">
        <svg class="tab-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <path d="M6 3h11a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2z"></path>
          <path d="M8 8h8"></path>
          <path d="M8 12h8"></path>
          <path d="M8 16h5"></path>
        </svg>
        <span>记忆本</span>
      </button>
      <button id="tabMedia" class="tab-btn" type="button" role="tab" aria-selected="false" aria-controls="panelMedia">
        <svg class="tab-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <path d="M4.9 19.1C1 15.2 1 8.8 4.9 4.9"></path>
          <path d="M7.8 16.2c-2.3-2.3-2.3-6.1 0-8.5"></path>
          <circle cx="12" cy="12" r="2"></circle>
          <path d="M16.2 7.8c2.3 2.3 2.3 6.1 0 8.5"></path>
          <path d="M19.1 4.9C23 8.8 23 15.2 19.1 19.1"></path>
        </svg>
        <span>节目单</span>
      </button>
    </nav>
  </div>

  <!-- ========== Tab 1: 传声筒（待播提醒置顶可折叠 + 输入优先） ========== -->
  <section id="panelMsg" class="panel" role="tabpanel" aria-labelledby="tabMsg">
    <!-- 待播报折叠条（0 条彻底隐藏不占位；>=1 条置顶默认折叠，防重复留言） -->
    <div id="pendingCard" class="card card-pending" hidden>
      <button id="pendingToggle" class="pending-toggle" type="button" aria-expanded="false" aria-controls="pendingCollapse">
        <span class="pending-toggle-left">
          <span class="pulse-dot amber"></span>
          <span class="pending-toggle-title">待播报</span>
          <span id="plistCount" class="count-pill amber">0 条</span>
          <span class="pending-toggle-sub">先看一眼，避免重复留言</span>
        </span>
        <span class="pending-toggle-right">
          <span id="pendingToggleHint">展开</span>
          <svg class="pending-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <polyline points="6 9 12 15 18 9"></polyline>
          </svg>
        </span>
      </button>
      <div id="pendingCollapse" class="pending-collapse">
        <div class="pending-collapse-inner">
          <div id="plist" class="pending-list-pad"></div>
        </div>
      </div>
    </div>

    <!-- 主发送卡片（首屏即用） -->
    <div class="card card-composer">
      <div class="card-head">
        <h2 class="card-title">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"></path>
          </svg>
          <span>给客厅音箱传句话</span>
        </h2>
        <span class="muted">回话会发微信，也在下方留存</span>
      </div>

      <div id="nightStrip" class="night-strip" hidden>
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"></path>
        </svg>
        <span>夜间免打扰时段（21:30–07:00），留言不会马上出声，请选明早时间或等家里人开口后播。</span>
      </div>

      <div class="input-box">
        <textarea id="text" class="control" rows="3" maxlength="300" placeholder="写下想对家里说的话，客厅音箱会大声念出来…"></textarea>
        <div class="input-foot">
          <span class="input-hint">支持手机键盘语音输入</span>
          <div class="input-meta-right">
            <span id="textCount" class="char-count">0 / 300</span>
            <button id="clearText" class="clear-pill" type="button" hidden>清空</button>
          </div>
        </div>
      </div>

      <div class="sub-block">
        <div class="sub-label">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"></polygon>
          </svg>
          <span>快捷常用语</span>
        </div>
        <div class="chip-scroll">
          <button class="chip-btn" type="button" data-t="回来吃饭了">回来吃饭了</button>
          <button class="chip-btn" type="button" data-t="帮我取一下快递">帮我取一下快递</button>
          <button class="chip-btn" type="button" data-t="早点休息">早点休息</button>
        </div>
      </div>

      <div class="sub-block">
        <div class="sub-label">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <circle cx="12" cy="12" r="9"></circle>
            <polyline points="12 7 12 12 15.5 13.5"></polyline>
          </svg>
          <span>播报时间</span>
        </div>
        <div class="chip-scroll" id="timeChipsDay">
          <button class="time-chip picked" type="button" data-mode="now">立即播报</button>
          <button class="time-chip" type="button" data-mode="m15">15 分钟后</button>
          <button class="time-chip" type="button" data-mode="h1">1 小时后</button>
          <button class="time-chip" type="button" data-mode="pick">选时间</button>
        </div>
        <div class="chip-scroll" id="timeChipsNight" hidden>
          <button class="time-chip" type="button" data-mode="m700">明早 7:00</button>
          <button class="time-chip" type="button" data-mode="m730">明早 7:30</button>
          <button class="time-chip" type="button" data-mode="m800">明早 8:00</button>
          <button class="time-chip" type="button" data-mode="pick">选时间</button>
          <button class="time-chip" type="button" data-mode="piggy">有人说话后播</button>
        </div>
        <div id="timePickRow" class="time-pick-wrap" hidden>
          <input type="time" id="timePick" aria-label="选择播报时间">
          <div class="muted">选今天的时间，过了点自动顺延到明天；夜间（21:30–07:00）不可选</div>
        </div>
      </div>

      <div class="btn-row">
        <button id="send" class="btn-primary" type="button">
          <svg id="sendIcon" width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <line x1="22" y1="2" x2="11" y2="13"></line>
            <polygon points="22 2 15 22 11 13 2 9 22 2"></polygon>
          </svg>
          <span id="sendText">发送给客厅音箱</span>
        </button>
      </div>

      <div id="msg" class="status-box" role="status" aria-live="polite"></div>
    </div>

    <!-- 最近播报与回话记录 -->
    <div class="card card-hist" id="histCard">
      <div class="card-head">
        <h2 class="card-title">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <polyline points="22 12 18 12 15 21 9 3 6 12 2 12"></polyline>
          </svg>
          <span>最近记录 · 全家可见</span>
        </h2>
        <span id="hlistCount" class="count-pill">0 条</span>
      </div>
      <div id="hlist"></div>
      <button id="histOlderToggle" class="hist-older-toggle" type="button" aria-expanded="false" hidden>
        <span id="histOlderLabel">查看更早记录</span>
        <svg class="pending-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <polyline points="6 9 12 15 18 9"></polyline>
        </svg>
      </button>
      <div class="hist-collapse">
        <div class="pending-collapse-inner">
          <div id="hlistOlder" class="older-list"></div>
        </div>
      </div>
    </div>

    <div class="foot-note">播报后音箱会自动亮灯等家里人回话，回话会发到微信，并在下方保留 24 小时（更早自动收起）。</div>
  </section>

  <!-- ========== Tab 2: 记忆本 ========== -->
  <section id="panelNote" class="panel" role="tabpanel" aria-labelledby="tabNote" hidden>
    <div class="card card-composer" id="noteComposerCard">
      <div class="card-head">
        <h2 class="card-title">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="M12 20h9"></path>
            <path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z"></path>
          </svg>
          <span>家庭记忆本</span>
        </h2>
        <span class="muted">全屋共用 · 问音箱随时答</span>
      </div>

      <div id="editBanner" class="edit-banner" role="status">
        <span class="edit-banner-left">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="M12 20h9"></path>
            <path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z"></path>
          </svg>
          <span>正在修改这条备忘</span>
        </span>
      </div>

      <div class="input-box">
        <textarea id="ntext" class="control note-input" rows="2" maxlength="300" placeholder="比如：护照放在书房抽屉里、空调滤网 12 月 1 号洗过"></textarea>
        <div class="input-foot">
          <span class="input-hint">勿记密码、银行卡或证件号</span>
          <span id="noteCount" class="char-count">0 / 300</span>
        </div>
      </div>

      <div class="btn-row">
        <button id="ncancel" class="btn-secondary" type="button" hidden>取消</button>
        <button id="nsave" class="btn-primary" type="button">
          <svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <polyline points="20 6 9 17 4 12"></polyline>
          </svg>
          <span id="nsaveText">记下来</span>
        </button>
      </div>

      <div id="nmsg" class="status-box" role="status" aria-live="polite"></div>
    </div>

    <div class="list-toolbar">
      <span class="list-title">已经记下的事</span>
      <span id="nlistCount" class="count-pill">共 0 条</span>
    </div>

    <div id="noteSearchWrap" class="search-wrap" hidden>
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
        <circle cx="11" cy="11" r="7"></circle>
        <line x1="20" y1="20" x2="16.65" y2="16.65"></line>
      </svg>
      <input id="noteSearch" class="search-input" type="search" placeholder="搜索已记下的内容…" aria-label="搜索备忘">
    </div>

    <div id="nlist"></div>
  </section>

  <!-- ========== Tab 3: 节目单 ========== -->
  <section id="panelMedia" class="panel" role="tabpanel" aria-labelledby="tabMedia" hidden>
    <div class="media-hero">
      <div class="media-hero-text">
        <strong>对着音箱说「放 + 名字」就能听</strong>
        <span>点击任意节目卡片可查看完整语音口令</span>
      </div>
      <button id="mediaRefresh" class="mini-btn" type="button" aria-label="刷新节目单">
        <svg id="mediaRefreshIcon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <polyline points="23 4 23 10 17 10"></polyline>
          <path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"></path>
        </svg>
        <span>刷新</span>
      </button>
    </div>

    <div class="media-section-head">
      <h2 class="media-section-title">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <path d="M4.9 19.1C1 15.2 1 8.8 4.9 4.9"></path>
          <path d="M7.8 16.2c-2.3-2.3-2.3-6.1 0-8.5"></path>
          <circle cx="12" cy="12" r="2"></circle>
          <path d="M16.2 7.8c2.3 2.3 2.3 6.1 0 8.5"></path>
          <path d="M19.1 4.9C23 8.8 23 15.2 19.1 19.1"></path>
        </svg>
        <span>电台直播</span>
      </h2>
      <span id="radioCount" class="muted">实时探活</span>
    </div>
    <div id="mediaRadio" class="radio-grid"></div>

    <div class="media-section-head">
      <h2 class="media-section-title">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <path d="M12 1a3 3 0 0 0-3 3v8a3 3 0 0 0 6 0V4a3 3 0 0 0-3-3z"></path>
          <path d="M19 10v2a7 7 0 0 1-14 0v-2"></path>
          <line x1="12" y1="19" x2="12" y2="23"></line>
          <line x1="8" y1="23" x2="16" y2="23"></line>
        </svg>
        <span>播客订阅</span>
      </h2>
      <span class="muted">播完可说「放上一期」</span>
    </div>
    <div id="mediaPodcast" class="podcast-list"></div>

    <div class="foot-note" style="margin-top:16px">也可直接问音箱「有哪些电台」或「有哪些播客」，听完说「第二个」即播。</div>
  </section>
</main>

<!-- 轻提示 Toast -->
<div id="toast" class="toast" role="status" aria-live="polite"></div>

<!-- 底部确认抽屉 -->
<div id="confirmSheet" class="sheet-backdrop" role="dialog" aria-modal="true" aria-labelledby="sheetTitle" aria-hidden="true">
  <div class="sheet">
    <div class="sheet-handle" aria-hidden="true"></div>
    <h3 id="sheetTitle" class="sheet-title">确认操作</h3>
    <p id="sheetDesc" class="sheet-desc"></p>
    <div class="sheet-actions">
      <button id="sheetCancel" class="btn-secondary" type="button">再想想</button>
      <button id="sheetOk" class="btn-danger-solid" type="button">确认</button>
    </div>
  </div>
</div>

<script>
const PEOPLE = __PEOPLE__;
const BASE = location.pathname.replace(/\/+$/, '');
const $ = id => document.getElementById(id);

const ICONS = {
  loading: '<svg class="spin" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"><path d="M21 12a9 9 0 1 1-6.2-8.56"></path></svg>',
  success: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"></circle><polyline points="8.5 12.5 11 15 16 9.5"></polyline></svg>',
  held: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"></path></svg>',
  error: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"></circle><line x1="12" y1="8" x2="12" y2="12.5"></line><line x1="12" y1="16" x2="12.01" y2="16"></line></svg>',
  clock: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"></circle><polyline points="12 7 12 12 15.5 14"></polyline></svg>',
  edit: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"></path><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z"></path></svg>',
  trash: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"></polyline><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"></path><path d="M10 11v6"></path><path d="M14 11v6"></path><path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"></path></svg>',
  emptyNote: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M6 3h11a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2z"></path><path d="M8 9h8"></path><path d="M8 13h6"></path></svg>',
  radio: '<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><path d="M4.9 19.1C1 15.2 1 8.8 4.9 4.9"></path><path d="M7.8 16.2c-2.3-2.3-2.3-6.1 0-8.5"></path><circle cx="12" cy="12" r="2"></circle><path d="M16.2 7.8c2.3 2.3 2.3 6.1 0 8.5"></path><path d="M19.1 4.9C23 8.8 23 15.2 19.1 19.1"></path></svg>',
  podcast: '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 1a3 3 0 0 0-3 3v8a3 3 0 0 0 6 0V4a3 3 0 0 0-3-3z"></path><path d="M19 10v2a7 7 0 0 1-14 0v-2"></path><line x1="12" y1="19" x2="12" y2="23"></line><line x1="8" y1="23" x2="16" y2="23"></line></svg>',
  mic: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 1a3 3 0 0 0-3 3v8a3 3 0 0 0 6 0V4a3 3 0 0 0-3-3z"></path><path d="M19 10v2a7 7 0 0 1-14 0v-2"></path></svg>',
  inbox: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><polyline points="22 12 16 12 14 15 10 15 8 12 2 12"></polyline><path d="M5.45 5.11L2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"></path></svg>'
};

// ---- Toast 轻提示 ----
let toastTimer = null;
function showToast(text, iconKey = 'success', ms = 2600) {
  const el = $('toast');
  el.innerHTML = ICONS[iconKey] || '';
  const span = document.createElement('span');
  span.textContent = text;
  el.appendChild(span);
  el.classList.add('show');
  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove('show'), ms);
}

// ---- 底部确认抽屉 ----
let sheetResolve = null;
function askConfirm({ title, desc, okText = '确认', cancelText = '再想想' }) {
  return new Promise(resolve => {
    sheetResolve = resolve;
    $('sheetTitle').textContent = title;
    $('sheetDesc').textContent = desc;
    $('sheetOk').textContent = okText;
    $('sheetCancel').textContent = cancelText;
    const bd = $('confirmSheet');
    bd.classList.add('show');
    bd.setAttribute('aria-hidden', 'false');
  });
}
function closeSheet(val) {
  const bd = $('confirmSheet');
  bd.classList.remove('show');
  bd.setAttribute('aria-hidden', 'true');
  if (sheetResolve) {
    const r = sheetResolve;
    sheetResolve = null;
    r(val);
  }
}
$('sheetCancel').onclick = () => closeSheet(false);
$('sheetOk').onclick = () => closeSheet(true);
$('confirmSheet').onclick = (e) => { if (e.target === $('confirmSheet')) closeSheet(false); };

function setStatus(el, type, text) {
  if (!type || !text) {
    el.className = 'status-box';
    el.innerHTML = '';
    return;
  }
  el.className = 'status-box show ' + type;
  const span = document.createElement('span');
  span.textContent = text;
  el.innerHTML = ICONS[type] || '';
  el.appendChild(span);
}

function safeStorageGet(key) {
  try { return localStorage.getItem(key); } catch { return null; }
}
function safeStorageSet(key, val) {
  try { localStorage.setItem(key, val); } catch {}
}
function formatTime(raw) {
  if (!raw) return '';
  const m = /^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})/.exec(String(raw));
  return m ? (m[1] + ' ' + m[2]) : String(raw);
}

// ---- 发信身份初始化（单人直显胶囊，多人可切换） ----
const sel = $('from');
const listPeople = Array.isArray(PEOPLE) && PEOPLE.length ? PEOPLE : ['家里人'];
listPeople.forEach(name => {
  const opt = document.createElement('option');
  opt.value = name;
  opt.textContent = name;
  sel.appendChild(opt);
});
const savedFrom = safeStorageGet('relayFrom');
sel.value = (savedFrom && listPeople.includes(savedFrom)) ? savedFrom : listPeople[0];
function syncIdentityPill() {
  const name = sel.value || listPeople[0];
  $('userName').textContent = name;
  $('userAvatar').textContent = name.slice(0, 1);
}
if (listPeople.length > 1) {
  $('userPill').classList.add('multi');
} else {
  sel.disabled = true;
}
syncIdentityPill();
sel.onchange = () => {
  safeStorageSet('relayFrom', sel.value);
  syncIdentityPill();
};

// ---- 传声筒输入与快捷语 ----
const textInput = $('text');
const textCount = $('textCount');
const clearTextBtn = $('clearText');
const chipBtns = Array.from(document.querySelectorAll('.chip-btn'));

function autoGrow(el, minH) {
  el.style.height = 'auto';
  el.style.height = Math.max(minH, Math.min(el.scrollHeight, 220)) + 'px';
}

function syncTextMeta() {
  const len = textInput.value.length;
  textCount.textContent = len + ' / 300';
  textCount.classList.toggle('near-limit', len >= 260);
  clearTextBtn.hidden = len === 0;
  chipBtns.forEach(b => b.classList.toggle('picked', textInput.value === b.dataset.t));
  autoGrow(textInput, 98);
}

textInput.addEventListener('input', () => {
  syncTextMeta();
  if (textInput.value.length > 0) setStatus($('msg'), null, '');
});

clearTextBtn.onclick = () => {
  textInput.value = '';
  syncTextMeta();
  textInput.focus();
};

chipBtns.forEach(btn => {
  btn.onclick = () => {
    textInput.value = btn.dataset.t || '';
    syncTextMeta();
    setStatus($('msg'), null, '');
  };
});
syncTextMeta();

// ---- 播报时间选择 ----
let schedMode = 'now';
const timeChips = Array.from(document.querySelectorAll('.time-chip'));
const timePickRow = $('timePickRow');
const timePick = $('timePick');

timeChips.forEach(b => {
  b.onclick = () => {
    schedMode = b.dataset.mode;
    timeChips.forEach(x => x.classList.toggle('picked', x === b));
    timePickRow.hidden = schedMode !== 'pick';
    if (schedMode === 'pick' && !timePick.value) {
      const d = new Date(Date.now() + 30 * 60000);
      timePick.value = String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0');
    }
  };
});

function chosenDeliverAt() {
  const nowMs = Date.now();
  if (schedMode === 'm15') return Math.floor((nowMs + 15 * 60000) / 1000);
  if (schedMode === 'h1') return Math.floor((nowMs + 3600000) / 1000);
  if (schedMode === 'pick') {
    if (!timePick.value) return null;
    const parts = timePick.value.split(':');
    const d = new Date();
    d.setHours(Number(parts[0]), Number(parts[1]), 0, 0);
    if (d.getTime() <= nowMs) d.setDate(d.getDate() + 1);
    return Math.floor(d.getTime() / 1000);
  }
  if (schedMode === 'm700' || schedMode === 'm730' || schedMode === 'm800') {
    const target = { m700: [7, 0], m730: [7, 30], m800: [8, 0] }[schedMode];
    const d = new Date();
    d.setHours(target[0], target[1], 0, 0);
    if (d.getTime() <= nowMs) d.setDate(d.getDate() + 1);
    return Math.floor(d.getTime() / 1000);
  }
  return null;
}

// ---- 昼夜时段判定 ----
function isNightNow() {
  const d = new Date();
  const t = d.getHours() * 60 + d.getMinutes();
  return t >= 21 * 60 + 30 || t < 7 * 60;
}
function inNightWindow(tsSec) {
  const d = new Date(tsSec * 1000);
  const t = d.getHours() * 60 + d.getMinutes();
  return t >= 21 * 60 + 30 || t < 7 * 60;
}
function fmtWhen(tsSec) {
  const d = new Date(tsSec * 1000);
  const day = d.getDate() === new Date().getDate() ? '今天' : '明天';
  return day + ' ' + String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0');
}

function syncDayNightUI() {
  if (isNightNow()) {
    $('liveStatus').classList.add('night');
    $('liveDot').classList.add('amber');
    $('liveStatusText').textContent = '夜间免打扰 · 留言将预约明早';
    $('nightStrip').hidden = false;
    $('timeChipsDay').hidden = true;
    $('timeChipsNight').hidden = false;
    schedMode = 'm730';
    timeChips.forEach(x => x.classList.toggle('picked', x.dataset.mode === 'm730'));
  } else {
    $('liveStatus').classList.remove('night');
    $('liveDot').classList.remove('amber');
    $('liveStatusText').textContent = '客厅音箱在线 · 留言立即播报';
    $('nightStrip').hidden = true;
    $('timeChipsDay').hidden = false;
    $('timeChipsNight').hidden = true;
  }
}
syncDayNightUI();

// ---- 发送留言 ----
let isSending = false;
$('send').onclick = async () => {
  if (isSending) return;
  const text = textInput.value.trim();
  if (!text) {
    setStatus($('msg'), 'error', '先写点想对家里说的话吧');
    textInput.focus();
    return;
  }

  const deliverAt = chosenDeliverAt();
  if (deliverAt && inNightWindow(deliverAt)) {
    setStatus($('msg'), 'error', '这个时间在夜间免打扰时段（21:30–07:00），请换个白天时间');
    return;
  }

  isSending = true;
  $('send').disabled = true;
  $('sendText').textContent = '正在发送…';
  setStatus($('msg'), 'loading', '正在传给客厅音箱…');

  try {
    const payload = { fromName: sel.value, text };
    if (deliverAt) payload.deliverAt = deliverAt;
    const r = await fetch(BASE + '/send', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    });
    const j = await r.json().catch(() => ({}));
    if (j.ok) {
      let okMsg = '已发送，客厅音箱马上播报';
      let kind = 'success';
      if (j.scheduled && j.deliverAt) {
        okMsg = '已预约，将在 ' + fmtWhen(j.deliverAt) + ' 播报';
      } else if (j.held) {
        okMsg = '已暂存，明早家里有人说话后播报';
        kind = 'held';
      }
      setStatus($('msg'), kind, okMsg);
      showToast(okMsg, kind);
      textInput.value = '';
      syncTextMeta();
      schedMode = isNightNow() ? 'm730' : 'now';
      timeChips.forEach(x => x.classList.toggle('picked', x.dataset.mode === schedMode));
      timePickRow.hidden = true;
      loadPending();
      startFastPoll();
    } else {
      setStatus($('msg'), 'error', '发送失败：' + (j.error || ('请求异常 ' + r.status)));
    }
  } catch {
    setStatus($('msg'), 'error', '发送失败：网络不太稳，请稍后再试');
  } finally {
    isSending = false;
    $('send').disabled = false;
    $('sendText').textContent = '发送给客厅音箱';
  }
};

// ---- 待播报 & 最近记录 ----
async function loadPending() {
  try {
    const r = await fetch(BASE + '/pending');
    const j = await r.json().catch(() => ({}));
    if (j.ok) {
      renderPending(j.items || []);
      renderHistory(j.history || []);
    }
  } catch {}
}

let pendingExpanded = false;
function syncPendingCollapse() {
  const card = $('pendingCard');
  card.classList.toggle('open', pendingExpanded);
  $('pendingToggle').setAttribute('aria-expanded', String(pendingExpanded));
  $('pendingToggleHint').textContent = pendingExpanded ? '收起' : '展开';
}
$('pendingToggle').onclick = () => {
  pendingExpanded = !pendingExpanded;
  syncPendingCollapse();
};

let lastPendingSig = null;

function renderPending(items) {
  const card = $('pendingCard');
  const badge = $('tabPendingBadge');
  $('plistCount').textContent = items.length + ' 条';
  badge.textContent = String(items.length);
  badge.hidden = items.length === 0;
  card.hidden = items.length === 0;
  if (!items.length) {
    pendingExpanded = false;
    syncPendingCollapse();
  }
  const psig = JSON.stringify(items);
  if (psig === lastPendingSig) return;
  lastPendingSig = psig;
  const box = $('plist');
  box.innerHTML = '';
  if (!items.length) return;

  items.forEach(it => {
    const row = document.createElement('div');
    row.className = 'feed-item';

    const top = document.createElement('div');
    top.className = 'feed-top';

    const who = document.createElement('span');
    who.className = 'feed-sender';
    who.innerHTML = '<span class="sender-dot"></span>';
    const whoName = document.createElement('span');
    whoName.textContent = it.fromName;
    who.appendChild(whoName);

    const when = document.createElement('span');
    when.className = 'tag-pill sched';
    when.textContent = it.deliverAt ? (fmtWhen(it.deliverAt) + ' 播报') : (it.state === 'held' ? '等有人说话后播' : '即将播报');

    top.appendChild(who);
    top.appendChild(when);

    const body = document.createElement('div');
    body.className = 'feed-body';
    body.textContent = it.text;

    const actions = document.createElement('div');
    actions.className = 'feed-actions';
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'mini-btn danger';
    btn.innerHTML = ICONS.trash + '<span>取消这条</span>';
    btn.onclick = async () => {
      const ok = await askConfirm({
        title: '取消这条待播留言？',
        desc: '「' + String(it.text || '').slice(0, 40) + '」将不会再在客厅播报。',
        okText: '确认取消'
      });
      if (!ok) return;
      btn.disabled = true;
      try {
        const r = await fetch(BASE + '/pending/cancel', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ id: it.id })
        });
        const j = await r.json().catch(() => ({}));
        if (j.ok) {
          showToast('已取消这条留言', 'success');
          loadPending();
        } else {
          showToast('取消失败：' + (j.error || ('请求异常 ' + r.status)), 'error');
          btn.disabled = false;
        }
      } catch {
        showToast('取消失败：网络不太稳', 'error');
        btn.disabled = false;
      }
    };
    actions.appendChild(btn);

    row.appendChild(top);
    row.appendChild(body);
    row.appendChild(actions);
    box.appendChild(row);
  });
}

function fmtClock(ts) {
  if (!ts) return '';
  const d = new Date(ts * 1000);
  const today = new Date();
  const sameDay = d.getDate() === today.getDate() && d.getMonth() === today.getMonth() && d.getFullYear() === today.getFullYear();
  return (sameDay ? '' : (d.getMonth() + 1) + '月' + d.getDate() + '日 ') + String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0');
}

let historyInitialized = false;
const seenRepliedIds = new Set();
let olderExpanded = false;
let lastHistoryItems = [];
let lastHistorySig = null;

function buildHistoryRow(it, nowS) {
  const row = document.createElement('div');
  row.className = 'feed-item';

  const top = document.createElement('div');
  top.className = 'feed-top';

  const who = document.createElement('span');
  who.className = 'feed-sender';
  who.innerHTML = '<span class="sender-dot"></span>';
  const whoName = document.createElement('span');
  whoName.textContent = it.fromName;
  who.appendChild(whoName);

  const st = document.createElement('span');
  if (it.status === 'replied') {
    st.className = 'tag-pill replied';
    st.textContent = '已回复 ' + fmtClock(it.replyAt);
  } else if (it.status === 'noreply') {
    st.className = 'tag-pill noreply';
    st.textContent = '已播 · 暂无回复';
  } else if (it.status === 'expired') {
    st.className = 'tag-pill expired';
    st.textContent = '未播 · 已过期';
  } else if (nowS - (it.spokenAt || nowS) > 90) {
    st.className = 'tag-pill noreply';
    st.textContent = '已播 · 暂无回复';
  } else {
    st.className = 'tag-pill waiting';
    st.innerHTML = '<span class="pulse-dot blue"></span><span>等回复中</span>';
  }

  top.appendChild(who);
  top.appendChild(st);

  const body = document.createElement('div');
  body.className = 'feed-body';
  body.textContent = it.text;

  row.appendChild(top);
  row.appendChild(body);

  if (it.status === 'replied' && it.replyText) {
    const rp = document.createElement('div');
    rp.className = 'reply-bubble';
    const lbl = document.createElement('span');
    lbl.className = 'reply-label';
    lbl.textContent = '客厅回话';
    const txt = document.createElement('span');
    txt.textContent = it.replyText;
    rp.appendChild(lbl);
    rp.appendChild(txt);
    row.appendChild(rp);
  }
  return row;
}

function renderHistory(items) {
  lastHistoryItems = items;
  const nowS = Date.now() / 1000;
  // 在线新回话轻提示：首次加载只登记已见、绝不补弹旧账；停留期间的新回话只弹最新一条
  const fresh = items.filter(it => it.status === 'replied' && it.replyText && !seenRepliedIds.has(it.id));
  fresh.forEach(it => seenRepliedIds.add(it.id));
  if (!historyInitialized) {
    historyInitialized = true;
  } else if (fresh.length) {
    const latest = fresh.reduce((a, b) => ((b.replyAt || 0) > (a.replyAt || 0) ? b : a));
    if (latest.replyAt && nowS - latest.replyAt <= 600) {
      const t = String(latest.replyText);
      showToast('客厅回话：' + t.slice(0, 26) + (t.length > 26 ? '…' : ''), 'success', 4000);
    }
  }
  // 24 小时分层：按最新动态时间（replyAt > spokenAt > at）切分近期与更早
  const recent = [], older = [];
  items.forEach(it => {
    const activeTs = it.replyAt || it.spokenAt || it.at || 0;
    (nowS - activeTs <= 24 * 3600 ? recent : older).push(it);
  });
  $('histCard').classList.toggle('older-open', olderExpanded);
  $('hlistCount').textContent = recent.length ? ('24 小时内 ' + recent.length + ' 条') : (older.length ? '24 小时内无新动态' : '0 条');
  const tog = $('histOlderToggle');
  tog.hidden = !older.length;
  $('histOlderLabel').textContent = olderExpanded ? '收起更早记录' : ('查看更早记录（' + older.length + ' 条）');
  tog.setAttribute('aria-expanded', String(olderExpanded));
  // 内容摘要未变就不重建列表，避免轮询时卡片反复重播入场动画；
  // 摘要含两个随时间变化的状态位（24h 归入更早、90 秒等回复切换），该变时照样重画
  const sig = items.map(it => [
    it.id, it.status, it.replyAt || 0,
    (nowS - (it.replyAt || it.spokenAt || it.at || 0) <= 86400) ? 1 : 0,
    (it.status === 'spoken' && nowS - (it.spokenAt || nowS) <= 90) ? 1 : 0,
  ].join(':')).join('|');
  if (sig === lastHistorySig) return;
  lastHistorySig = sig;
  const box = $('hlist');
  box.innerHTML = '';
  if (!items.length) {
    box.innerHTML = '<div class="compact-empty">' + ICONS.inbox + '<span>还没有播报记录，家里人的回话会发微信，也会留在这里</span></div>';
  } else {
    recent.forEach(it => box.appendChild(buildHistoryRow(it, nowS)));
  }
  const obox = $('hlistOlder');
  obox.innerHTML = '';
  older.forEach(it => obox.appendChild(buildHistoryRow(it, nowS)));
}

$('histOlderToggle').onclick = () => {
  // 只切折叠态与按钮文案，不重绘列表（避免近期卡片重播入场动画）
  olderExpanded = !olderExpanded;
  $('histCard').classList.toggle('older-open', olderExpanded);
  const nowS = Date.now() / 1000;
  const olderCount = lastHistoryItems.filter(it => nowS - (it.replyAt || it.spokenAt || it.at || 0) > 24 * 3600).length;
  $('histOlderLabel').textContent = olderExpanded ? '收起更早记录' : ('查看更早记录（' + olderCount + ' 条）');
  $('histOlderToggle').setAttribute('aria-expanded', String(olderExpanded));
};

let fastUntil = 0;
function startFastPoll() { fastUntil = Date.now() + 75000; }
setInterval(() => { if (Date.now() < fastUntil) loadPending(); }, 4000);
loadPending();
setInterval(loadPending, 30000);

// ---- 记忆本 ----
let allNotes = [];
let editingId = null;
let isSavingNote = false;
const noteInput = $('ntext');
const noteCount = $('noteCount');
const noteSearch = $('noteSearch');

function syncNoteMeta() {
  const len = noteInput.value.length;
  noteCount.textContent = len + ' / 300';
  noteCount.classList.toggle('near-limit', len >= 260);
  autoGrow(noteInput, 82);
}

noteInput.addEventListener('input', () => {
  syncNoteMeta();
  if (noteInput.value.length > 0) setStatus($('nmsg'), null, '');
});

noteSearch.addEventListener('input', () => renderNotesList());

function setEditMode(note) {
  if (note) {
    editingId = note.id;
    noteInput.value = note.text || '';
    $('nsaveText').textContent = '保存修改';
    $('ncancel').hidden = false;
    $('editBanner').classList.add('show');
    $('noteComposerCard').classList.add('card-edit-active');
    syncNoteMeta();
    highlightEditingCard();
    $('noteComposerCard').scrollIntoView({ behavior: 'smooth', block: 'start' });
    noteInput.focus();
  } else {
    editingId = null;
    noteInput.value = '';
    $('nsaveText').textContent = '记下来';
    $('ncancel').hidden = true;
    $('editBanner').classList.remove('show');
    $('noteComposerCard').classList.remove('card-edit-active');
    syncNoteMeta();
    highlightEditingCard();
  }
}

function highlightEditingCard() {
  document.querySelectorAll('.note-card').forEach(card => {
    card.classList.toggle('is-editing', editingId !== null && String(card.dataset.id) === String(editingId));
  });
}

$('ncancel').onclick = () => {
  setEditMode(null);
  setStatus($('nmsg'), null, '');
};

function renderNotesList() {
  const listEl = $('nlist');
  const q = (noteSearch.value || '').trim().toLowerCase();
  const filtered = q ? allNotes.filter(n => String(n.text || '').toLowerCase().includes(q)) : allNotes;
  $('nlistCount').textContent = q ? (filtered.length + ' / ' + allNotes.length + ' 条') : ('共 ' + allNotes.length + ' 条');
  $('noteSearchWrap').hidden = allNotes.length < 4 && !q;
  listEl.innerHTML = '';

  if (!allNotes.length) {
    listEl.innerHTML =
      '<div class="empty-state">' +
      ICONS.emptyNote +
      '<p>还没有记下任何事。<br>比如证件放哪了、车停几号位，随手记给全家用。</p></div>';
    return;
  }

  if (!filtered.length) {
    const empty = document.createElement('div');
    empty.className = 'empty-state';
    const p = document.createElement('p');
    p.textContent = '没有找到包含「' + q + '」的备忘';
    empty.appendChild(p);
    listEl.appendChild(empty);
    return;
  }

  filtered.forEach((n, idx) => {
    const card = document.createElement('article');
    card.className = 'note-card';
    card.dataset.id = n.id;
    card.style.animationDelay = Math.min(idx * 25, 160) + 'ms';

    const body = document.createElement('div');
    body.className = 'note-body';
    body.textContent = n.text || '';

    const foot = document.createElement('div');
    foot.className = 'note-foot';

    const timeEl = document.createElement('span');
    timeEl.className = 'note-time';
    timeEl.innerHTML = ICONS.clock;
    const timeSpan = document.createElement('span');
    timeSpan.textContent = formatTime(n.updatedAt);
    timeEl.appendChild(timeSpan);

    const ops = document.createElement('div');
    ops.className = 'note-ops';

    const editBtn = document.createElement('button');
    editBtn.type = 'button';
    editBtn.className = 'mini-btn';
    editBtn.innerHTML = ICONS.edit + '<span>编辑</span>';
    editBtn.onclick = () => {
      setStatus($('nmsg'), null, '');
      setEditMode(n);
    };

    const delBtn = document.createElement('button');
    delBtn.type = 'button';
    delBtn.className = 'mini-btn danger';
    delBtn.innerHTML = ICONS.trash + '<span>删除</span>';
    delBtn.onclick = async () => {
      const ok = await askConfirm({
        title: '删掉这条备忘？',
        desc: '「' + String(n.text || '').slice(0, 48) + '」删除后音箱将不再记得。',
        okText: '确认删除'
      });
      if (!ok) return;
      delBtn.disabled = true;
      editBtn.disabled = true;
      try {
        const dr = await fetch(BASE + '/notes/del', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ id: n.id })
        });
        const dj = await dr.json().catch(() => ({}));
        if (dj.ok) {
          if (editingId === n.id) setEditMode(null);
          showToast('已删掉这条备忘', 'success');
          loadNotes();
        } else {
          setStatus($('nmsg'), 'error', '删除失败：' + (dj.error || ('请求异常 ' + dr.status)));
          delBtn.disabled = false;
          editBtn.disabled = false;
        }
      } catch {
        setStatus($('nmsg'), 'error', '删除失败：网络不太稳，请稍后再试');
        delBtn.disabled = false;
        editBtn.disabled = false;
      }
    };

    ops.appendChild(editBtn);
    ops.appendChild(delBtn);
    foot.appendChild(timeEl);
    foot.appendChild(ops);
    card.appendChild(body);
    card.appendChild(foot);
    listEl.appendChild(card);
  });
  highlightEditingCard();
}

async function loadNotes() {
  const listEl = $('nlist');
  if (!allNotes.length) {
    listEl.innerHTML = '<div class="skeleton tall" style="margin-bottom:10px"></div><div class="skeleton tall"></div>';
  }
  try {
    const r = await fetch(BASE + '/notes');
    if (!r.ok) throw new Error('HTTP ' + r.status);
    const j = await r.json().catch(() => ({}));
    allNotes = Array.isArray(j.notes) ? j.notes : [];
    renderNotesList();
  } catch {
    listEl.innerHTML = '';
    const errBox = document.createElement('div');
    errBox.className = 'empty-state';
    errBox.innerHTML = '<p>记忆本读取失败，网络可能有点慢。</p>';
    const retry = document.createElement('button');
    retry.type = 'button';
    retry.className = 'btn-secondary';
    retry.style.marginTop = '14px';
    retry.textContent = '重新加载';
    retry.onclick = loadNotes;
    errBox.appendChild(retry);
    listEl.appendChild(errBox);
  }
}

$('nsave').onclick = async () => {
  if (isSavingNote) return;
  const text = noteInput.value.trim();
  if (!text) {
    setStatus($('nmsg'), 'error', '先写点内容吧');
    noteInput.focus();
    return;
  }

  isSavingNote = true;
  $('nsave').disabled = true;
  const wasEditing = editingId !== null;
  $('nsaveText').textContent = wasEditing ? '正在保存…' : '正在记下…';
  setStatus($('nmsg'), 'loading', '正在保存到家里记忆本…');

  try {
    const r = await fetch(BASE + '/notes/save', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id: editingId, text })
    });
    const j = await r.json().catch(() => ({}));
    if (j.ok) {
      const doneMsg = j.action === 'updated' ? '备忘已更新' : '已记到家庭记忆本';
      setStatus($('nmsg'), 'success', doneMsg);
      showToast(doneMsg, 'success');
      setEditMode(null);
      loadNotes();
    } else {
      setStatus($('nmsg'), 'error', '保存失败：' + (j.error || ('请求异常 ' + r.status)));
    }
  } catch {
    setStatus($('nmsg'), 'error', '保存失败：网络不太稳，请稍后再试');
  } finally {
    isSavingNote = false;
    $('nsave').disabled = false;
    $('nsaveText').textContent = editingId !== null ? '保存修改' : '记下来';
  }
};

// ---- 节目单 ----
let mediaLoadedOnce = false;
let mediaLoading = false;

function renderMediaSkeleton() {
  $('mediaRadio').innerHTML =
    '<div class="skeleton"></div><div class="skeleton"></div>' +
    '<div class="skeleton"></div><div class="skeleton"></div>';
  $('mediaPodcast').innerHTML =
    '<div class="skeleton tall"></div><div class="skeleton tall"></div>';
}

async function loadMedia(forceRefresh = false) {
  if (mediaLoading) return;
  mediaLoading = true;
  const icon = $('mediaRefreshIcon');
  const btn = $('mediaRefresh');
  icon.classList.add('spin');
  btn.disabled = true;
  if (!mediaLoadedOnce) renderMediaSkeleton();

  try {
    const url = BASE + '/media' + (forceRefresh ? '?refresh=1' : '');
    const r = await fetch(url);
    const j = await r.json().catch(() => ({}));
    if (!j.ok) throw new Error('bad');
    mediaLoadedOnce = true;
    renderRadios(j.radio || []);
    renderPodcasts(j.podcast || []);
    if (forceRefresh) showToast('节目单状态已刷新', 'success', 1800);
  } catch {
    $('mediaRadio').innerHTML = '<div class="empty-state" style="grid-column:1/-1"><p>节目单加载失败，点右上角刷新重试</p></div>';
    $('mediaPodcast').innerHTML = '';
  } finally {
    mediaLoading = false;
    icon.classList.remove('spin');
    btn.disabled = false;
  }
}

function renderRadios(items) {
  const box = $('mediaRadio');
  box.innerHTML = '';
  const onlineN = items.filter(x => x.online).length;
  $('radioCount').textContent = items.length ? (onlineN + ' / ' + items.length + ' 在线') : '暂无';
  if (!items.length) {
    box.innerHTML = '<div class="empty-state" style="grid-column:1/-1"><p>暂未配置电台</p></div>';
    return;
  }
  items.forEach((it, idx) => {
    const card = document.createElement('button');
    card.type = 'button';
    card.className = 'radio-card';
    card.style.animationDelay = Math.min(idx * 30, 180) + 'ms';

    const top = document.createElement('div');
    top.className = 'radio-top';

    const ic = document.createElement('span');
    ic.className = 'radio-icon' + (it.online ? '' : ' off');
    ic.innerHTML = ICONS.radio;

    const st = document.createElement('span');
    st.className = 'status-chip ' + (it.online ? 'on' : 'off');
    st.innerHTML = (it.online ? '<span class="pulse-dot"></span>' : '<span class="pulse-dot amber"></span>') +
      '<span>' + (it.online ? '可播' : '未通') + '</span>';

    top.appendChild(ic);
    top.appendChild(st);

    const name = document.createElement('div');
    name.className = 'radio-name';
    name.textContent = it.name;

    card.appendChild(top);
    card.appendChild(name);

    if (it.currentProgram) {
      const epg = document.createElement('div');
      epg.className = 'radio-epg';
      const tag = document.createElement('span');
      tag.className = 'radio-epg-tag';
      tag.textContent = '在播';
      const prog = document.createElement('span');
      prog.textContent = it.currentProgram;
      epg.appendChild(tag);
      epg.appendChild(prog);
      if (it.currentSlot) {
        const slot = document.createElement('span');
        slot.className = 'radio-epg-slot';
        slot.textContent = it.currentSlot;
        epg.appendChild(slot);
      }
      card.appendChild(epg);
    } else {
      const cue = document.createElement('div');
      cue.className = 'voice-cue';
      cue.textContent = '说「放' + it.name + '」';
      card.appendChild(cue);
    }

    card.onclick = () => showToast('对音箱说：「小爱同学，放' + it.name + '」', 'mic', 3000);
    box.appendChild(card);
  });
}

function renderPodcasts(items) {
  const box = $('mediaPodcast');
  box.innerHTML = '';
  if (!items.length) {
    box.innerHTML = '<div class="empty-state"><p>暂未配置播客</p></div>';
    return;
  }
  items.forEach((it, idx) => {
    const card = document.createElement('button');
    card.type = 'button';
    card.className = 'podcast-card';
    card.style.animationDelay = Math.min(idx * 35, 180) + 'ms';

    const ic = document.createElement('span');
    ic.className = 'podcast-icon';
    ic.innerHTML = ICONS.podcast;

    const main = document.createElement('div');
    main.className = 'podcast-main';

    const top = document.createElement('div');
    top.className = 'podcast-top';

    const name = document.createElement('span');
    name.className = 'podcast-name';
    name.textContent = it.name;
    top.appendChild(name);

    if (it.latestDate) {
      const dt = document.createElement('span');
      dt.className = 'date-pill';
      dt.textContent = it.latestDate;
      top.appendChild(dt);
    }

    const ep = document.createElement('div');
    ep.className = 'podcast-ep' + (it.latestTitle ? '' : ' empty');
    ep.textContent = it.latestTitle || '点播一次后自动同步最新一集';

    main.appendChild(top);
    main.appendChild(ep);
    card.appendChild(ic);
    card.appendChild(main);
    card.onclick = () => showToast('对音箱说：「小爱同学，放' + it.name + '」', 'mic', 3000);
    box.appendChild(card);
  });
}

$('mediaRefresh').onclick = () => loadMedia(true);

// ---- Tab 切换（平滑滑动指示器） ----
const TAB_MAP = [
  { key: 'msg', btn: 'tabMsg', panel: 'panelMsg' },
  { key: 'note', btn: 'tabNote', panel: 'panelNote' },
  { key: 'media', btn: 'tabMedia', panel: 'panelMedia' }
];

function showTab(which) {
  const idx = TAB_MAP.findIndex(t => t.key === which);
  const safeIdx = idx >= 0 ? idx : 0;
  $('tabBar').dataset.idx = String(safeIdx);

  TAB_MAP.forEach((t, i) => {
    const on = i === safeIdx;
    $(t.panel).hidden = !on;
    $(t.btn).classList.toggle('on', on);
    $(t.btn).setAttribute('aria-selected', String(on));
  });

  if (which === 'note') loadNotes();
  if (which === 'media') loadMedia(false);
}

$('tabMsg').onclick = () => showTab('msg');
$('tabNote').onclick = () => showTab('note');
$('tabMedia').onclick = () => showTab('media');
</script>
</body>
</html>
"""

async def h_page(req):
    if req.match_info.get('code') is not None:
        ip = req.remote or '?'
        if code_miss_blocked(ip):
            return web.Response(status=429)
        kind, person = resolve_code(req)
        if kind is None:
            if req.match_info.get('code') != 'favicon.ico':
                code_miss_hit(ip)
            return web.Response(status=404)
        if kind == 'shared':
            return web.Response(text=NOTICE_PAGE, content_type='text/html')
        names = [person['name']]
        return web.Response(text=PAGE.replace('__PEOPLE__', json.dumps(names, ensure_ascii=False)),
                            content_type='text/html')
    # 长链接（/m/...）已退役（2026-12-06 用户决定：只保留个人短码链接）
    return web.Response(text=NOTICE_PAGE, content_type='text/html')

async def h_send(req):
    global entries
    code_person = None
    if req.match_info.get('code') is not None:
        if code_miss_blocked(req.remote or '?'):
            return web.json_response({'ok': False, 'error': '尝试过于频繁，稍后再试'}, status=429)
        kind, code_person = resolve_code(req)
        if kind is None:
            code_miss_hit(req.remote or '?')
            return web.Response(status=404)
        if kind == 'shared':
            return web.Response(status=404)
    else:
        return web.Response(status=404)
    now = time.time()
    ip = req.remote or '?'
    bucket = rate_ip.setdefault(ip, deque())
    while bucket and now - bucket[0] > 60:
        bucket.popleft()
    while rate_global and now - rate_global[0] > 60:
        rate_global.popleft()
    if len(bucket) >= 10 or len(rate_global) >= 30:
        return web.json_response({'ok': False, 'error': '发送太频繁，稍后再试'}, status=429)
    try:
        j = await req.json()
    except Exception:
        return web.json_response({'ok': False, 'error': 'bad json'}, status=400)
    if ptoken_invalid(req):
        return web.Response(status=404)
    locked = locked_person(req)
    from_name = locked['name'] if locked else (code_person['name'] if code_person else str(j.get('fromName', '')))
    text = str(j.get('text', '')).strip()
    if from_name not in [p['name'] for p in people]:
        return web.json_response({'ok': False, 'error': '发信人不在名单'}, status=400)
    if not text or len(text) > 300:
        return web.json_response({'ok': False, 'error': '内容为空或超过 300 字'}, status=400)
    bucket.append(now)
    rate_global.append(now)
    deliver_at = j.get('deliverAt')
    scheduled = False
    if deliver_at is not None:
        if isinstance(deliver_at, bool) or not isinstance(deliver_at, (int, float)):
            return web.json_response({'ok': False, 'error': '播报时间不对'}, status=400)
        if deliver_at > now + 24 * 3600:
            return web.json_response({'ok': False, 'error': '只能预约 24 小时内的时间'}, status=400)
        if deliver_at > now + 30:
            if deliver_at_in_night(float(deliver_at)):
                return web.json_response({'ok': False, 'error': '播报时间在夜间免打扰时段（21:30–07:00），请换个时间'}, status=400)
            deliver_at = float(deliver_at)
            scheduled = True
        else:
            deliver_at = None
    night = is_night(datetime.now(TZ))
    e = {
        'id': hashlib.sha1(f'{from_name}|{now}|{text}'.encode()).hexdigest()[:16],
        'fromName': from_name, 'text': text, 'at': now,
        'state': 'held' if night else 'queued',
        'inflightUntil': 0, 'nightNoticeSent': False,
    }
    if scheduled:
        e['deliverAt'] = deliver_at
        e['state'] = 'queued'
    entries.append(e)
    save_jsonl(QUEUE_PATH, entries)
    log(f"queued id={e['id']} from={from_name} state={e['state']} len={len(text)}" + (f" deliverAt={fmt_time(deliver_at)}" if scheduled else ""))
    if scheduled:
        return web.json_response({'ok': True, 'scheduled': True, 'deliverAt': deliver_at})
    return web.json_response({'ok': True, 'held': night})

async def h_notes_list(req):
    if req.match_info.get('code') is not None:
        if code_miss_blocked(req.remote or '?'):
            return web.Response(status=429)
        if code_invalid(req):
            code_miss_hit(req.remote or '?')
            return web.Response(status=404)
        if resolve_code(req)[0] == 'shared':
            return web.Response(status=404)
    else:
        return web.Response(status=404)
    if ptoken_invalid(req):
        return web.Response(status=404)
    book = load_notes()
    notes = sorted(book['notes'], key=lambda n: n.get('updatedAt', ''), reverse=True)
    return web.json_response({'notes': notes})

async def h_notes_save(req):
    if req.match_info.get('code') is not None:
        if code_miss_blocked(req.remote or '?'):
            return web.Response(status=429)
        if code_invalid(req):
            code_miss_hit(req.remote or '?')
            return web.Response(status=404)
        if resolve_code(req)[0] == 'shared':
            return web.Response(status=404)
    else:
        return web.Response(status=404)
    if ptoken_invalid(req):
        return web.Response(status=404)
    try:
        j = await req.json()
    except Exception:
        return web.json_response({'ok': False, 'error': 'bad json'}, status=400)
    text = str(j.get('text', '')).strip()
    if not text or len(text) > 300:
        return web.json_response({'ok': False, 'error': '内容为空或超过 300 字'}, status=400)
    if is_sensitive_note(text):
        return web.json_response({'ok': False, 'error': '含敏感信息（密码/证件号等），不能存'}, status=400)
    book = load_notes()
    ts = now_str()
    nid = j.get('id')
    if nid is not None:
        target = next((n for n in book['notes'] if n.get('id') == nid), None)
        if not target:
            return web.json_response({'ok': False, 'error': '这条备忘不存在'}, status=404)
        target['prevText'] = target['text']
        target['prevAt'] = target['updatedAt']
        target['text'] = text
        target['key'] = extract_note_key(text)
        target['updatedAt'] = ts
        save_notes(book)
        log(f'note edited via web id={nid}')
        return web.json_response({'ok': True, 'action': 'updated', 'note': target})
    r = apply_note_write(book, text, ts)
    save_notes(book)
    log(f"note {r['action']} via web id={r['note']['id']} key={r['note'].get('key')}")
    return web.json_response({'ok': True, 'action': r['action'], 'note': r['note']})

async def h_notes_del(req):
    if req.match_info.get('code') is not None:
        if code_miss_blocked(req.remote or '?'):
            return web.Response(status=429)
        if code_invalid(req):
            code_miss_hit(req.remote or '?')
            return web.Response(status=404)
        if resolve_code(req)[0] == 'shared':
            return web.Response(status=404)
    else:
        return web.Response(status=404)
    if ptoken_invalid(req):
        return web.Response(status=404)
    try:
        j = await req.json()
    except Exception:
        return web.json_response({'ok': False, 'error': 'bad json'}, status=400)
    book = load_notes()
    before = len(book['notes'])
    book['notes'] = [n for n in book['notes'] if n.get('id') != j.get('id')]
    if len(book['notes']) == before:
        return web.json_response({'ok': False, 'error': '这条备忘不存在'}, status=404)
    save_notes(book)
    log(f"note deleted via web id={j.get('id')}")
    return web.json_response({'ok': True})

async def h_pending_list(req):
    # 仅个人短码链接可用；列表内容对所有打开页面的人可见（用户 2026-12-06 决定）
    if req.match_info.get('code') is None:
        return web.Response(status=404)
    if code_miss_blocked(req.remote or '?'):
        return web.Response(status=429)
    kind, person = resolve_code(req)
    if kind != 'person':
        code_miss_hit(req.remote or '?')
        return web.Response(status=404)
    return web.json_response({'ok': True, 'items': public_pending(entries), 'history': public_history(history)})

MEDIA_PROGRAMMES_PATH = '/opt/migpt/data/programmes.json'
MEDIA_PODCAST_CACHE_PATH = '/opt/migpt/data/podcast-cache.json'
_probe_cache = {'at': 0.0, 'map': {}}
_media_lock = asyncio.Lock()
# 云听 Web 前端公开的只读签名常量（任何访客打开 radio.cn 网页版即可见），非个人凭据
EPG_API_KEY = 'f0fc4c668392f9f9a447e48584c214ee'
EPG_BASE = 'https://ytmsout.radio.cn'
_epg_day_cache = {}


def _fmt_pubdate(s):
    try:
        dt = email.utils.parsedate_to_datetime(str(s or ''))
        if dt is None:
            return ''
        return dt.astimezone(ZoneInfo('Asia/Shanghai')).strftime('%m-%d')
    except Exception:
        return ''


def media_view(programmes, pcache, probe_map):
    radio, podcast = [], []
    for p in programmes or []:
        if p.get('type') == 'radio':
            radio.append({'name': p.get('name', ''), 'online': bool(probe_map.get(p.get('name')))})
        elif p.get('type') == 'podcast':
            eps = ((pcache or {}).get(p.get('name')) or {}).get('episodes') or []
            if eps:
                podcast.append({'name': p.get('name', ''), 'latestTitle': eps[0].get('title', ''), 'latestDate': _fmt_pubdate(eps[0].get('pubDate', ''))})
            else:
                podcast.append({'name': p.get('name', ''), 'latestTitle': '', 'latestDate': ''})
    return {'radio': radio, 'podcast': podcast}


def _probe_url(url):
    try:
        req = urllib.request.Request(url, method='HEAD', headers={'User-Agent': 'wx-relay-probe'})
        with urllib.request.urlopen(req, timeout=2) as r:
            return r.status < 400
    except Exception as e:
        code = getattr(e, 'code', None)
        if code is not None and code not in (403, 405, 501):
            return False
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'wx-relay-probe'})
        with urllib.request.urlopen(req, timeout=2) as r:
            r.read(64)
            return r.status < 400
    except Exception:
        return False


def _probe_one(p):
    for url in (p.get('url'), p.get('backupUrl')):
        if url and _probe_url(url):
            return True
    return False


def pick_current_epg(items, now_ms):
    for it in items or []:
        try:
            if it['start'] <= now_ms < it['end']:
                return it
        except Exception:
            continue
    return None


def _fmt_slot(start_ms, end_ms):
    try:
        f = lambda ms: datetime.fromtimestamp(ms / 1000, ZoneInfo('Asia/Shanghai')).strftime('%H:%M')
        return f"{f(start_ms)}–{f(end_ms)}"
    except Exception:
        return ''


def _fetch_epg_day(epg_id, date_str):
    ts = str(int(time.time() * 1000))
    ps = f'broadcastId={epg_id}&date={date_str}'
    sign = hashlib.md5(f'{ps}&timestamp={ts}&key={EPG_API_KEY}'.encode()).hexdigest().upper()
    url = f'{EPG_BASE}/web/appProgram/listByDate?{ps}'
    req = urllib.request.Request(url, headers={'Content-Type': 'application/json', 'equipmentId': '0000',
                                                'platformCode': 'WEB', 'timestamp': ts, 'sign': sign,
                                                'User-Agent': 'Mozilla/5.0'})
    with urllib.request.urlopen(req, timeout=3) as r:
        data = json.loads(r.read().decode('utf-8'))
    if data.get('code') != 0:
        raise ValueError('epg bad code')
    out = []
    for it in data.get('data') or []:
        try:
            out.append({'name': it.get('programName') or '', 'start': int(it['startTime']), 'end': int(it['endTime'])})
        except Exception:
            continue
    return out


async def _epg_items(epg_id):
    date_str = datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d')
    key = (date_str, str(epg_id))
    for k in [k for k in _epg_day_cache if k[0] != date_str]:
        del _epg_day_cache[k]
    ent = _epg_day_cache.get(key)
    now = time.time()
    if ent and (ent['ok'] or now - ent['at'] < 900):
        return ent['items']
    loop = asyncio.get_running_loop()
    try:
        items = await loop.run_in_executor(None, _fetch_epg_day, epg_id, date_str)
        _epg_day_cache[key] = {'ok': True, 'items': items, 'at': now}
        return items
    except Exception:
        _epg_day_cache[key] = {'ok': False, 'items': [], 'at': now}
        return []


async def build_media(force=False):
    try:
        with open(MEDIA_PROGRAMMES_PATH, encoding='utf-8') as f:
            programmes = json.load(f)
    except Exception:
        programmes = []
    try:
        with open(MEDIA_PODCAST_CACHE_PATH, encoding='utf-8') as f:
            pcache = json.load(f)
    except Exception:
        pcache = {}
    radios = [p for p in programmes if p.get('type') == 'radio']
    now = time.time()
    if radios and (force or not _probe_cache['map'] or now - _probe_cache['at'] > 480
                   or any(p.get('name') not in _probe_cache['map'] for p in radios)):
        loop = asyncio.get_running_loop()
        oks = await asyncio.gather(*[loop.run_in_executor(None, _probe_one, p) for p in radios])
        _probe_cache['map'] = {p.get('name'): ok for p, ok in zip(radios, oks)}
        _probe_cache['at'] = now
    view = media_view(programmes, pcache, _probe_cache['map'])
    epg_by_name = {p.get('name'): str(p.get('epgId')) for p in radios if p.get('epgId')}
    if epg_by_name:
        ids = list(dict.fromkeys(epg_by_name.values()))
        results = await asyncio.gather(*[_epg_items(i) for i in ids])
        items_by_id = dict(zip(ids, results))
        now_ms = int(time.time() * 1000)
        for item in view['radio']:
            eid = epg_by_name.get(item['name'])
            cur = pick_current_epg(items_by_id.get(eid), now_ms) if eid else None
            item['currentProgram'] = cur['name'] if cur else ''
            item['currentSlot'] = _fmt_slot(cur['start'], cur['end']) if cur else ''
    return view


async def h_media(req):
    # 仅个人短码链接可用，防爆破与待播报列表同款
    if req.match_info.get('code') is None:
        return web.Response(status=404)
    if code_miss_blocked(req.remote or '?'):
        return web.Response(status=429)
    kind, person = resolve_code(req)
    if kind != 'person':
        code_miss_hit(req.remote or '?')
        return web.Response(status=404)
    async with _media_lock:
        force = req.query.get('refresh') == '1' and time.time() - _probe_cache['at'] > 15
        data = await build_media(force=force)
    return web.json_response({'ok': True, **data})


async def h_pending_cancel(req):
    global entries
    if req.match_info.get('code') is None:
        return web.Response(status=404)
    if code_miss_blocked(req.remote or '?'):
        return web.Response(status=429)
    kind, person = resolve_code(req)
    if kind != 'person':
        code_miss_hit(req.remote or '?')
        return web.Response(status=404)
    try:
        j = await req.json()
    except Exception:
        return web.json_response({'ok': False, 'error': 'bad json'}, status=400)
    eid = str(j.get('id', ''))
    before = len(entries)
    entries = [e for e in entries if e['id'] != eid]
    if len(entries) == before:
        return web.json_response({'ok': False, 'error': '这条留言已经播出或不存在了'}, status=404)
    save_jsonl(QUEUE_PATH, entries)
    log(f"pending cancelled id={eid} by={person['name']}")
    return web.json_response({'ok': True})

async def h_q_pending_list(req):
    if not check_secret(req):
        return web.Response(status=404)
    if not ip_allowed(req):
        return web.Response(status=403)
    return web.json_response({'ok': True, 'items': public_pending(entries)})

async def h_pending(req):
    global entries, _last_state_save
    if not check_secret(req):
        return web.Response(status=404)
    if not ip_allowed(req):
        return web.Response(status=403)
    now = time.time()
    state['lastPollAt'] = now
    if now - _last_state_save >= 60:
        _last_state_save = now
        save_state(state)
    night = is_night(datetime.now(TZ))
    entries, archived, sweep_notices = sweep(entries, now)
    notices = list(sweep_notices)
    if archived:
        with open(ARCHIVE_PATH, 'a', encoding='utf8') as f:
            for a in archived:
                f.write(json.dumps(a, ensure_ascii=False) + '\n')
        save_jsonl(QUEUE_PATH, entries)
        for a in archived:
            log(f"archived id={a['id']} from={a['fromName']}")
            history[:] = history_append(history, {'id': a['id'], 'fromName': a['fromName'],
                                                  'text': a['text'], 'at': a['at'],
                                                  'spokenAt': None, 'status': 'expired',
                                                  'replyText': None, 'replyAt': None})
        save_jsonl(HISTORY_PATH, history)
    od_notices, od_changed = overdue_notices(entries, now)
    if od_notices:
        notices.extend(od_notices)
    if od_changed:
        save_jsonl(QUEUE_PATH, entries)
    item = None
    if req.query.get('ready') == '1':
        try:
            last_turn = float(req.query.get('lastturn') or 0)
        except (TypeError, ValueError):
            last_turn = 0
        e = pick_deliverable(entries, now, night, last_turn)
        if e:
            e['inflightUntil'] = now + LEASE_S
            save_jsonl(QUEUE_PATH, entries)
            item = {'id': e['id'], 'fromName': e['fromName'], 'text': e['text'], 'at': e['at']}
    return web.json_response({'item': item, 'notices': notices})

async def h_ack(req):
    global entries
    if not check_secret(req):
        return web.Response(status=404)
    if not ip_allowed(req):
        return web.Response(status=403)
    j = await req.json()
    target = next((e for e in entries if e['id'] == j.get('id')), None)
    before = len(entries)
    entries = [e for e in entries if e['id'] != j.get('id')]
    if len(entries) != before:
        save_jsonl(QUEUE_PATH, entries)
        log(f"ack id={j.get('id')}")
        if target:
            history[:] = history_append(history, {'id': target['id'], 'fromName': target['fromName'],
                                                  'text': target['text'], 'at': target['at'],
                                                  'spokenAt': time.time(), 'status': 'spoken',
                                                  'replyText': None, 'replyAt': None})
            save_jsonl(HISTORY_PATH, history)
    return web.json_response({'ok': True})

async def h_report_reply(req):
    if not check_secret(req):
        return web.Response(status=404)
    if not ip_allowed(req):
        return web.Response(status=403)
    try:
        j = await req.json()
    except Exception:
        return web.json_response({'ok': False, 'error': 'bad json'}, status=400)
    for h in history:
        if h['id'] == j.get('id'):
            h['status'] = 'replied'
            h['replyText'] = str(j.get('text', ''))[:500]
            h['replyAt'] = time.time()
            save_jsonl(HISTORY_PATH, history)
            log(f"reply reported id={h['id']} from={h['fromName']}")
            return web.json_response({'ok': True})
    return web.json_response({'ok': False, 'error': 'not found'}, status=404)

async def h_report_noreply(req):
    if not check_secret(req):
        return web.Response(status=404)
    if not ip_allowed(req):
        return web.Response(status=403)
    try:
        j = await req.json()
    except Exception:
        return web.json_response({'ok': False, 'error': 'bad json'}, status=400)
    for h in history:
        if h['id'] == j.get('id'):
            if h['status'] == 'spoken':
                h['status'] = 'noreply'
                save_jsonl(HISTORY_PATH, history)
            return web.json_response({'ok': True})
    return web.json_response({'ok': False, 'error': 'not found'}, status=404)

NOTICE_PAGE = ('<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
               '<meta name="viewport" content="width=device-width, initial-scale=1">'
               '<title>链接已停用</title></head><body>'
               '<p>这个链接已经停用了。</p>'
               '<p>请使用你自己的专属短链接打开留言页；如果还没拿到，问一下家里人。</p>'
               '</body></html>')

ROOT_PAGE = ('<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
             '<title>家里留言板</title></head><body>'
             '<p>家里留言板服务运行中。</p></body></html>')


async def h_root(req):
    return web.Response(text=ROOT_PAGE, content_type='text/html')

async def h_robots(req):
    return web.Response(text='User-agent: *\nDisallow: /\n', content_type='text/plain')

async def h_health(req):
    return web.json_response({'ok': True})

async def watchdog_loop():
    global state
    while True:
        await asyncio.sleep(60)
        try:
            prune_rate_dicts(time.time())
            action, ns = decide_watchdog(state, time.time())
            if ns != state:
                state = ns
                save_state(state)
            if action == 'alert':
                await asyncio.to_thread(watchdog_push, '⚠️ 告警 · 主容器失联',
                                        f'已超过 3 分钟未收到音箱主进程心跳，容器可能已停止。\n\n▸ 处理：登录服务器检查 docker ps 与容器日志\n▸ 时间：{fmt_time(time.time())}')
            elif action == 'recover':
                await asyncio.to_thread(watchdog_push, '✅ 已恢复 · 主容器在线',
                                        f'主进程心跳已稳定恢复 5 分钟，留言与语音服务正常。\n\n▸ 时间：{fmt_time(time.time())}')
        except Exception as e:
            log(f'watchdog error: {e}')

@web.middleware
async def security_headers(req, handler):
    resp = await handler(req)
    resp.headers['Referrer-Policy'] = 'no-referrer'
    resp.headers['X-Robots-Tag'] = 'noindex, nofollow'
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.headers['Server'] = 'relay'
    return resp

async def on_startup(app):
    asyncio.create_task(watchdog_loop())
    log(f'wx-relay started on {PORT}, queue={len(entries)}, people={[p["name"] for p in people]}')

app = web.Application(middlewares=[security_headers])
app.router.add_get('/health', h_health)
app.router.add_get('/', h_root)
app.router.add_get('/robots.txt', h_robots)
app.router.add_get('/m/{secret}', h_page)
app.router.add_post('/m/{secret}/send', h_send)
app.router.add_get('/m/{secret}/notes', h_notes_list)
app.router.add_post('/m/{secret}/notes/save', h_notes_save)
app.router.add_post('/m/{secret}/notes/del', h_notes_del)
app.router.add_get('/m/{secret}/p/{ptoken}', h_page)
app.router.add_post('/m/{secret}/p/{ptoken}/send', h_send)
app.router.add_get('/m/{secret}/p/{ptoken}/notes', h_notes_list)
app.router.add_post('/m/{secret}/p/{ptoken}/notes/save', h_notes_save)
app.router.add_post('/m/{secret}/p/{ptoken}/notes/del', h_notes_del)
app.router.add_get('/{code}', h_page)
app.router.add_post('/{code}/send', h_send)
app.router.add_get('/{code}/pending', h_pending_list)
app.router.add_get('/{code}/media', h_media)
app.router.add_post('/{code}/pending/cancel', h_pending_cancel)
app.router.add_get('/{code}/notes', h_notes_list)
app.router.add_post('/{code}/notes/save', h_notes_save)
app.router.add_post('/{code}/notes/del', h_notes_del)
app.router.add_get('/q/{secret}/pending', h_pending)
app.router.add_get('/q/{secret}/pending-list', h_q_pending_list)
app.router.add_post('/q/{secret}/ack', h_ack)
app.router.add_post('/q/{secret}/report-reply', h_report_reply)
app.router.add_post('/q/{secret}/report-noreply', h_report_noreply)
app.on_startup.append(on_startup)

async def _main():
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, '0.0.0.0', PORT).start()
    # port 80 disabled (user decision 2026-12-06: 8092 only)
    cert = os.path.join(BASE, 'tls', 'fullchain.pem')
    key = os.path.join(BASE, 'tls', 'privkey.pem')
    if os.path.exists(cert) and os.path.exists(key):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        await web.TCPSite(runner, '0.0.0.0', 443, ssl_context=ctx).start()
        log('listening on port 443 (https)')
    else:
        log('no tls cert yet, https off')
    await asyncio.Event().wait()

if __name__ == '__main__':
    asyncio.run(_main())
