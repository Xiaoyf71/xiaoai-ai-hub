#!/usr/bin/env python3
"""Unit tests for wx-relay pure helpers with fabricated times."""
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, '/opt/wx-relay')
from relay import is_night, sweep, overdue_notices, pick_deliverable, decide_watchdog, find_person_by_token, find_person_by_code, deliver_at_in_night, public_pending, public_history, history_append, media_view, _fmt_pubdate, pick_current_epg, _fmt_slot

TZ = ZoneInfo('Asia/Shanghai')
fails = []
total = [0]

def check(name, got, want):
    total[0] += 1
    ok = got == want
    if not ok:
        fails.append(name)
    print(f"{'PASS' if ok else 'FAIL'} {name}: got={got} want={want}")

def dt(day, h, m):
    return datetime(2026, 12, day, h, m, tzinfo=TZ)

# is_night: 21:30-07:00
check('night 21:29', is_night(dt(5, 21, 29)), False)
check('night 21:30', is_night(dt(5, 21, 30)), True)
check('night 23:59', is_night(dt(5, 23, 59)), True)
check('night 00:30', is_night(dt(6, 0, 30)), True)
check('night 06:59', is_night(dt(6, 6, 59)), True)
check('night 07:00', is_night(dt(6, 7, 0)), False)
check('night 12:00', is_night(dt(6, 12, 0)), False)

NOW = dt(6, 12, 0).timestamp()  # Saturday noon

def entry(state, age_s, inflight=0):
    return {'id': f'{state}-{age_s}', 'fromName': 'me', 'text': 'x', 'at': NOW - age_s,
            'state': state, 'inflightUntil': inflight, 'nightNoticeSent': False}

# sweep: daytime queued >2h expires; fresh stays; held exempt from 2h but >24h expires
kept, arch, notices = sweep([entry('queued', 3 * 3600), entry('queued', 600),
                             entry('held', 3 * 3600), entry('held', 25 * 3600)], NOW)
check('sweep kept', sorted(e['id'] for e in kept), ['held-10800', 'queued-600'])
check('sweep archived', sorted(e['id'] for e in arch), ['held-90000', 'queued-10800'])
check('sweep notices', len(notices), 2)

# pick_deliverable: night -> None; leased skipped; oldest first
check('pick night', pick_deliverable([entry('queued', 60)], NOW, night=True), None)
check('pick leased', pick_deliverable([entry('queued', 60, inflight=NOW + 30)], NOW, night=False), None)
two = [entry('queued', 600), entry('queued', 60)]
check('pick oldest', pick_deliverable(two, NOW, night=False)['id'], 'queued-600')
held = [entry('held', 13 * 3600)]  # 昨夜 23:00 暂存
check('pick held no turn', pick_deliverable(held, NOW, night=False), None)
check('pick held turn pre-7am', pick_deliverable(held, NOW, False, NOW - int(5.5 * 3600)), None)
check('pick held turn after 7am', pick_deliverable(held, NOW, False, NOW - 4 * 3600)['id'], 'held-46800')

# history: append cap + public shaping (newest first, cap 10)
hb = {'id': 'h1', 'fromName': 'me', 'text': 'x', 'at': NOW - 100, 'spokenAt': NOW - 90, 'status': 'spoken', 'replyText': None, 'replyAt': None}
check('hist append', [h['id'] for h in history_append([], hb)], ['h1'])
big = [dict(hb, id=f'h{i}', at=NOW - 1000 + i, spokenAt=NOW - 900 + i) for i in range(35)]
check('hist cap 30', len(history_append(big, hb)), 30)
ph = public_history(big)
check('hist public cap 10', len(ph), 10)
check('hist public newest first', ph[0]['id'], 'h34')
hb2 = dict(hb, id='h2', at=NOW - 5000, spokenAt=NOW - 4900, replyAt=NOW - 50)
check('hist sort replyAt wins', public_history([hb, hb2])[0]['id'], 'h2')

