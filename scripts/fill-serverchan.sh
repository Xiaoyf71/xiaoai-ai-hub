#!/usr/bin/env bash
# 逐人录入 Server酱 SendKey 到 secrets.json 的 SERVERCHAN_KEYS
# 流程：先输称呼，再粘 SendKey（粘贴时屏幕不显示，属正常）。输 q 结束。
# 密钥写入后即刻生效（config.js 按 mtime 懒重载），无需重启容器。
set -uo pipefail
echo '=================================================='
echo ' Server酱 SendKey 录入'
echo ' 每位家人录一次：一共两步——先输称呼，再粘贴 key。'
echo ' 注意：第 2 步粘贴时屏幕上不会显示任何字符，'
echo '       这是密码式输入的正常现象，粘完直接按回车。'
echo ' 结束录入：在称呼处输入 q 再回车。'
echo '=================================================='
SAVED=0
while true; do
  echo
  read -rp '第 1 步：输入称呼（你本人填：我；输 q 结束）: ' NAME
  if [ "$NAME" = 'q' ] || [ "$NAME" = 'Q' ]; then break; fi
  if [ -z "$NAME" ]; then
    echo '>> 称呼是空的，没有录入任何人。想结束请输入 q。'
    continue
  fi
  KEY=''
  for try in 1 2; do
    read -rsp "第 2 步：粘贴「$NAME」的 SendKey（不显示，粘完按回车）: " KEY; echo
    [ -n "$KEY" ] && break
    echo '>> 刚才没有检测到任何输入，key 没有保存，请重新粘贴一次。'
  done
  if [ -z "$KEY" ]; then
    echo ">> 「$NAME」这次跳过，没有保存。"
    continue
  fi
  NAME="$NAME" KEY="$KEY" python3 - <<'PY'
import json, os
p = '/opt/migpt/secrets.json'
d = json.load(open(p))
d.setdefault('SERVERCHAN_KEYS', {})[os.environ['NAME']] = os.environ['KEY']
json.dump(d, open(p, 'w'), ensure_ascii=False, indent=2)
os.chmod(p, 0o600)
k = os.environ['KEY']
print('>> 已保存:', os.environ['NAME'], '->', k[:3] + '***' + k[-2:])
PY
  SAVED=$((SAVED + 1))
done
echo
echo "完成：本次共录入/更新 $SAVED 人。推送即刻可用（无需重启）。"
