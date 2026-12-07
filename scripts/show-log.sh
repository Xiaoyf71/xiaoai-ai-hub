#!/usr/bin/env bash
# 查看 migpt 链路日志：用法 ./show-log.sh [行数，默认100]
# 优先读落盘日志 /opt/migpt/logs/chain.log，没有则从 docker logs 里 grep [CHAIN]
N="${1:-100}"
if [ -f /opt/migpt/logs/chain.log ]; then
  tail -n "$N" /opt/migpt/logs/chain.log
else
  CID="$(docker ps --format '{{.ID}} {{.Image}}' | awk '$2 ~ /migpt/ {print $1; exit}')"
  if [ -n "$CID" ]; then
    docker logs --tail 2000 "$CID" 2>&1 | grep '\[CHAIN\]' | tail -n "$N"
  else
    echo '没找到 chain.log，也没找到运行中的 migpt 容器'
  fi
fi
