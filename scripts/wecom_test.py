#!/usr/bin/env python3
"""wecom_test.py — 企业微信自建应用通道连通性测试。
用法: python3 wecom_test.py [接收人userid，默认@all] [消息内容]
从 /opt/migpt/secrets.json 读 WECOM_CORPID / WECOM_AGENTID / WECOM_SECRET。
"""
import json, sys, urllib.request

SECRETS = '/opt/migpt/secrets.json'

def http_json(url, payload=None):
    if payload is None:
        with urllib.request.urlopen(url, timeout=10) as r:
            return json.load(r)
    req = urllib.request.Request(url, data=json.dumps(payload).encode('utf-8'),
                                 headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)

def main():
    touser = sys.argv[1] if len(sys.argv) > 1 else '@all'
    text = sys.argv[2] if len(sys.argv) > 2 else '【小爱音箱】企业微信通道测试：收到这条，说明企微推送已经打通。'
    sec = json.load(open(SECRETS, encoding='utf-8'))
    corpid, agentid, secret = sec.get('WECOM_CORPID'), sec.get('WECOM_AGENTID'), sec.get('WECOM_SECRET')
    if not (corpid and agentid and secret):
        print('FAIL: secrets.json 里还没有 WECOM_* 三个参数，先运行 fill-wecom.sh')
        return 1
    tok = http_json(f'https://qyapi.weixin.qq.com/cgi-bin/gettoken?corpid={corpid}&corpsecret={secret}')
    if tok.get('errcode') != 0:
        print(f"FAIL gettoken: errcode={tok.get('errcode')} errmsg={tok.get('errmsg')}")
        return 1
    print('token OK')
    body = {'touser': touser, 'msgtype': 'text', 'agentid': int(agentid),
            'text': {'content': text}}
    res = http_json(f"https://qyapi.weixin.qq.com/cgi-bin/message/send?access_token={tok['access_token']}", body)
    print(f"send: errcode={res.get('errcode')} errmsg={res.get('errmsg')} invaliduser={res.get('invaliduser')!r}")
    return 0 if (res.get('errcode') == 0 and not res.get('invaliduser')) else 1

if __name__ == '__main__':
    sys.exit(main())