# scheduled delivery: adjust_deliver_at + pick/sweep 对 deliverAt 的处理
def ts(day, h, m):
    return dt(day, h, m).timestamp()
check('dat noon', deliver_at_in_night(ts(6, 15, 0)), False)
check('dat 21:29', deliver_at_in_night(ts(6, 21, 29)), False)
check('dat 21:30', deliver_at_in_night(ts(6, 21, 30)), True)
check('dat 23:00', deliver_at_in_night(ts(6, 23, 0)), True)
check('dat 03:00', deliver_at_in_night(ts(6, 3, 0)), True)
check('dat 06:59', deliver_at_in_night(ts(6, 6, 59)), True)
check('dat 07:00', deliver_at_in_night(ts(6, 7, 0)), False)
def sentry(age_s, dat):
    e = entry('queued', age_s)
    e['deliverAt'] = dat
    return e
check('pick future scheduled', pick_deliverable([sentry(60, NOW + 600)], NOW, night=False), None)
check('pick due scheduled', pick_deliverable([sentry(60, NOW - 60)], NOW, night=False)['id'], 'queued-60')
kept2, arch2, _n2 = sweep([sentry(600, NOW + 3600)], NOW)
check('sweep future scheduled kept', [e['id'] for e in kept2], ['queued-600'])
kept3, arch3, _n3 = sweep([sentry(3 * 3600, NOW - 3 * 3600)], NOW)
check('sweep overdue scheduled archived', [e['id'] for e in arch3], ['queued-10800'])
kept4, arch4, _n4 = sweep([sentry(3 * 3600, NOW - 1800)], NOW)
check('sweep due scheduled within 2h kept', [e['id'] for e in kept4], ['queued-10800'])

# overdue_notices: 预约到点 30 分钟未播只提醒一次
n_od, ch_od = overdue_notices([sentry(3600, NOW - 600)], NOW)
check('overdue 10min none', (len(n_od), ch_od), (0, False))
od_e = sentry(3600, NOW - 1801)
n_od, ch_od = overdue_notices([od_e], NOW)
check('overdue 30min fires', (len(n_od), ch_od, n_od[0]['to'], n_od[0]['title']), (1, True, 'me', '⏰ 留言播报延迟'))
check('overdue desp excerpt', n_od[0]['desp'][:3], '「x」')
n_od, ch_od = overdue_notices([od_e], NOW + 900)
check('overdue only once', (len(n_od), ch_od), (0, False))
n_od, _ch = overdue_notices([entry('queued', 3600)], NOW)
check('overdue queued no deliverAt fires (v10)', len(n_od), 1)
# v10: 日间 queued 立即播报件同样 15 分钟提醒；held 不提醒；夜间原因切换
n_q, ch_q = overdue_notices([entry('queued', 1000)], NOW)
check('overdue queued 15min fires', (len(n_q), ch_q, n_q[0]['title']), (1, True, '⏰ 留言播报延迟'))
n_q2, _cq = overdue_notices([entry('queued', 600)], NOW)
check('overdue queued 10min none', len(n_q2), 0)
n_h, _ch2 = overdue_notices([entry('held', 1000)], NOW)
check('overdue held skipped', len(n_h), 0)
NIGHT_TS = dt(6, 22, 0).timestamp()
n_ne, _cn = overdue_notices([sentry(3600, NIGHT_TS - 1000)], NIGHT_TS)
check('overdue night reason', ('夜间免打扰' in n_ne[0]['desp']) if n_ne else False, True)

# public_pending: 按 at 升序、只带展示字段
pp = public_pending([sentry(600, NOW + 3600), entry('held', 60)])
check('pending view order', [i['id'] for i in pp], ['queued-600', 'held-60'])
check('pending view fields', sorted(pp[0].keys()), ['at', 'deliverAt', 'fromName', 'id', 'state', 'text'])
check('pending view deliverAt', pp[0]['deliverAt'], NOW + 3600)

# watchdog 状态机：(action, state) 元组返回
def wd(state, t):
    return decide_watchdog(state, t)

