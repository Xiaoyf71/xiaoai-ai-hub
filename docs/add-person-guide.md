# 给留言板添加一个家人 · 操作指南

加一个人要动两个地方：**密钥**（他的微信推送通道）和**名单**（留言页的发信人列表）。两边的名字必须一模一样。

## 前提（对方自己在手机上做，约 2 分钟）

1. 对方用微信扫码打开 sct.ftqq.com（Server酱Turbo），按提示绑定自己的微信；
2. 在它的后台复制他自己的 **SendKey**（SCT 开头的一串），发给你。
   （SendKey 只用于「音箱主动给他发微信」和故障告警；客厅回话是直接显示在他自己的留言页上的，不走推送、不占额度。）

## 第一步：把他的 SendKey 录进服务器

在服务器终端里运行：

```bash
scripts/fill-serverchan.sh   # 在仓库目录里运行（作者现网把它放在 /opt/migpt/ 下，运行 /opt/migpt/fill-serverchan.sh 效果相同）
```

- 先输**名字**（如「妈妈」，记住这个名字，第二步要用，一字不能差）；
- 再粘贴他的 **SendKey**（粘贴时屏幕上不显示任何字符，是正常的，粘完按回车）；
- 屏幕会回显一条打码的确认，表示存好了；
- 还要加别人就继续，结束输 `q` 回车。

录完**不用重启任何服务**，主程序会自动重载密钥。

## 第二步：把他加进留言页名单

编辑服务器上的 `/opt/wx-relay/people.json`，现在长这样：

```json
[{"name": "阿明", "tokenKey": "阿明"}, {"name": "小美", "tokenKey": "小美"}]
```

在后面追加一项（name 和 tokenKey 都填第一步用的那个名字）：

```json
[{"name": "阿明", "tokenKey": "阿明"}, {"name": "小美", "tokenKey": "小美"}, {"name": "妈妈", "tokenKey": "妈妈"}]
```

保存后重启留言服务让名单生效（就几秒，音箱主程序不用动）：

```bash
systemctl restart wx-relay
```

## 第三步：给他生成专属链接（推荐）

专属链接打开时发信人被锁定成本人，不用选、也不会选错（服务器端强制，改请求也冒充不了别人）。给还没有 token 的人补上 token：

```bash
python3 -c "import json,secrets; p='/opt/wx-relay/people.json'; d=json.load(open(p,encoding='utf-8')); [x.update(token=secrets.token_hex(8)) for x in d if not x.get('token')]; json.dump(d,open(p,'w',encoding='utf-8'),ensure_ascii=False)"
systemctl restart wx-relay
```

（token 字段保留在 people.json 里，但长链接形式已于 2026-12-06 退役，打开只会看到停用提示——实际发给家人的是下一步的短链接。）

## 第四步：短链接（唯一发给家人的链接）

每人一个 10 位短码，链接形如 `http://YOUR-SERVER-IP:8092/<短码>`，打开即锁定本人。给新人补短码（和补 token 的命令一起跑即可）：

```bash
python3 -c "import json,secrets; p='/opt/wx-relay/people.json'; A='abcdefghjkmnpqrstuvwxyzABCDEFGHJKMNPQRSTUVWXYZ23456789'; d=json.load(open(p,encoding='utf-8')); [x.update(code=''.join(secrets.choice(A) for _ in range(10))) for x in d if not x.get('code')]; json.dump(d,open(p,'w',encoding='utf-8'),ensure_ascii=False)"
systemctl restart wx-relay
```

短码在 people.json 的 `code` 字段里。共享链接（共享短码和旧的长链接）已于 2026-12-06 全部退役，打开只显示停用提示，不能再发留言——因为共享页不绑定微信，家里人的回话会按所选名字推错人。注意：留言页只能用 IP 链接；未备案的域名会被云厂商边缘拦截，打开会显示阻断页，别发给家人。

## 验证

1. 打开他的专属短链接页，发信人应锁定为他的名字（没有下拉可选）；
2. 让他用自己的短链接发一条留言，音箱应正常播报；
3. 家里人对着音箱回一句话，他刷新自己的短链接页，「最近记录」里应出现这条回话气泡（回话不走微信推送）。

## 删除一个人

把 `people.json` 里他那一项删掉，再 `systemctl restart wx-relay` 即可。密钥留着不管也没关系（没人用就不会发）。

## 常见问题

- **回话没推到他微信**：多半是两边名字不一致，或 SendKey 录错。先核对名字，再让他重新发一次自己的 SendKey 对比；还不行就把时间和他的名字记下来查日志（日志里会写 `push skipped (no key)` 这类原因）。
- **名字别用生僻字和空格**：音箱播报时要念这个名字，简单清楚最好。
