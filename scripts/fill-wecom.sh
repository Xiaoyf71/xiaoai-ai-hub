#!/bin/bash
# fill-wecom.sh — 把企业微信自建应用的三个参数录入 /opt/migpt/secrets.json（原地写入，不回显）
# 需要：CORPID（我的企业→企业ID）、AGENTID（应用ID，纯数字）、SECRET（应用Secret）
set -e
SECRETS=/opt/migpt/secrets.json
echo "=== 企业微信通道配置 ==="
echo "下面依次粘贴三个值（粘贴时屏幕不显示任何字符，属正常现象，粘完按回车）。"
echo "输错了直接再运行一次本脚本即可覆盖。按 Ctrl+C 可随时退出。"
read -r -p "1/3 企业ID CorpID: " CORPID </dev/tty
read -r -s -p "2/3 应用ID AgentId（数字）: " AGENTID </dev/tty; echo
read -r -s -p "3/3 应用 Secret: " SECRET </dev/tty; echo
if [ -z "$CORPID" ] || [ -z "$AGENTID" ] || [ -z "$SECRET" ]; then
  echo "有空值，未保存。"; exit 1
fi
case "$AGENTID" in
  *[!0-9]*) echo "AgentId 必须是纯数字，未保存。"; exit 1;;
esac
# 凭据经环境变量传入（不走命令行参数，避免 ps / /proc/cmdline 可见）
WECOM_CORPID="$CORPID" WECOM_AGENTID="$AGENTID" WECOM_SECRET="$SECRET" python3 - "$SECRETS" <<'PYEOF'
import json, os, sys
path = sys.argv[1]
with open(path, encoding='utf-8') as f:
    data = json.load(f)
data['WECOM_CORPID'] = os.environ['WECOM_CORPID'].strip()
data['WECOM_AGENTID'] = os.environ['WECOM_AGENTID'].strip()
data['WECOM_SECRET'] = os.environ['WECOM_SECRET'].strip()
with open(path, 'w', encoding='utf-8') as f:
    json.dump(data, f, ensure_ascii=False, indent=1)
print('saved: WECOM_CORPID / WECOM_AGENTID / WECOM_SECRET')
PYEOF
chmod 600 "$SECRETS"
echo "已保存（原地写入，容器无需重启——测试脚本直接读文件）。"