check('wd unarmed', wd({'lastPollAt': None}, NOW)[0], None)
check('wd healthy', wd({'lastPollAt': NOW - 10}, NOW)[0], None)
act, s1 = wd({'lastPollAt': NOW - 200}, NOW)
check('wd alert', act, 'alert')
check('wd alerted quiet', wd(s1, NOW + 600)[0], None)          # 仍失联，不重复报
s1['lastPollAt'] = NOW + 700                                    # 心跳短暂回来
act, s1 = wd(s1, NOW + 760)
check('wd flap fresh', act, None)                               # 只登记 healthySince
check('wd flap stale again', wd(s1, NOW + 1100)[0], None)       # 又断：不报恢复也不再告警
# 长故障 + 稳定 10 分钟 -> 恢复推送一次
act, s2 = wd({'lastPollAt': NOW - 200}, NOW)
s2['lastPollAt'] = NOW + 3000                                   # 故障共 3200 秒
act, s2 = wd(s2, NOW + 3060)
check('wd resume tick', act, None)
s2['lastPollAt'] = NOW + 3690                                   # 心跳保持新鲜（模拟 5 秒轮询）
act, s2 = wd(s2, NOW + 3700)                                    # 稳定 640 秒
check('wd recover long outage', act, 'recover')
s2['lastPollAt'] = NOW + 3790
check('wd recover only once', wd(s2, NOW + 3800)[0], None)
# 短故障 -> 结案时因发过告警，配对发恢复推送（2026-12-07 恢复）
act, s3 = wd({'lastPollAt': NOW - 200}, NOW)
s3['lastPollAt'] = NOW + 300                                    # 故障 500 秒
act, s3 = wd(s3, NOW + 360)
check('wd short resume', act, None)
s3['lastPollAt'] = NOW + 990
act, s3 = wd(s3, NOW + 1000)
check('wd short outage recover', act, 'recover')
check('wd short outage closed', s3.get('wdIncidentHandled'), False)
# 最小间隔：上次告警 30 分钟后的新故障被静默
_, s4 = wd({'lastPollAt': NOW - 200}, NOW)                      # 故障 A 在 NOW 告警
s4['lastPollAt'] = NOW + 100
_, s4 = wd(s4, NOW + 160)
s4['lastPollAt'] = NOW + 790
_, s4 = wd(s4, NOW + 800)                                       # 稳定结案（短故障静默）
check('wd interval A closed', s4.get('wdIncidentHandled'), False)
s4['lastPollAt'] = NOW + 1500                                   # 新故障
act, s4 = wd(s4, NOW + 1800)                                    # 距上次告警 1800 < 7200
check('wd interval suppress', act, None)
check('wd interval handled silently', s4.get('wdIncidentAlerted'), False)
# 每日上限 1 条：第 2 次故障（间隔 >2 小时）也不再告警
s5 = {'lastPollAt': None}
t = NOW
s5['lastPollAt'] = t
act, s5 = wd(s5, t + 200)
check('wd cap alert 1', act, 'alert')
s5['lastPollAt'] = t + 300
_, s5 = wd(s5, t + 360)
s5['lastPollAt'] = t + 990
_, s5 = wd(s5, t + 1000)                                       # 稳定结案
t += 10000                                                      # >2 小时后，仍在同一天
s5['lastPollAt'] = t
act, s5 = wd(s5, t + 200)
check('wd daily cap 3 allows 2nd', act, 'alert')
# 第 3 条仍可发、第 4 条被每日上限（3 条）拦下
for i, want in ((3, 'alert'), (4, None)):
    s5['lastPollAt'] = t + 300
    _, s5 = wd(s5, t + 360)
    s5['lastPollAt'] = t + 990
    _, s5 = wd(s5, t + 1000)                                    # 稳定结案（恢复与告警配对，不占告警额度）
    t += 10000
    s5['lastPollAt'] = t
    act, s5 = wd(s5, t + 200)
    check(f'wd daily cap {i}', act, want)
