#!/usr/bin/env bash
# 更新 DeepSeek官方 密钥：写入 /opt/migpt/secrets.json 的 DS_OFFICIAL_KEY（隐藏输入、不回显、不进日志）
set -euo pipefail
read -r -s -p "Paste new DeepSeek官方 credential: " V; echo
[ -n "$V" ] || { echo "empty, abort"; exit 1; }
V="$V" KEYNAME="DS_OFFICIAL_KEY" python3 - <<'PYEOF'
import json, os
p = '/opt/migpt/secrets.json'
d = json.load(open(p, encoding='utf-8'))
d[os.environ['KEYNAME']] = os.environ['V']
json.dump(d, open(p, 'w', encoding='utf-8'), ensure_ascii=False, indent=2)
os.chmod(p, 0o600)
print(os.environ['KEYNAME'] + ' updated in secrets.json -> docker restart migpt to apply')
PYEOF
