# 部署指南

> 目标机器：作者实测环境为华为云 Flexus L（2C2G，Ubuntu 24.04，上海地域），
> 公网 IP 一个、100GB/月流量。其他同等配置的国内云主机应可照搬，
> 但以下步骤只在作者的环境上验证过。

## 架构一览

```
小爱音箱 Pro ──小米云──► migpt 容器（config.js 业务层，约 500ms 轮询）
                              ├─ 对话链：SenseNova 6.8-flash-lite → 火山 Ark DeepSeek-V4.1-Flash-Economy
                              ├─ 搜索链：Ark 联网搜索 → DeepSeek 官方原生搜索
                              ├─ 记忆本 / 传声筒 / 媒体点播（见 README）
                              └─ secrets.json（只读挂载，密钥不进镜像）
手机留言页 ──► wx-relay（:8092，systemd）──► migpt 容器（HTTP 轮询拉取）
语音合成 ──► migpt-tts（:8091，systemd，edge-tts 晓晓音色）
```

容器规格见 [container-spec.md](container-spec.md)；留言板页面独立副本见
[relay-page-standalone.html](relay-page-standalone.html)。

## 前置准备（账号类，无法自动化）

部署前先备好这几样——它们都绑定你自己的账号，脚本代劳不了：

1. **一台国内云主机**（2C2G 起步即可）+ 一个公网 IP；放行安全组端口
   `22`、`8091`、`8092`（`80`/`443` 不需要，域名未备案时云厂商边缘会拦截，
   本项目只用 IP + 端口）。
2. **小米账号 passToken**：小爱音箱须用 passToken 登录（密码登录会触发验证码）。
   获取方法见上游 `idootop/migpt-next` issue #4 的做法；拿到后用
   `scripts/fill-passtoken.sh` 在服务器本地填入（passToken 与密码等价，
   不要贴到聊天记录或 issue 里）。passToken 数周后过期时按同一流程重新获取。
3. **大模型 API**：
   - SenseNova（platform.sensenova.cn）：一个 key 覆盖 `sensenova-6.8-flash-lite`
     等模型；`deepseek-flash` 端点有持续限流，不要用它。
   - 火山引擎 Ark：开通 `DeepSeek-V4.1-Flash-Economy` 与
     `DeepSeek-V4.1-Flash`，并激活「联网内容插件」（联网搜索用）。
   - DeepSeek 官方：仅作搜索链第二跳（原生搜索）。
4. **企业微信（微信推送）**：注册企业微信（个人未认证即可），建自建应用；
   设置可信域名（归属认证即可、无需备案）解锁可信 IP，再填服务器公网 IP；
   家人扫码关注微信插件。机主用 `scripts/fill-wecom.sh` 录入三项凭据，
   家人的成员账号（userid）写进 `secrets.json` 的 `WECOM_USERS`（见加家人指南）。
5. **Docker**：主机上装好 Docker（作者用 29.x + 国内镜像加速）。

## 部署步骤

### 1. 建目录

```bash
mkdir -p /opt/migpt/data /opt/migpt/logs /opt/wx-relay /opt/tts-service
```

### 2. 构建 migpt 镜像

```bash
# 引擎源码已完整内嵌在本仓库 engine/ 目录（基于 whBettering/migpt-next-2
# 提交 e6646f8207659dbe205310a9cf174983706ef831，MIT 协议），无需再 clone 上游。
# engine/ 自带作者现网构建好的 dist/，直接构建镜像即可（这就是现网的构建方式）：
cd engine
docker build -f Dockerfile.local -t migpt-next-2:local .
# 注：Dockerfile.local 以官方镜像 idootop/migpt-next:latest 为底，叠加 engine/packages 的 dist/。
# 若你改动了 engine/ 源码，先在 engine/ 内执行 pnpm install && pnpm build 重新生成 dist/ 再构建。
```

### 3. 放配置文件

```bash
cp migpt/config.js /opt/migpt/config.js
cp migpt/data/programmes.json /opt/migpt/data/programmes.json
```

把 `migpt/config.js` 里的 `YOUR-SERVER-IP` 改成你服务器的公网 IP
（`TTS_PUBLIC` 一处，供音箱拉取合成好的语音）。

再改 `speaker` 配置块两处：把 `userId` 改成**你自己的小米账号 UID**
（米家 App → 我的 → 头像页可见，或见部署社区的 UID 查询方法）；
`did` 默认是 `小爱音箱Pro`，若你的音箱在米家里改过名，改成米家里的实际名称。

