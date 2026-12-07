#!/usr/bin/env bash
# xiaoai-ai-hub 安装脚本 —— 大纲/占位版（STUB）
#
# 本文件目前是"步骤清单 + 回显"，不是可直接跑通的安装器：
# 真正会改系统的命令都以注释形式给出、默认不执行。
# 目标是先把部署顺序钉死，再逐段把它变成可执行脚本。
# 手工账号步骤（passToken 获取、API 实名开通、微信扫码绑定）永远无法由脚本代劳，
# 详见 docs/deploy-guide.md。
set -euo pipefail

echo "== xiaoai-ai-hub installer (outline / stub) =="
echo "[1/7] 检查 Docker 是否可用"
# TODO(stub): command -v docker >/dev/null || { echo "请先安装 Docker"; exit 1; }

echo "[2/7] 创建目录 /opt/migpt/{data,logs} /opt/wx-relay /opt/tts-service"
# TODO(stub): mkdir -p /opt/migpt/data /opt/migpt/logs /opt/wx-relay /opt/tts-service

echo "[3/7] 用仓库内嵌的 engine/ 构建镜像 migpt-next-2:local（无需 clone 上游）"
# TODO(stub): cd engine && docker build -f Dockerfile.local -t migpt-next-2:local .

echo "[4/7] 放置 migpt/config.js 与 migpt/data/programmes.json"
# TODO(stub): cp migpt/config.js /opt/migpt/config.js
#   注意：config.js 与 secrets.json 在容器内是单文件绑定挂载，部署后改它们必须原地编辑（不要 mv/重命名）。

echo "[5/7] 生成随机密钥并写 secrets.json（RELAY_SECRET / TTS_SECRET）"
# TODO(stub): 用 scripts/fill-*.sh 在本机隐藏输入方式填入各家 API Key / passToken / SendKey。

echo "[6/7] 安装 systemd 单元并启动 wx-relay 与 migpt-tts"
# TODO(stub): cp services/*.service /etc/systemd/system/ && systemctl daemon-reload
#   && systemctl enable --now wx-relay migpt-tts

echo "[7/7] 启动 migpt 容器并跑回归（见 tests/README.md）"
# TODO(stub): docker run --restart=always -e TZ=Asia/Shanghai \
#   -v /opt/migpt/config.js:/app/config.js:ro \
#   -v /opt/migpt/secrets.json:/app/secrets.json:ro \
#   -v /opt/migpt/data:/app/data -v /opt/migpt/logs:/opt/migpt/logs \
#   --name migpt migpt-next-2:local

echo "stub 结束：以上步骤均未实际执行。请按 docs/deploy-guide.md 手工部署，或等安装器逐段落地。"