check('wd daily count', s5.get('wdAlertsDay'), 3)
# v10: 恢复稳定期 5 分钟——299 秒未结案、满 300 秒结案发恢复
act, s6 = wd({'lastPollAt': NOW - 200}, NOW)
check('wd stable5 alert', act, 'alert')
s6['lastPollAt'] = NOW + 60
act, s6 = wd(s6, NOW + 120)
check('wd stable5 tick', act, None)
s6['lastPollAt'] = NOW + 400
act, s6 = wd(s6, NOW + 419)
check('wd stable5 not yet', act, None)
check('wd stable5 still open', s6.get('wdIncidentHandled'), True)
s6['lastPollAt'] = NOW + 460
act, s6 = wd(s6, NOW + 480)
check('wd stable5 recover', act, 'recover')

# find_person_by_token: 专属链接按 token 锁定发信人
PL = [{'name': '甲', 'tokenKey': '甲', 'token': 'tok-a'}, {'name': '乙', 'tokenKey': '乙'}]
check('token hit', (find_person_by_token(PL, 'tok-a') or {}).get('name'), '甲')
check('token miss', find_person_by_token(PL, 'nope'), None)
check('token empty', find_person_by_token(PL, ''), None)
check('token none', find_person_by_token(PL, None), None)

# find_person_by_code: 短链 code 找人
PC = [{'name': '甲', 'code': 'abc123XYZ9'}, {'name': '乙'}]
check('code hit', (find_person_by_code(PC, 'abc123XYZ9') or {}).get('name'), '甲')
check('code miss', find_person_by_code(PC, 'nope'), None)
check('code empty', find_person_by_code(PC, ''), None)

# media_view / _fmt_pubdate（动作 2 节目单）
check('pubdate bj', _fmt_pubdate('Fri, 04 Dec 2026 08:21:20 GMT'), '12-04')
check('pubdate tz', _fmt_pubdate('Thu, 03 Dec 2026 23:30:00 GMT'), '12-04')
check('pubdate bad', _fmt_pubdate('not-a-date'), '')
PROGS = [{'name': '中国之声', 'type': 'radio'}, {'name': '经济之声', 'type': 'radio'}, {'name': '随机波动', 'type': 'podcast'}, {'name': '声动早咖啡', 'type': 'podcast'}]
PCACHE = {'随机波动': {'episodes': [{'title': '第 100 期', 'pubDate': 'Wed, 02 Dec 2026 12:00:00 +0800'}]}}
MV = media_view(PROGS, PCACHE, {'中国之声': True, '经济之声': False})
check('media radio', MV['radio'], [{'name': '中国之声', 'online': True}, {'name': '经济之声', 'online': False}])
check('media podcast cached', MV['podcast'][0], {'name': '随机波动', 'latestTitle': '第 100 期', 'latestDate': '12-02'})
check('media podcast nocache', MV['podcast'][1], {'name': '声动早咖啡', 'latestTitle': '', 'latestDate': ''})


# --- EPG 当前节目挑选（纯函数） ---
_epg_items = [
    {'name': '早间新闻', 'start': 1000, 'end': 2000},
    {'name': '午间节目', 'start': 2000, 'end': 3000},
    {'name': '坏条目'},
]
check('epg-hit', (pick_current_epg(_epg_items, 1500) or {}).get('name'), '早间新闻')
check('epg-start-inclusive', (pick_current_epg(_epg_items, 2000) or {}).get('name'), '午间节目')
check('epg-end-exclusive', pick_current_epg(_epg_items, 3000), None)
check('epg-none-items', pick_current_epg(None, 1500), None)
check('epg-empty', pick_current_epg([], 1500), None)
check('epg-slot', _fmt_slot(1796486400000, 1796488200000), '00:00–00:30')

print(f"== {total[0] - len(fails)}/{total[0]} passed" if not fails else f"== FAILURES: {fails}")
sys.exit(1 if fails else 0)
