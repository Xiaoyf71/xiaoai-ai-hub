#!/usr/bin/env bash
# 已退役：密钥不再写 config.js，统一存 /opt/migpt/secrets.json。请按需用单个脚本：
#   fill-snkey.sh      -> SN_KEY（SenseNova，对话主线）
#   fill-arkkey.sh     -> ARK_KEY（火山方舟，对话备线 + 搜索主线共用）
#   fill-dskey.sh      -> DS_OFFICIAL_KEY（DeepSeek 官方，搜索备线）
#   fill-passtoken.sh  -> PASSTOKEN（小米登录）
echo "This script is retired. Use fill-snkey.sh / fill-arkkey.sh / fill-dskey.sh / fill-passtoken.sh (they update secrets.json)."
