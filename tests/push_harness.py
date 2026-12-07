#!/usr/bin/env python3
"""Extract PUSH-PURE section (+ QUESTION_WORD_RE) from the live config and run cases in node."""
import re, subprocess, sys

src = open('/opt/migpt/config.js', encoding='utf8').read()
pure = re.search(r'// === PUSH-PURE-BEGIN ===(.*?)// === PUSH-PURE-END ===', src, re.S).group(1)
qw = re.search(r'const QUESTION_WORD_RE = /.*?/;', src, re.S).group(0)

cases = r'''
const cases = [
  // classifySendWx
  ['sendwx 刚才答案', classifySendWx('把刚才的答案发到微信'), true],
  ['sendwx 刚才新闻', classifySendWx('把刚才的新闻发微信'), true],
  ['sendwx 裸口令发到微信', classifySendWx('发到微信'), true],
  ['sendwx 裸口令发微信', classifySendWx('发微信'), true],
  ['sendwx 疑问句排除', classifySendWx('怎么把刚才的答案发到微信'), false],
  ['sendwx 无微信', classifySendWx('把刚才的答案发给我'), false],
  ['sendwx 微信怎么发消息', classifySendWx('微信怎么发消息'), false],
  ['sendwx 复合备忘不误触', classifySendWx('帮我记一下，把地址发到微信'), false],
  ['sendwx 上面内容', classifySendWx('把上面的内容发送到微信'), true],
  ['sendwx 发到我微信', classifySendWx('把刚刚关于天气的回答发到我微信'), true],
  ['sendwx 发给我微信', classifySendWx('把刚才的答案发给我微信'), true],
  ['sendwx 发我微信裸口令', classifySendWx('发我微信'), true],
  ['sendwx 推送到我微信', classifySendWx('把刚才的新闻推送到我微信'), true],
  ['sendwx 发到我的微信', classifySendWx('把这个发到我的微信'), true],
  ['sendwx 疑问句带我', classifySendWx('怎么把答案发到我微信'), false],
  ['sendwx 聊微信不误触', classifySendWx('微信发消息怎么收费'), false],
  // redactForPush
  ['redact passtoken', redactForPush('err passToken=V1:abc123def456 status 401').includes('abc123def456'), false],
  ['redact marker', redactForPush('err passToken=V1:abc123def456').includes('[redacted]'), true],
  ['redact bearer', redactForPush('Authorization: Bearer xyz987uvw654rst321').includes('xyz987'), false],
  ['redact longhex', redactForPush('key=0123456789abcdef0123456789abcdef').includes('0123456789abcdef'), false],
  ['redact normal kept', redactForPush('SenseNova 请求超时 12s').includes('SenseNova'), true],
  ['redact status kept', redactForPush('HTTP 401 unauthorized').includes('401'), true],
  // classifySendTo
  ['sendto A', JSON.stringify(classifySendTo('给小美发微信，晚上早点回来')), '{"to":"小美","text":"晚上早点回来"}'],
  ['sendto B', JSON.stringify(classifySendTo('给小美发一条信息：记得买菜')), '{"to":"小美","text":"记得买菜"}'],
  ['sendto C', JSON.stringify(classifySendTo('发微信给小美，明天见')), '{"to":"小美","text":"明天见"}'],
  ['sendto C2', JSON.stringify(classifySendTo('发微信给小美')), '{"to":"小美","text":""}'],
  ['sendto D', JSON.stringify(classifySendTo('帮我给妈妈发送留言，路上注意安全')), '{"to":"妈妈","text":"路上注意安全"}'],
  ['sendto E', JSON.stringify(classifySendTo('我想给小美发个微信，提醒她带伞')), '{"to":"小美","text":"提醒她带伞"}'],
  ['sendto F empty', JSON.stringify(classifySendTo('给小美发微信')), '{"to":"小美","text":""}'],
  ['sendto G phone', JSON.stringify(classifySendTo('给小美打个电话')), 'null'],
  ['sendto H question', JSON.stringify(classifySendTo('给小美发微信方便吗')), 'null'],
  ['sendto I chat', JSON.stringify(classifySendTo('小美发微信给我了')), 'null'],
  ['sendto J self', JSON.stringify(classifySendTo('给我发微信，提醒我买牛奶')), '{"to":"我","text":"提醒我买牛奶"}'],
  // classifyPendingQuery
  ['pq A', classifyPendingQuery('有没有没播的留言'), true],
  ['pq B', classifyPendingQuery('还有留言没播吗'), true],
  ['pq C', classifyPendingQuery('有没有定时留言'), true],
  ['pq D', classifyPendingQuery('预约的留言有哪些'), true],
  ['pq E send-not-query', classifyPendingQuery('帮我给妈妈发送留言，路上注意安全'), false],
  ['pq F chat', classifyPendingQuery('微信留言怎么收费'), false],
  ['pq G note', classifyPendingQuery('记一下，留言板密码在抽屉里'), false],
];
let fail = 0;
for (const [name, got, want] of cases) {
  const ok = got === want;
  if (!ok) fail++;
  console.log(`${ok ? 'PASS' : 'FAIL'} ${name}: got=${got} want=${want}`);
}
console.log(`== ${cases.length - fail}/${cases.length} passed`);
process.exit(fail ? 1 : 0);
'''
js = qw + '\n' + pure + '\n' + cases
open('/tmp/push_test.mjs', 'w', encoding='utf8').write(js)
r = subprocess.run(['node', '/tmp/push_test.mjs'], capture_output=True, text=True)
print(r.stdout)
print(r.stderr, file=sys.stderr)
sys.exit(r.returncode)