> **绑定挂载注意**：`config.js` 与 `secrets.json` 是单文件绑定挂载进容器的，
> 部署后改它们必须**原地编辑**（同一 inode）；`mv`/重命名会让容器继续读旧文件，
> 直到容器重启。目录挂载（`data/`、`logs/`）不受此限制。

### 4. 填密钥

```bash
cp secrets.example.json /opt/migpt/secrets.json   # 先拷模板
chmod 600 /opt/migpt/secrets.json
scripts/fill-snkey.sh        # SenseNova key
scripts/fill-arkkey.sh       # 火山 Ark key
scripts/fill-dskey.sh        # DeepSeek 官方 key
scripts/fill-passtoken.sh    # 小米 passToken
scripts/fill-wecom.sh       # 企业微信凭据（CorpID / AgentId / Secret）
```

`TTS_SECRET` 与 `RELAY_SECRET` 用随机串填充，例如：

```bash
python3 -c "import secrets; print(secrets.token_hex(16))"  # TTS_SECRET（128 位）
python3 -c "import secrets; print(secrets.token_hex(16))"  # RELAY_SECRET（32 位 hex）
```

填完**重启 migpt 容器**（密钥在启动时读入；企微凭据例外，主程序会监听
`secrets.json` 改动自动重载）。

### 5. 装 Python 依赖并生成服务密钥文件

```bash
pip3 install -r requirements.txt
# Ubuntu 24.04 若报 externally-managed-environment，加 --break-system-packages，或先建 venv 再装。

# 两个 Python 服务各自从 secret.txt 读共享密钥，值必须与 secrets.json 里完全一致：
python3 - <<'EOF'
import json
sec = json.load(open('/opt/migpt/secrets.json'))
open('/opt/tts-service/secret.txt', 'w').write(sec['TTS_SECRET'])
open('/opt/wx-relay/secret.txt', 'w').write(sec['RELAY_SECRET'])
EOF
chmod 600 /opt/tts-service/secret.txt /opt/wx-relay/secret.txt
```

### 6. 起 TTS 服务

```bash
cp tts/tts_service.py /opt/tts-service/
cp services/migpt-tts.service /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now migpt-tts
```

自检：服务器本机 `curl` 合成接口应返回 200；从公网直接调应返回 403
（合成接口只允许 `127.*` 与 `172.17.*` 来源）。

### 7. 起留言中继

```bash
cp relay/relay.py /opt/wx-relay/
cp services/wx-relay.service /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now wx-relay
```

再按 [add-person-guide.md](add-person-guide.md) 建 `people.json`（名单 + 短码），
重启一次 `wx-relay`。随后访问 `http://YOUR-SERVER-IP:8092/<你的短码>` 应看到留言页。

### 8. 起 migpt 容器

```bash
docker run -d --restart=always -e TZ=Asia/Shanghai \
  --log-opt max-size=10m --log-opt max-file=3 \
  -v /opt/migpt/config.js:/app/config.js:ro \
  -v /opt/migpt/secrets.json:/app/secrets.json:ro \
  -v /opt/migpt/data:/app/data \
  -v /opt/migpt/logs:/opt/migpt/logs \
  --name migpt migpt-next-2:local
```

### 9. 验证

```bash
docker logs migpt --tail 20          # 应看到登录成功与轮询
scripts/show-log.sh                  # 看 [CHAIN] 链路日志
python3 tests/notes_harness.py       # 45/45
python3 tests/push_harness.py        # 40/40
python3 tests/media_harness.py       # 46/46
python3 tests/test_relay.py          # 89/89
```

再做一次真机验收：对音箱说「放中国之声」、在留言页发一条消息并让家里人回一句、
说「记一下，护照放在书房抽屉」再问「护照放哪了」。

## 无法自动化的部分（说清楚）

- passToken 获取、API 实名开通与模型/插件激活、企业微信应用配置与微信插件扫码、
  云主机购买与安全组放行——全部是账号绑定的手工步。
- `install.sh` 目前只是步骤大纲，逐段可执行化是后续工作；不要指望一次运行装完。

## 待办（TODO）

- [ ] `install.sh` 由大纲逐段改为可执行安装器，并在干净机器上从零跑通一次。
- [ ] 把 `tests/wiring_harness.mjs` 的容器内跑法写成一键命令。
- [ ] 部署指南的每一步在干净环境复核一遍后，去掉本文件中的 TODO 标记。
