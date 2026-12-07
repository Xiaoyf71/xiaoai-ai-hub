// 密钥统一从 secrets.json 读取（宿主机 /opt/migpt/secrets.json，权限 600，容器内挂载为 /app/secrets.json）；
// config.js 本身不再含任何密钥值，轮换密钥改 secrets.json 即可（fill-*.sh 已同步改版）。
import { readFileSync, statSync, writeFileSync, renameSync, existsSync } from 'node:fs';
const SECRETS = JSON.parse(readFileSync('/app/secrets.json', 'utf8'));
const SN_KEY = SECRETS.SN_KEY;
const ARK_KEY = SECRETS.ARK_KEY;
const DS_OFFICIAL_KEY = SECRETS.DS_OFFICIAL_KEY;
const PASSTOKEN = SECRETS.PASSTOKEN;
const TTS_SECRET = SECRETS.TTS_SECRET;

/**
 * MiGPT-Next-2 配置（华为 Flexus L / YOUR-SERVER-IP）开源版 v1.1
 * 双线路自动故障转移：商汤 SenseNova(deepseek-flash) → DeepSeek 官方(deepseek-flash)
 * 时效问题走 DeepSeek 原生联网搜索（/anthropic 端点），失败回落普通链。
 * 慢响应占位：普通问题 3 秒未出结果先播「正在思考中」；搜索问题先播「我查一下」。
 * 全部失败时分情况兜底：有可用的小爱原生回答 → 静默回放（无缝切换，用户无感）；
 * 没有可用原生回答 → 只播一句简短提示收尾。具体原因永不播报，只进结构化日志
 * （docker logs 里 grep [CHAIN] 查看，或服务器上跑 show-log.sh）。
 * 密钥占位符由 fill-secrets.sh 在服务器本地替换，真实值不经过聊天。
 */
function isXiaoAIAnswerFailure(text) {
  return /(?:我(?:还|暂时|暂不|也)?(?:不知道|不知道咋说|不太清楚|不支持|不会|回答不上)|不太清楚|无法(?:回答|理解|获取|处理)|没法回答|回答不了|没听懂|不明白.{0,8}(?:说|意思)|换个问题|我还在学习|(?:你|我).{0,4}(?:问住|难住)了|被难住了(?:诶|呢|呀|哦)?|暂不支持(?:该|此)?功能|不知道咋说|还.{0,4}(?:支持.{0,6}功能|学习)|不如换.{0,6}(?:方式|问题|说)|超出.{0,6}(?:能力|范围)|(?:没有|无法)找到.{0,8}(?:答案|结果|内容)|(?:暂时|还)回答不)/i.test(
    text,
  );
}


// 这类是“动作播报”不是答案（如让它放新闻/音乐时的应答），兜底时念出来没有意义
function isActionAnnouncement(text) {
  return /(?:马上|正在|这就|即刻).{0,6}(?:播放|打开|搜索|查询)|为你播放|为你打开/.test(text);
}

const SYSTEM_PROMPT =
  '你是一位高冷御姐风格的智能助理，语气冷静干练、略带疏离感，但不刻薄、不阴阳怪气。用简洁自然的口语回答，每次不超过150字。不要使用Markdown、列表或特殊符号，像平时说话一样。';

// 全部线路失败、且没有可用原生回答时，播这一句收尾（不报技术原因）
const FAILURE_NOTICE = '大模型暂时连不上，稍后再问我。';
// 普通问题超过这个毫秒数还没出结果，先播占位语
const SLOW_NOTICE_MS = 3000;
// 搜索双线都失败时播这一句（方案 B：不让对话链凭记忆编时效内容）
const SEARCH_FAIL_NOTICE = '暂时查不到最新消息，稍后再问我。';
// 强制走大模型的触发：询问型多字开头（「请+动词」的祈使句不再触发）
const FORCE_RE = /^(请问|请讲讲|请讲|请介绍|请解释|请说说|请告诉我|请教|请分析|请比较|请评价)/;
// 本地技能守卫：设备/服务类指令，原生办得了就不要抢（大模型也控制不了设备）
// 疑问句前置排除：带疑问词的句子一律不算技能指令（「路由器怎么设置？」是提问，不是让音箱设置）
const QUESTION_WORD_RE = /怎么|如何|为什么|为啥|什么|哪个|哪里|哪儿|多久|多少|吗|[？?]/;
// 动作与设备名双向绑定，避免裸动词误杀提问：「打开空调」（动+名）与「客厅的灯关了」（名+动）都覆盖
const LOCAL_SKILL_RE =
  /(闹钟|倒计时|音量|提醒我|叫我起床|上一首|下一首|暂停|暂停播放|停止播放|继续播放|静音|开灯|关灯|声音.{0,3}[大小高低]|(?:放|来|听)一?首|播放(?![量器列])|(?:打开|关闭|关掉|开一下|关一下|调大|调小|调高|调低|调到|拉开|拉上|关上).{0,8}(?:灯|空调|风扇|窗帘|电视|插座|加湿器|净化器|扫地机|夜灯|热水器|音箱|屏幕)|(?:灯|空调|风扇|窗帘|电视|插座|加湿器|净化器|扫地机|夜灯|热水器|声音|音量).{0,6}(?:打开|关闭|关掉|关了|关上|拉上|拉开|开一下|关一下|调大|调小|调高|调低|调到|调成))/;
// 动态系统提示：每次请求注入当前北京时间，治对话链的时间盲区
function sysPrompt(injectedNotes = []) {
  // 直接按 UTC+8 计算北京时间，不依赖容器 TZ 环境变量（重建容器漏传 TZ 也不会错一天）
  const d = new Date(Date.now() + 8 * 3600_000);
  const wk = ['日', '一', '二', '三', '四', '五', '六'][d.getUTCDay()];
  const p2 = (n) => String(n).padStart(2, '0');
  let s = `${SYSTEM_PROMPT}\n现在是北京时间${d.getUTCFullYear()}年${d.getUTCMonth() + 1}月${d.getUTCDate()}日星期${wk} ${p2(d.getUTCHours())}:${p2(d.getUTCMinutes())}。`;
  if (injectedNotes && injectedNotes.length) {
    s += `\n家庭备忘（仅当用户当前问题明确涉及下列备忘时直接据实回答，无关则完全忽略、切勿主动提及，也不可编造未记录的细节）：${injectedNotes.map((n, i) => `${i + 1}. ${n.text}`).join('；')}。`;
  }
  return s;
}
// 上下文空闲过期：超过 10 分钟没对话就清空历史，避免串台
let lastTurnAt = 0;
let lastInjected = { notes: [], at: 0 }; // 记忆本注入：上一轮命中的备忘（追问保底用，不进 history）

// ---------- 免唤醒连续对话 ----------
// 串行播放队列：所有播报排队执行，互不抢占（垫话/安抚/正文都走它）
let speakChain = Promise.resolve();
let lastPlayInfo = null; // { at, durationMs } 最近一次晓晓音频的下发时刻与真实时长
function speak(engine, rawText, minHoldMs = 0) {
  // 播报前净化：去掉引用角标 [1] 与 Markdown 残留符号，避免被小爱逐字念出
  const text = (rawText ?? '').replace(/\[\d+\]|[*#`~]+/g, '').trim();
  const p = speakChain.then(async () => {
    const t0 = Date.now();
    await engine.speaker.play({ text }).catch(() => {});
    // 垫话最短驻留：play 仅等云端 HTTP 返回就 resolve，紧随的正文会截断刚出口的垫话，先等它念完
    const wait = minHoldMs - (Date.now() - t0);
    if (wait > 0) await new Promise((r) => setTimeout(r, wait));
  });
  speakChain = p;
  return p;
}
// 估算播报时长（毫秒）：约 5 字/秒，标点另加停顿
function estimateSpeechMs(text) {
  const t = text ?? '';
  const cjk = (t.match(/[\u4e00-\u9fff]/g) || []).length;
  const digits = (t.match(/\d/g) || []).length; // 数字逐位念：2026 是 4 个音节
  const words = (t.match(/[A-Za-z]+/g) || []).length; // 英文按词计
  const soft = (t.match(/[，、；：,;]/g) || []).length;
  const hard = (t.match(/[。！？.!?]/g) || []).length;
  return 600 + cjk * 220 + digits * 320 + words * 340 + soft * 180 + hard * 320;
}
// ---------- edge-tts 晓晓音色（正文播报） ----------
// 合成服务跑在宿主机上（systemd: migpt-tts），容器经网桥网关调用合成，音箱经公网 URL 拉流。
const TTS_API = 'http://172.17.0.1:8091';
const TTS_PUBLIC = 'http://YOUR-SERVER-IP:8091'; // <-- 改成你服务器的公网 IP（TTS 服务端口 8091）
async function synthTTS(text) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), Math.min(16000, 4500 + text.length * 30));
  try {
    const r = await fetch(`${TTS_API}/s/${TTS_SECRET}/synth`, {
      method: 'POST',
      signal: ctrl.signal,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text }),
    });
    if (!r.ok) throw new Error(`tts HTTP ${r.status}`);
    const d = await r.json();
    if (!d.url) throw new Error('tts no url');
    return { url: TTS_PUBLIC + d.url, ms: d.ms, durationMs: d.durationMs };
  } finally {
    clearTimeout(timer);
  }
}
// 正文播报：优先晓晓合成音，超时/失败自动回退小爱原声，绝不哑火。垫话仍走 speak() 原生。
function speakSmart(engine, rawText) {
  lastActivityAt = Date.now();
  const text = (rawText ?? '').replace(/\[\d+\]|[*#`~]+/g, '').trim();
  const p = speakChain.then(async () => {
    try {
      const { url, ms, durationMs } = await synthTTS(text);
      await engine.speaker.play({ url }).catch(() => {});
      lastPlayInfo = { at: Date.now(), durationMs: durationMs || 0 };
      void chainLog(`tts ok len=${text.length} synthMs=${ms} durMs=${durationMs}`);
    } catch (e) {
      lastPlayInfo = null;
      void chainLog(`tts fallback to native: ${e?.message ?? e}`);
      await engine.speaker.play({ text }).catch(() => {});
    }
  });
  speakChain = p;
  return p;
}
let followUpArmedUntil = 0; // 直通窗口截止：唤醒发出后 15 秒内到达的追问算连续对话
let wakeTimer = null; // 待发出的唤醒定时器（新消息到达时可取消，避免对话已结束还亮灯）
let chainTurns = 0; // 当前自动连续链的轮次（软顶 6 轮）

// ===== 家庭记忆本（生活包 L1）：/app/data/notes.json =====
// === PUSH-PURE-BEGIN ===
// 告警摘要脱敏：键值型密钥、Bearer 片段、16+ 位字母数字串一律抹除（推送内容会离开服务器）
function redactForPush(s) {
  return String(s ?? '')
    .replace(/(passtoken|servicetoken|api[_-]?key|token|secret|password|passwd|pwd)\s*[:=]\s*\S+/gi, '$1=[redacted]')
    .replace(/Bearer\s+\S+/gi, 'Bearer [redacted]')
    .replace(/[A-Za-z0-9+/=_-]{16,}/g, '[redacted]')
    .slice(0, 200);
}
// 「把刚才的答案发微信」明示口令（方案 §3.5）：须含发送动作 + 指代词，或极短的裸口令；疑问句不算
const SEND_WX_ACT_RE = /(发(送)?|推送|转发)(到|去|给)?(我(的)?)?微信/;
const SEND_WX_REF_RE = /(刚才|刚刚|上面|这条|这个|答案|新闻|内容)/;
function classifySendWx(raw) {
  const t = String(raw ?? '').trim();
  if (!SEND_WX_ACT_RE.test(t)) return false;
  if (QUESTION_WORD_RE.test(t)) return false;
  return SEND_WX_REF_RE.test(t) || t.replace(/[，。！？、\s]/g, '').length <= 6;
}
// 「给某人发微信」明示口令：句首「给X发…」或「发…给X」，X=联系人名，余下为内容（可为空）
const SEND_TO_RE_A = /^(?:请)?(?:我想)?(?:帮我)?给(.{1,6}?)(?:发|发送)(?:一条|一个|个)?(?:微信|信息|留言)[：:，,、\s]*(.*)$/;
const SEND_TO_RE_B = /^(?:请)?(?:我想)?(?:帮我)?(?:发|发送)(?:一条|一个|个)?(?:微信|信息|留言)给(.{1,6}?)(?:[：:，,、\s]+(.*))?$/;
function classifySendTo(raw) {
  const t = String(raw ?? '').trim();
  if (QUESTION_WORD_RE.test(t)) return null;
  const m = t.match(SEND_TO_RE_A) || t.match(SEND_TO_RE_B);
  if (!m) return null;
  const to = m[1].trim();
  if (!to) return null;
  return { to, text: (m[2] || '').trim() };
}
// 「有没有没播的留言」查询口令：问的是传声筒待播队列（本身就是问句，不套疑问词排除）
const PENDING_Q_RE = /(没播|未播|待播).{0,4}留言|留言.{0,4}(没播|未播|待播)|有没有.{0,6}留言|(定时|预约).{0,2}留言/;
function classifyPendingQuery(raw) {
  return PENDING_Q_RE.test(String(raw ?? '').trim());
}
// === PUSH-PURE-END ===
// 企业微信自建应用下行（2026-12-07 由 Server酱切换）：一人一 userid，存 secrets.json 的
// WECOM_USERS；CorpID/AgentId/Secret 同存 secrets.json。密钥文件 mtime 变化时懒重载——
// 填充新参数后无需重启容器即可生效。access_token 内存缓存，过期或被拒时刷新重试一次。
let pushCfgCache = null;
let pushCfgMtime = 0;
let pushCfgCredSeen = '';
function loadPushCfg() {
  try {
    const st = statSync('/app/secrets.json');
    if (!pushCfgCache || st.mtimeMs !== pushCfgMtime) {
      pushCfgMtime = st.mtimeMs;
      const j = JSON.parse(readFileSync('/app/secrets.json', 'utf8'));
      pushCfgCache = {
        users: j?.WECOM_USERS ?? {},
        corpid: j?.WECOM_CORPID ?? '',
        agentid: j?.WECOM_AGENTID ?? '',
        secret: j?.WECOM_SECRET ?? '',
      };
    }
    const credId = `${pushCfgCache.corpid}|${pushCfgCache.secret}`;
    if (pushCfgCredSeen && pushCfgCredSeen !== credId) { wecomToken = ''; wecomTokenExp = 0; }
    pushCfgCredSeen = credId;
  } catch { if (!pushCfgCache) pushCfgCache = { users: {}, corpid: '', agentid: '', secret: '' }; }
  return pushCfgCache;
}
// 兼容旧名：返回「人名 -> userid」映射（发送对象解析逻辑不变）
function loadChanKeys() { return loadPushCfg().users; }
function selfChanKey() {
  const k = loadChanKeys();
  return k['我'] ?? Object.values(k)[0];
}
let wecomToken = '';
let wecomTokenExp = 0;
async function wecomAccessToken(force = false) {
  if (!force && wecomToken && Date.now() < wecomTokenExp) return wecomToken;
  const { corpid, secret } = loadPushCfg();
  if (!corpid || !secret) return '';
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), 8000);
  try {
    const r = await fetch(`https://qyapi.weixin.qq.com/cgi-bin/gettoken?corpid=${encodeURIComponent(corpid)}&corpsecret=${encodeURIComponent(secret)}`, { signal: ctl.signal });
    const j = await r.json().catch(() => ({}));
    if (j?.errcode === 0 && j?.access_token) {
      wecomToken = j.access_token;
      wecomTokenExp = Date.now() + Math.max(60, (j.expires_in ?? 7200) - 300) * 1000;
      return wecomToken;
    }
    void chainLog(`wecom gettoken fail errcode=${j?.errcode ?? '?'}`);
    return '';
  } finally { clearTimeout(timer); }
}
async function wecomSendOnce(userid, content) {
  const token = await wecomAccessToken();
  if (!token) return { ok: false, errcode: 'notoken' };
  const { agentid } = loadPushCfg();
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), 8000);
  try {
    const r = await fetch(`https://qyapi.weixin.qq.com/cgi-bin/message/send?access_token=${token}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ touser: userid, msgtype: 'text', agentid: Number(agentid), text: { content } }),
      signal: ctl.signal,
    });
    const j = await r.json().catch(() => ({}));
    return { ok: j?.errcode === 0 && !j?.invaliduser, errcode: j?.errcode ?? r.status, invaliduser: j?.invaliduser || '' };
  } finally { clearTimeout(timer); }
}
// 模板用短时间：MM-DD HH:MM（bjTimeStr 去年份）
function bjTimeShort() { return bjTimeStr().slice(5); }
// 推送一条到指定人（name 为 null = 用户本人）；凭据与 token 永不进日志
async function pushWx(name, title, desp) {
  const users = loadPushCfg().users;
  const userid = name ? users[name] : selfChanKey();
  if (!userid) {
    void chainLog(`push skipped (no wecom user) name=${name ?? 'self'}`);
    return false;
  }
  let content = title ? `${title}\n${desp ?? ''}` : String(desp ?? '');
  // 按码点累计 UTF-8 字节截断（不切坏 emoji 代理对），超长加尾标；企微 text 上限 2048 字节
  const enc = new TextEncoder();
  if (enc.encode(content).length > 1960) {
    let bytes = 0;
    let out = '';
    for (const ch of content) {
      const n = enc.encode(ch).length;
      if (bytes + n > 1960) break;
      bytes += n;
      out += ch;
    }
    content = out + '\n…（内容过长已截断）';
  }
  try {
    let res = await wecomSendOnce(userid, content);
    if (!res.ok && (res.errcode === 42001 || res.errcode === 40014)) {
      wecomToken = '';
      void chainLog('wecom token rejected, refreshing once');
      res = await wecomSendOnce(userid, content);
    }
    void chainLog(`push ${res.ok ? 'ok' : 'fail'} name=${name ?? 'self'} via=wecom errcode=${res.errcode}${res.invaliduser ? ` invaliduser=${res.invaliduser}` : ''}`);
    return res.ok;
  } catch (e) {
    void chainLog(`push fail name=${name ?? 'self'} via=wecom kind=${classifyError(e).kind}`);
    return false;
  }
}
function bjTimeStr() {
  const d = new Date(Date.now() + 8 * 3600_000);
  const p2 = (n) => String(n).padStart(2, '0');
  return `${d.getUTCFullYear()}-${p2(d.getUTCMonth() + 1)}-${p2(d.getUTCDate())} ${p2(d.getUTCHours())}:${p2(d.getUTCMinutes())}`;
}
let lastAnswerText = '';
let lastAnswerAt = 0;
let lastChatFailPushAt = 0;
let lastSearchFailPushAt = 0;
let chatFailOutstanding = false;   // 对话链已发全挂告警、待补恢复通知
let searchFailOutstanding = false; // 搜索链已发全挂告警、待补恢复通知
// === RELAY 传声筒（方案 §3.3/§3.4/§4）：轮询 wx-relay、空闲播报、统一待决状态机 ===
const RELAY_BASE = 'http://172.17.0.1:8092';
const RELAY_SECRET = SECRETS.RELAY_SECRET ?? '';
let stashedEngine = null; // 引擎无启动回调：首条消息时 stash，供轮询器在对话外播报
let lastActivityAt = 0; // speakSmart 时打点，与 lastTurnAt 合取判空闲
let relayBusy = false;
let lastRelaySpeakAt = 0;
let lastRelayCtx = null; // { fromName, at }：显式回复口令的 5 分钟上下文
const spokenRelayHashes = new Map(); // id -> at：播报后 ack 丢失时防重复播报（10 分钟）
let pendingState = 'NONE'; // NONE | FOLLOWUP | RELAY_REPLY | NOTE_DISAMBIG（互斥，§4）
let pendingCtx = null;
let pendingSince = 0;
function setPending(state, ctx) { pendingState = state; pendingCtx = ctx ?? null; pendingSince = Date.now(); }
function clearPending() { pendingState = 'NONE'; pendingCtx = null; }
const RELAY_STOP_RE = /^(闭嘴|退下|不用了|不回|别发了|不用回|别回了|不发了)/;
const RELAY_CMD_RE = /^(?:回复微信|回消息)[：:\s]*(.+)$/s;
function armRelayReplyWake(engine, ctx, spokenText = '') {
  let remain;
  if (lastPlayInfo && lastPlayInfo.durationMs > 0) {
    remain = Math.max(600, lastPlayInfo.at + lastPlayInfo.durationMs + 1200 - Date.now());
    lastPlayInfo = null;
  } else {
    remain = Math.max(600, estimateSpeechMs(spokenText) - (lastRelaySpeakAt ? Date.now() - lastRelaySpeakAt : 0) + 500);
  }
  if (wakeTimer) clearTimeout(wakeTimer);
  wakeTimer = setTimeout(async () => {
    wakeTimer = null;
    try {
      const ok = await engine.MiOT.doAction(5, 3);
      if (ok) {
        if (pendingState === 'RELAY_REPLY' && pendingCtx === ctx) ctx.windowUntil = Date.now() + 15000;
        void chainLog('wake fired for relay reply');
      } else {
        void chainLog('wake-failed for relay reply');
      }
    } catch (e) {
      void chainLog(`wake-failed for relay reply: ${e?.message ?? e}`);
    }
  }, remain);
}
// 留言播报音量保障：当前音量低于 50 时临时提到 50，播完按真实时长恢复原值（只升不降，全程失败不阻塞播报）
async function relayVolumeBoost(engine) {
  try {
    const v = await engine.MiOT.getProperty(2, 1);
    if (typeof v === 'number' && v >= 0 && v < 50) {
      const ok = await engine.MiOT.setProperty(2, 1, 50);
      if (ok) { void chainLog(`relay volume boost ${v} -> 50`); return v; }
    }
  } catch {}
  return null;
}
function relayVolumeRestoreLater(engine, saved, spokenText) {
  if (saved === null) return;
  let delay;
  if (lastPlayInfo && lastPlayInfo.durationMs > 0) {
    delay = Math.max(600, lastPlayInfo.at + lastPlayInfo.durationMs + 800 - Date.now());
  } else {
    delay = Math.min(20000, 2000 + spokenText.length * 240);
  }
  setTimeout(() => {
    engine.MiOT.setProperty(2, 1, saved)
      .then((ok) => { void chainLog(`relay volume restore -> ${saved} ok=${ok}`); })
      .catch(() => {});
  }, delay);
}
async function reportReplyToPage(ctx, text) {
  try {
    const ctl = new AbortController();
    const tm = setTimeout(() => ctl.abort(), 3000);
    const r = await fetch(`${RELAY_BASE}/q/${RELAY_SECRET}/report-reply`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id: ctx.id, text }), signal: ctl.signal,
    });
    clearTimeout(tm);
    return r.ok;
  } catch { return false; }
}
async function reportNoReplyToPage(ctx) {
  try {
    const ctl = new AbortController();
    const tm = setTimeout(() => ctl.abort(), 3000);
    const r = await fetch(`${RELAY_BASE}/q/${RELAY_SECRET}/report-noreply`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id: ctx.id }), signal: ctl.signal,
    });
    clearTimeout(tm);
    return r.ok;
  } catch { return false; }
}
async function relayPollOnce() {
  if (!RELAY_SECRET) return;
  // 待决状态过期清扫：窗口过后无人接话时自解除，否则会一直堵住后续留言播报
  try {
    if (pendingState === 'RELAY_REPLY' && pendingCtx) {
      const ctx = pendingCtx;
      const deadline = ctx.windowUntil > 0 ? ctx.windowUntil + 5000 : ctx.at + 90 * 1000;
      if (Date.now() > deadline) {
        clearPending();
        if (ctx.id) void reportNoReplyToPage(ctx);
        void chainLog(`relay no-reply reported to page from=${ctx.fromName}`);
      }
    } else if (pendingState === 'FOLLOWUP') {
      const expiry = followUpArmedUntil > pendingSince ? followUpArmedUntil + 5000 : pendingSince + 120 * 1000;
      if (Date.now() > expiry) { clearPending(); void chainLog('pending FOLLOWUP expired, cleared'); }
    } else if (pendingState === 'NOTE_DISAMBIG' && pendingCtx) {
      if (Date.now() - pendingCtx.at > 65 * 1000) { clearPending(); void chainLog('pending NOTE_DISAMBIG expired, cleared'); }
    }
  } catch {}
  let j;
  try {
    const ctl = new AbortController();
    const t = setTimeout(() => ctl.abort(), 4000);
    const canPlay = !!stashedEngine && !relayBusy && !wakeTimer && followUpArmedUntil <= Date.now() && pendingState === 'NONE' && (Date.now() - Math.max(lastTurnAt, lastActivityAt) >= 12000);
    const r = await fetch(`${RELAY_BASE}/q/${RELAY_SECRET}/pending?ready=${canPlay ? 1 : 0}&lastturn=${Math.floor(lastTurnAt / 1000)}`, { signal: ctl.signal });
    clearTimeout(t);
    if (!r.ok) return;
    j = await r.json();
  } catch { return; }
  for (const n of j.notices ?? []) {
    void pushWx(n.to ?? null, n.title, n.desp);
    void chainLog(`relay notice pushed to=${n.to ?? 'self'} title=${n.title}`);
  }
  const item = j.item;
  if (!item || !stashedEngine || relayBusy) return;
  const idleFor = Date.now() - Math.max(lastTurnAt, lastActivityAt);
  if (wakeTimer || followUpArmedUntil > Date.now() || pendingState !== 'NONE' || idleFor < 12000) return;
  relayBusy = true;
  try {
    const seenAt = spokenRelayHashes.get(item.id);
    if (seenAt && Date.now() - seenAt < 10 * 60 * 1000) {
      void chainLog(`relay item already spoken, ack only id=${item.id}`);
    } else {
      const spokenText = `微信留言，${item.fromName}说：${item.text}`;
      const savedVol = await relayVolumeBoost(stashedEngine);
      lastRelaySpeakAt = Date.now();
      await speakSmart(stashedEngine, spokenText);
      relayVolumeRestoreLater(stashedEngine, savedVol, spokenText);
      for (const [k, t] of spokenRelayHashes) if (Date.now() - t > 10 * 60 * 1000) spokenRelayHashes.delete(k);
      spokenRelayHashes.set(item.id, Date.now());
      lastActivityAt = Date.now();
      void chainLog(`relay spoken id=${item.id} from=${item.fromName} len=${item.text.length}`);
    }
    await fetch(`${RELAY_BASE}/q/${RELAY_SECRET}/ack`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id: item.id }),
    }).catch(() => {});
    if (!(seenAt && Date.now() - seenAt < 10 * 60 * 1000)) {
      const ctx = { id: item.id, fromName: item.fromName, at: Date.now(), windowUntil: 0 };
      lastRelayCtx = { id: item.id, fromName: item.fromName, at: Date.now() };
      setPending('RELAY_REPLY', ctx);
      armRelayReplyWake(stashedEngine, ctx, `微信留言，${item.fromName}说：${item.text}`);
    }
  } finally {
    relayBusy = false;
  }
}
if (RELAY_SECRET) {
  const relayPollTimer = setInterval(() => { void relayPollOnce(); }, 5000);
  if (process.env.MIGPT_TEST) relayPollTimer.unref?.();
}


// === NOTES-PURE-BEGIN ===
const NOTE_WRITE_RE = /^请?(?:记一下|记住|帮我记一下|帮我记着|帮我记)[，、：:\s]*/;
const NOTE_ADVICE_RE = /^(以后|下次|今后|一定要|要记得|千万)/;
const NOTE_SENSITIVE_RE = /(密码|验证码|银行卡号|身份证号)/;
const NOTE_POS_RE = /(放|停|塞|搁|藏|丢|在|是)/;
const NOTE_FORCE_STRIP_RE = /^(请问|请讲讲|请讲|请介绍|请解释|请说说|请告诉我|请教|请分析|请比较|请评价)/;
function normalizeNoteText(s) {
  return (s ?? '').replace(/[\s，、；：·]/g, '').replace(/[。！？!?；;：:]/g, '');
}
function isSensitiveNote(text) {
  if (NOTE_SENSITIVE_RE.test(text)) return true;
  return /\d{10,}/.test(text.replace(/[\s-]/g, ''));
}
function extractNoteKey(text) {
  const t = (text ?? '').replace(/^(?:我)?把/, '');
  const m = t.match(NOTE_POS_RE);
  if (!m || m.index === 0) return null;
  return t.slice(0, m.index) || null;
}
function dedupeKeyOf(key) {
  return key ? key.replace(/^我的/, '') : null;
}
function classifyNoteIntent(rawText) {
  const raw = (rawText ?? '').trim();
  const t = raw.replace(NOTE_FORCE_STRIP_RE, '');
  const wm = t.match(NOTE_WRITE_RE);
  if (wm) {
    const content = t.slice(wm[0].length).replace(/^[，、：:\s]+/, '').replace(/[。]$/, '').trim();
    if (!content) return { kind: 'write-empty' };
    if (NOTE_ADVICE_RE.test(content)) return null; // 「记住以后要早点睡」类泛指建议，不是备忘
    if (isSensitiveNote(content)) return { kind: 'write-sensitive' };
    return { kind: 'write', content };
  }
  const dm = t.match(/^(?:删掉|删除|忘掉)(?:关于)?(.+?)(?:的)?(?:那条|这条|记录|备忘)?[。]?$/);
  if (dm && dm[1] && dm[1].trim()) return { kind: 'delete', keyword: dm[1].trim() };
  if (/^(删掉|删除|忘掉)(那条|这条|记录|备忘)?[。]?$/.test(t)) return { kind: 'delete-bare' };
  const lm = t.match(/^(.+?)(放|停|塞|搁|藏|丢)哪(了|儿|里)?[？?。]?$/);
  if (lm) return { kind: 'query', subject: lm[1].replace(/^(?:我)?把/, '') };
  const lm2 = t.match(/^(.+?)记(在|到)哪(了|儿)?[？?。]?$/);
  if (lm2) return { kind: 'query', subject: lm2[1] };
  const rm = t.match(/有没有记过(.+?)[？?。]?$/);
  if (rm) return { kind: 'query', subject: rm[1] };
  const rm2 = t.match(/之前记的(.+?)(是什么|在哪|来着)?[？?。]?$/);
  if (rm2 && rm2[1] && !/^(东西|事|内容)$/.test(rm2[1])) return { kind: 'query', subject: rm2[1] };
  if (/(我记了(些|了)?什么|我都记了(些|什么)|备忘(里)?(有啥|有什么|记了什么|都有什么)|之前记的(东西|事|内容)?(是什么|有哪些)?)/.test(t)) return { kind: 'list' };
  return null;
}
function noteBigrams(s) {
  const t = normalizeNoteText(s);
  const set = new Set();
  for (let i = 0; i < t.length - 1; i++) set.add(t.slice(i, i + 2));
  return set;
}
function scoreNoteText(query, noteText) {
  const q = noteBigrams(query);
  if (!q.size) return 0;
  const n = noteBigrams(noteText);
  let hit = 0;
  q.forEach((g) => { if (n.has(g)) hit++; });
  let s = hit / q.size;
  if (normalizeNoteText(noteText).includes(normalizeNoteText(query))) s += 0.5;
  return s;
}
function resolveNoteQuery(book, query) {
  const scored = book.notes.map((n) => ({ note: n, score: scoreNoteText(query, n.text) }))
    .sort((a, b) => b.score - a.score);
  if (!scored.length || scored[0].score < 0.34) return { type: 'none', candidates: [] };
  const top = scored[0];
  const cands = scored.filter((x) => x.score >= 0.34 && x.score >= top.score - 0.15).slice(0, 3);
  if (cands.length > 1) return { type: 'ambiguous', candidates: cands.map((x) => x.note) };
  return { type: 'hit', note: top.note, candidates: [top.note] };
}
function applyNoteWrite(book, content, ts) {
  const key = extractNoteKey(content);
  const dk = dedupeKeyOf(key);
  const existing = dk ? book.notes.find((n) => n.key && dedupeKeyOf(n.key) === dk) : null;
  if (existing) {
    const prevText = existing.text;
    existing.prevText = prevText;
    existing.prevAt = existing.updatedAt;
    existing.text = content;
    existing.key = key;
    existing.updatedAt = ts;
    return { action: 'updated', note: existing, prevText };
  }
  const id = book.notes.reduce((mx, n) => Math.max(mx, n.id || 0), 0) + 1;
  const note = { id, text: content, key, createdAt: ts, updatedAt: ts, prevText: null, prevAt: null };
  book.notes.push(note);
  return { action: 'created', note, prevText: null };
}
function applyNoteDelete(book, keyword) {
  const r = resolveNoteQuery(book, keyword);
  if (r.type !== 'hit') return r;
  book.notes = book.notes.filter((n) => n.id !== r.note.id);
  return { type: 'deleted', note: r.note };
}
const NOTE_FILLER_RE = /请问|上次|一下|是什么|什么时候|时候|几号|多少|怎么|哪里|哪儿|我的|家里|大概|还有|到底|帮我|的|了|吗|呢|啊/g;
function stripNoteFiller(text) {
  return (text ?? '').replace(NOTE_FILLER_RE, '');
}
function noteCharOverlap(qNorm, noteText) {
  const qs = new Set(qNorm.split(''));
  if (!qs.size) return 0;
  const ns = new Set(normalizeNoteText(noteText).split(''));
  let hit = 0;
  qs.forEach((c) => { if (ns.has(c)) hit++; });
  const ratio = hit / qs.size;
  // 字面一路单独双门槛：短句撞 1 个常用字即 0.5 的假阳性太多（专家 round-4 实测），
  // 命中字数与重合度同时达标才计分；bigram 一路仍走 prescreenNotes 的 0.45 总门槛。
  return hit >= 2 && ratio >= 0.67 ? ratio : 0;
}
// 事实类问题的注入预筛：返回 [{text, score}]（门槛 0.45，最多 3 条），无命中返回 []
const PRESCREEN_GENERIC_BIGRAMS = new Set(['早上', '晚上', '上午', '下午', '中午', '今天', '明天', '昨天', '现在', '吃饭', '喝水', '睡觉', '出门', '回家', '上班', '下班']);
function prescreenBigramScore(q, noteText) {
  const grams = noteBigrams(q);
  if (!grams.size) return 0;
  const noteGrams = noteBigrams(noteText);
  let hit = 0;
  // 停用词只跳过 hit 计数、不删 gram：删了会缩小分母，反而把跨界词的比例抬过门槛（专家 round-5 实测）
  grams.forEach((g) => { if (!PRESCREEN_GENERIC_BIGRAMS.has(g) && noteGrams.has(g)) hit++; });
  let s = hit / grams.size;
  if (normalizeNoteText(noteText).includes(normalizeNoteText(q))) s += 0.5;
  return s;
}
function prescreenNotes(book, rawQuery) {
  const q = stripNoteFiller(String(rawQuery ?? '').trim());
  const qn = normalizeNoteText(q);
  if (qn.length < 2) return [];
  return book.notes.map((n) => {
    const b = prescreenBigramScore(q, n.text);
    const c = noteCharOverlap(qn, n.text);
    let s = Math.max(b, c);
    let kb = 0;
    if (n.key && n.key.length >= 2 && qn.includes(normalizeNoteText(n.key))) { kb = 0.5; s += kb; }
    return { text: n.text, score: s, bigram: b, char: c, keyBonus: kb };
  }).filter((x) => x.score >= 0.45).sort((a, b) => b.score - a.score).slice(0, 3);
}
// === NOTES-PURE-END ===
const NOTES_PATH = process.env.MIGPT_NOTES_PATH || '/app/data/notes.json';
let notesBook = { version: 1, notes: [] };
let notesMtime = 0;
// 原消歧变量已收编进统一状态机（pendingState/pendingCtx，见 RELAY 段）
function noteNow() { return new Date().toLocaleString('sv-SE', { timeZone: 'Asia/Shanghai' }); }
function loadNotesFromDisk() {
  const parsed = JSON.parse(readFileSync(NOTES_PATH, 'utf8'));
  if (parsed && Array.isArray(parsed.notes)) {
    notesBook = parsed;
    try { notesMtime = statSync(NOTES_PATH).mtimeMs; } catch {}
  }
}
function reloadNotesIfChanged() {
  try { if (statSync(NOTES_PATH).mtimeMs !== notesMtime) loadNotesFromDisk(); } catch {}
}
function saveNotes() {
  const tmp = NOTES_PATH + '.tmp';
  writeFileSync(tmp, JSON.stringify(notesBook, null, 2));
  renameSync(tmp, NOTES_PATH);
  try { notesMtime = statSync(NOTES_PATH).mtimeMs; } catch {}
}
try {
  if (existsSync(NOTES_PATH)) loadNotesFromDisk();
} catch (e) {
  try { renameSync(NOTES_PATH, NOTES_PATH + '.corrupt-' + Date.now()); } catch {}
  void chainLog(`ALERT kind=notes-corrupt: ${e?.message ?? e}`);
}
async function speakNoteReply(engine, text, armWake) {
  await engine.speaker.abortXiaoAI().catch(() => {});
  const t0 = Date.now();
  await speakSmart(engine, text);
  if (!armWake) return;
  let remain;
  if (lastPlayInfo && lastPlayInfo.durationMs > 0) {
    remain = Math.max(600, lastPlayInfo.at + lastPlayInfo.durationMs + 1200 - Date.now());
    lastPlayInfo = null;
  } else {
    remain = Math.max(600, estimateSpeechMs(text) - (Date.now() - t0) + 500);
  }
  if (wakeTimer) clearTimeout(wakeTimer);
  wakeTimer = setTimeout(async () => {
    wakeTimer = null;
    try {
      const ok = await engine.MiOT.doAction(5, 3);
      if (ok) {
        if (pendingState !== 'NOTE_DISAMBIG') {
          followUpArmedUntil = Date.now() + 15000;
          setPending('FOLLOWUP', null);
        }
        void chainLog('wake fired for note disambiguation');
      } else {
        void chainLog('wake-failed for note disambiguation');
      }
    } catch (e) {
      void chainLog(`wake-failed for note disambiguation: ${e?.message ?? e}`);
    }
  }, remain);
}
function matchNoteSelection(raw, st) {
  const t = raw.trim();
  if (/^(取消|算了|都不要|不删了|不用了)/.test(t)) return 'cancel';
  const im = t.match(/^(?:第)?([一二三四五12345])(?:个|条|项)?/);
  if (im) {
    const idx = '一二三四五'.indexOf(im[1]) >= 0 ? '一二三四五'.indexOf(im[1]) : Number(im[1]) - 1;
    if (idx >= 0 && idx < st.ids.length) return st.ids[idx];
    return null;
  }
  const cands = notesBook.notes.filter((n) => st.ids.includes(n.id));
  for (const n of cands) {
    if (n.key && t.includes(n.key)) return n.id;
    if (t.length >= 2 && n.text.includes(t)) return n.id;
  }
  return null;
}
async function handleNoteIntent(engine, msg) {
  reloadNotesIfChanged();
  const raw = msg.text.trim();
  if (pendingState === 'NOTE_DISAMBIG' && pendingCtx && Date.now() - pendingCtx.at < 60_000) {
    const st = pendingCtx;
    if (st.action === 'write-content') {
      clearPending();
      if (isSensitiveNote(raw)) {
        void chainLog(`note refused (two-step, sensitive) len=${raw.length}`);
        await speakNoteReply(engine, '这条里有密码或号码类的敏感信息，我不能记。', false);
        return true;
      }
      if (!NOTE_ADVICE_RE.test(raw) && raw.length >= 2) {
        const r = applyNoteWrite(notesBook, raw.replace(/[。]$/, ''), noteNow());
        saveNotes();
        void chainLog(`note ${r.action} (two-step) key=${r.note.key} text="${raw.slice(0, 40)}"`);
        await speakNoteReply(engine, r.action === 'updated' ? `已更新。原来记的是：${r.prevText}。现在改成：${raw}。` : `记好了：${raw}。`, false);
        return true;
      }
      return false; // 不像备忘内容，放弃待记状态，按常规流程
    }
    const sel = matchNoteSelection(raw, st);
    if (sel === 'cancel') {
      clearPending();
      await speakNoteReply(engine, st.action === 'delete' ? '好的，不删了。' : '好的。', false);
      return true;
    }
    if (sel) {
      clearPending();
      const note = notesBook.notes.find((n) => n.id === sel);
      if (!note) return false;
      if (st.action === 'delete') {
        notesBook.notes = notesBook.notes.filter((n) => n.id !== sel);
        saveNotes();
        void chainLog(`note deleted id=${sel} text="${note.text.slice(0, 40)}"`);
        await speakNoteReply(engine, `删掉了：${note.text}。`, false);
      } else {
        await speakNoteReply(engine, `你记的是：${note.text}。`, false);
      }
      return true;
    }
    clearPending(); // 不是选择，放弃消歧，继续正常分类
  } else {
    clearPending();
  }
  const c = classifyNoteIntent(raw);
  if (!c) return false;
  if (c.kind === 'write-empty') {
    setPending('NOTE_DISAMBIG', { action: 'write-content', ids: [], at: Date.now() });
    await speakNoteReply(engine, '好，要记什么？你说。', true);
    return true;
  }
  if (c.kind === 'write-sensitive') {
    void chainLog(`note rejected (sensitive) q="${raw.slice(0, 40)}"`);
    await speakNoteReply(engine, '这条里有密码或号码类的敏感信息，我不能记。', false);
    return true;
  }
  if (c.kind === 'write') {
    const r = applyNoteWrite(notesBook, c.content, noteNow());
    saveNotes();
    void chainLog(`note ${r.action} key=${r.note.key} text="${c.content.slice(0, 40)}"`);
    await speakNoteReply(engine, r.action === 'updated' ? `已更新。原来记的是：${r.prevText}。现在改成：${c.content}。` : `记好了：${c.content}。`, false);
    return true;
  }
  if (c.kind === 'list') {
    if (!notesBook.notes.length) {
      await speakNoteReply(engine, '备忘里还什么都没记。', false);
      return true;
    }
    const latest = [...notesBook.notes].sort((a, b) => (b.updatedAt > a.updatedAt ? 1 : -1)).slice(0, 3);
    await speakNoteReply(engine, `你一共记了 ${notesBook.notes.length} 条。最近的是：${latest.map((n) => n.text).join('；')}。`, false);
    return true;
  }
  if (c.kind === 'query' || c.kind === 'delete' || c.kind === 'delete-bare') {
    const keyword = c.kind === 'query' ? c.subject : c.kind === 'delete' ? c.keyword : '';
    const r = c.kind === 'delete-bare'
      ? (notesBook.notes.length ? { type: 'ambiguous', candidates: [...notesBook.notes].sort((a, b) => (b.updatedAt > a.updatedAt ? 1 : -1)).slice(0, 3) } : { type: 'none', candidates: [] })
      : resolveNoteQuery(notesBook, keyword);
    if (r.type === 'none') {
      await speakNoteReply(engine, c.kind === 'query' ? '这个我没记过。' : '没找到这条备忘。', false);
      return true;
    }
    if (r.type === 'ambiguous') {
      setPending('NOTE_DISAMBIG', { action: c.kind === 'query' ? 'query' : 'delete', ids: r.candidates.map((n) => n.id), at: Date.now() });
      const list = r.candidates.map((n, i) => `${'一二三四五'[i]}，${n.text}`).join('；');
      await speakNoteReply(engine, c.kind === 'query' ? `我记了 ${r.candidates.length} 条相关的：${list}。你问的是哪一条？` : `找到 ${r.candidates.length} 条相关的，要删哪一条？${list}。`, true);
      return true;
    }
    if (c.kind === 'delete') {
      const del = applyNoteDelete(notesBook, keyword);
      if (del.type === 'deleted') {
        saveNotes();
        void chainLog(`note deleted id=${del.note.id} text="${del.note.text.slice(0, 40)}"`);
        await speakNoteReply(engine, `删掉了：${del.note.text}。`, false);
        return true;
      }
      return false;
    }
    await speakNoteReply(engine, `你记的是：${r.note.text}。`, false);
    return true;
  }
  return false;
}

// 追问环节的收尾语（整句匹配）：命中则不回答、不再唤醒，静默结束
// 礼貌确认类收尾：无后续意图的确认/致谢/告别 —— 借原生回一句自然收尾，我们不再唤醒。
const POLITE_CLOSINGS = new Set([
  '谢谢', '谢谢啦', '谢谢你', '谢谢您', '感谢', '多谢', '辛苦了',
  '好的', '好', '好吧', '行', '行了', '可以', '可以了', '没问题',
  '知道了', '我知道了', '明白了', '懂了', '了解', '收到',
  '嗯', '嗯嗯', '哦', '噢', 'OK', 'ok', 'Okay', '欧克',
  '就这样', '就这样吧', '先这样', '先这样吧', '这样吧', '没事了', '不用了',
  '再见', '拜拜', '晚安', '好嘞', '好滴', '妥了', '明白', '算了', '那算了', '先不问了', '没有了', '没了'
]);
// 命令制止类收尾：用户明确要它停 —— 静默中止，任何回复都违背意图。
const COMMAND_CLOSINGS = new Set([
  '闭嘴', '安静', '别说了', '别讲了', '不要说了', '停止', '停', '停一下', '打住', '别念了', '退下', '关机', '够了', '不想听了'
]);
const INTERJECTION_RE = /^([嗯好行哦噢])\1{1,2}$/; // 嗯嗯/好好好/行行行 这类纯语气叠词
const CLOSING_PREFIXES = [...POLITE_CLOSINGS, ...COMMAND_CLOSINGS].sort((a, b) => b.length - a.length);
function closingClass(s) {
  if (POLITE_CLOSINGS.has(s) || INTERJECTION_RE.test(s)) return 'polite';
  if (COMMAND_CLOSINGS.has(s)) return 'command';
  return null;
}
// 追问收尾分类（纯函数）：返回 cls（polite/command/null）与剥离前缀后的正文 restText。
// 防削残三原则：①句末带问号按提问处理；②前缀仅在后随停顿标点、或紧接「那/还/另/再/顺」时才剥；
// ③无标点时仅当剥后剩余本身是收尾语才剥（「嗯谢谢」可剥，「可以吃海鲜吗」「了解一下它的历史」不剥）。
function classifyClosing(rawText) {
  const trimmed = rawText.trim();
  const stripPunct = (s) => s.replace(/[\s，。！？、,.!?；;：:~～…]/g, '');
  const bare = stripPunct(trimmed);
  let restRaw = trimmed;
  const preMatch =
    /^(谢谢你|谢谢您|谢谢啦|谢谢|多谢|辛苦了|我知道了|知道了|明白了|懂了|了解|收到|没问题|可以了|行了|好的|好吧|好|行|嗯+|哦+|噢+)(?:[，,。！!\s；;、…]+|(?=[那还另再顺]))(.+)$/.exec(trimmed);
  if (preMatch) {
    restRaw = preMatch[2].trim();
  } else {
    for (const pre of CLOSING_PREFIXES) {
      if (bare.startsWith(pre) && closingClass(bare.slice(pre.length))) {
        restRaw = bare.slice(pre.length);
        break;
      }
    }
  }
  const restBare = stripPunct(restRaw);
  let cls = null;
  if (!/[？?]$/.test(trimmed)) {
    cls = closingClass(bare) || closingClass(restBare) || (restBare.length <= 1 ? 'command' : null);
  }
  return { cls, restText: restRaw };
}

// 两条线路，按顺序尝试：前一条超时/报错/限流就自动切下一条
const PROVIDERS = [
  {
    name: 'SenseNova-Lite',
    baseURL: 'https://token.sensenova.cn/v1',
    apiKey: SN_KEY,
    model: 'sensenova-6.8-flash-lite', // 商汤自家轻量模型：DS 端点被 RPM 限流，lite 实测可用且关思考生效
    timeoutMs: 12000,
    extraBody: { reasoning_effort: 'none' }, // 商汤默认开思考且默认 high，语音场景必须关
  },
  {
    name: 'ArkDS-Economy',
    baseURL: 'https://ark.cn-beijing.volces.com/api/v3',
    apiKey: ARK_KEY,
    model: 'deepseek-v4-1-flash-economy-261017', // 方舟 DS 经济版：与标准版同题实测质量/速度无差别，价格更低
    timeoutMs: 12000,
    extraBody: { thinking: { type: 'disabled' } }, // 方舟 DS 同样默认开思考，语音场景关掉（实测参数有效）
  },
];

// ---------- 结构化日志：统一 [CHAIN] 前缀，docker logs 里可 grep；同时尽量落盘 ----------
const CHAIN_LOG_PATH = process.env.MIGPT_CHAIN_LOG || '/opt/migpt/logs/chain.log';
let logFs = null;
async function ensureLogFs() {
  if (logFs !== null) return logFs;
  try {
    const fs = await import('node:fs');
    fs.mkdirSync('/opt/migpt/logs', { recursive: true });
    logFs = fs;
  } catch {
    logFs = false; // 容器内路径不可写时只走 console（docker logs 仍可查）
  }
  return logFs;
}
async function chainLog(line) {
  const stamped = `[CHAIN] ${new Date().toISOString()} ${line}`;
  console.log(stamped);
  const fs = await ensureLogFs();
  if (fs) {
    try {
      fs.appendFileSync(CHAIN_LOG_PATH, stamped + '\n');
    } catch {}
  }
}

// passToken 失效告警：登录失败发生在引擎轮询层（进不到 onMessage），
// 包装 console.error 捕捉鉴权类报错，写一条显性 [CHAIN] 告警（1 小时防抖）
let lastAuthAlertAt = 0;
let lastAuthPushAt = 0;
let authErrHits = [];
const origConsoleError = console.error.bind(console);
console.error = (...args) => {
  origConsoleError(...args);
  try {
    const s = args.map((a) => (a instanceof Error ? a.message : String(a?.message ?? a))).join(' ');
    if (/401|unauthorized|passtoken|servicetoken/i.test(s)) {
      const nowA = Date.now();
      if (nowA - lastAuthAlertAt > 3600_000) {
        lastAuthAlertAt = nowA;
        void chainLog('ALERT kind=mi-auth detail=疑似 passToken 失效或小米鉴权失败，请检查登录状态');
      }
      // 推送确认：2 分钟滑窗内命中 ≥2 次才推（滤小米云端单次 401 抖动；真失效在引擎高频轮询下会连续命中）
      authErrHits = authErrHits.filter((t) => nowA - t <= 120_000);
      authErrHits.push(nowA);
      // 复提醒间隔 12 小时：首报经滑窗确认后即时，之后早晚各提醒一次（失效不会自愈、须人工处理）
      if (authErrHits.length >= 2 && (lastAuthPushAt === 0 || nowA - lastAuthPushAt > 12 * 3600_000)) {
        lastAuthPushAt = nowA;
        authErrHits = [];
        void pushWx(null, '⚠️ 告警 · 登录疑似失效', `小米鉴权报错，音箱可能已掉线。\n\n▸ 处理：运行 fill-passtoken 脚本更新后重启 migpt 容器\n▸ 摘要：${redactForPush(s)}\n▸ 时间：${bjTimeShort()}`);
      }
    }
  } catch {}
};

// 把 fetch/HTTP 错误归类，日志里一眼看清原因
async function httpErr(resp) {
  let code = '';
  try {
    const t = await resp.text();
    const m = /"(?:code|Code|type)":\s*"([^"]{1,60})"/.exec(t ?? '');
    if (m) code = ` ${m[1]}`;
  } catch {}
  return new Error(`HTTP ${resp.status}${code}`);
}

function classifyError(e) {
  if (e?.name === 'AbortError') return { kind: 'timeout', detail: '请求超时被中止' };
  if (/InsufficientBalance|AccountOverdue|insufficient|Overdue|余额不足|欠费/i.test(e?.message ?? ''))
    return { kind: 'balance', detail: '余额不足/欠费（服务商回执）' };
  const m = /HTTP (\d{3})/.exec(e?.message ?? '');
  if (m) {
    const status = Number(m[1]);
    if (status === 402) return { kind: 'balance', status, detail: '余额不足/欠费' };
    if (status === 401 || status === 403)
      return { kind: 'auth', status, detail: '密钥无效或无权限' };
    if (status === 429) return { kind: 'rate', status, detail: '限流或额度耗尽' };
    if (status >= 500) return { kind: 'server', status, detail: '服务商 5xx' };
    return { kind: 'http', status, detail: `HTTP ${status}` };
  }
  if (/empty/.test(e?.message ?? '')) return { kind: 'empty', detail: '返回内容为空' };
  return { kind: 'network', detail: e?.message ?? String(e) };
}

// 简单滚动历史（最近 10 轮）
const history = [];
function pushHistory(role, content) {
  if (role === 'user') {
    // 压缩除最新一轮外的长 assistant 回复，控制历史体积；最新一轮保全文，
    // 否则「第三条细说一下」会因上一轮被截断而失忆
    let seenLatestAssistant = false;
    for (let i = history.length - 1; i >= 0; i--) {
      const m = history[i];
      if (m.role !== 'assistant') continue;
      if (!seenLatestAssistant) {
        seenLatestAssistant = true;
        continue;
      }
      if (m.content.length > 220) history[i] = { ...m, content: m.content.slice(0, 220) + '…' };
    }
  }
  history.push({ role, content });
  while (history.length > 20) history.shift();
}

async function chatOnce(p, messages) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), p.timeoutMs);
  const t0 = Date.now();
  try {
    const resp = await fetch(`${p.baseURL}/chat/completions`, {
      method: 'POST',
      signal: ctrl.signal,
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${p.apiKey}`,
      },
      body: JSON.stringify({
        model: p.model,
        messages,
        stream: false,
        temperature: 0.7,
        max_tokens: 500,
        ...(p.extraBody ?? {}),
      }),
    });
    if (!resp.ok) throw await httpErr(resp);
    const data = await resp.json();
    const text = data?.choices?.[0]?.message?.content?.trim();
    if (!text) throw new Error('empty content');
    return { text, ms: Date.now() - t0 };
  } finally {
    clearTimeout(timer);
  }
}

async function askChain(userText, isFollowUp = false) {
  lastMediaList = null;
  reloadNotesIfChanged();
  let injected = prescreenNotes(notesBook, userText);
  if (!injected.length && isFollowUp && lastInjected.notes.length && Date.now() - lastInjected.at < 3 * 60 * 1000) {
    injected = lastInjected.notes;
    void chainLog('notes injected (follow-up carry)');
  }
  if (injected.length) {
    lastInjected = { notes: injected, at: Date.now() };
    void chainLog(`notes injected n=${injected.length} via=${injected.map((x) => `[bigram:${x.bigram.toFixed(2)} char:${x.char.toFixed(2)} key:+${x.keyBonus.toFixed(1)} => ${x.score.toFixed(2)}]`).join(' ')}`);
  } else if (!isFollowUp) {
    lastInjected = { notes: [], at: 0 }; // 新话题未命中：清掉上一话题的保底，防追问串台
  }
  const messages = [
    { role: 'system', content: sysPrompt(injected) },
    ...history,
    { role: 'user', content: userText },
  ];
  let lastClass = null;
  for (const p of PROVIDERS) {
    if (!p.apiKey || p.apiKey.startsWith('__')) {
      void chainLog(`skip provider=${p.name} reason=key-not-configured`);
      continue;
    }
    try {
      const { text, ms } = await chatOnce(p, messages);
      void chainLog(`ok provider=${p.name} ms=${ms} q="${userText.slice(0, 40)}"`);
      pushHistory('user', userText);
      pushHistory('assistant', text);
      return text;
    } catch (e) {
      lastClass = classifyError(e);
      void chainLog(
        `fail provider=${p.name} kind=${lastClass.kind} status=${lastClass.status ?? '-'} detail=${lastClass.detail}`,
      );
    }
  }
  const err = new Error('all providers failed');
  err.failureClass = lastClass;
  throw err;
}

// 时效类问题：走 DeepSeek 原生联网搜索（Anthropic 兼容端点），模型会把搜索结果整理成完整答案
const TIME_SENSITIVE =
  /今天|今日|明天|昨天|最新|新闻|现在.{0,6}(价格|股价|汇率|天气)|股价|汇率|金价|油价|热搜|刚刚|最近.{0,4}(发生|新闻|消息)|实时/;


const SEARCH_INSTR =
  '\n（这是联网搜索的回答要求：先给结论，再展开，篇幅按问题类型调整。问某个具体数值或事实，一两句报结论即可；问新闻、大事这类盘点，挑最重要的三条左右，每条先用一句话说清核心、再补一句背景，结尾可以留一句想细听哪条可以继续问；问某个概念或事件的来龙去脉，把定义和关键点讲透，可以长一些，分段口语讲。不要念网址和来源标注，不要用列表格式。篇幅服从问题本身，不为凑条数砍内容，也不注水。本要求优先于人设里的简短限制。）';

// 时效类问题第一线：方舟联网搜索（DS 标准版 + 豆包搜索源），实测约 7 秒
async function askWithArkSearch(userText) {
  lastMediaList = null;
  const q = userText + SEARCH_INSTR;
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 15000);
  const t0 = Date.now();
  try {
    const resp = await fetch('https://ark.cn-beijing.volces.com/api/v3/responses', {
      method: 'POST',
      signal: ctrl.signal,
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${ARK_KEY}`,
      },
      body: JSON.stringify({
        model: 'deepseek-v4-1-flash-261017',
        input: [
          { role: 'system', content: sysPrompt() },
          ...history,
          { role: 'user', content: q },
        ],
        tools: [{ type: 'web_search', max_keyword: 2 }],
        tool_choice: 'auto',
        thinking: { type: 'disabled' },
      }),
    });
    if (!resp.ok) throw await httpErr(resp);
    const data = await resp.json();
    const output = Array.isArray(data?.output) ? data.output : [];
    const text = output
      .filter((i) => i?.type === 'message')
      .flatMap((i) => (Array.isArray(i.content) ? i.content : []))
      .filter((c) => c?.type === 'output_text')
      .map((c) => c.text)
      .join('')
      .trim();
    if (!text) throw new Error('empty ark search answer');
    void chainLog(`ok provider=Ark-search ms=${Date.now() - t0} q="${userText.slice(0, 40)}"`);
    pushHistory('user', userText);
    pushHistory('assistant', text);
    return text;
  } catch (e) {
    const c = classifyError(e);
    void chainLog(
      `fail provider=Ark-search kind=${c.kind} status=${c.status ?? '-'} detail=${c.detail}`,
    );
    throw e;
  } finally {
    clearTimeout(timer);
  }
}

async function askWithSearch(userText, dsKey) {
  const q = userText + SEARCH_INSTR;
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 18000);
  const t0 = Date.now();
  try {
    const resp = await fetch('https://api.deepseek.com/anthropic/v1/messages', {
      method: 'POST',
      signal: ctrl.signal,
      headers: {
        'Content-Type': 'application/json',
        'x-api-key': dsKey,
        'anthropic-version': '2023-06-01',
      },
      body: JSON.stringify({
        model: 'deepseek-flash',
        max_tokens: 1024,
        system: sysPrompt(),
        messages: [...history, { role: 'user', content: q }],
        tools: [{ type: 'web_search_20250305', name: 'web_search', max_uses: 2 }],
      }),
    });
    if (!resp.ok) throw await httpErr(resp);
    const data = await resp.json();
    const text = (data?.content ?? [])
      .filter((b) => b?.type === 'text')
      .map((b) => b.text)
      .join('')
      .trim();
    if (!text) throw new Error('empty search answer');
    void chainLog(`ok provider=DeepSeek-search ms=${Date.now() - t0} q="${userText.slice(0, 40)}"`);
    pushHistory('user', userText);
    pushHistory('assistant', text);
    return text;
  } catch (e) {
    const c = classifyError(e);
    void chainLog(
      `fail provider=DeepSeek-search kind=${c.kind} status=${c.status ?? '-'} detail=${c.detail}`,
    );
    throw e;
  } finally {
    clearTimeout(timer);
  }
}

/**
 * @type {import('@mi-gpt/next').MiGPTConfig}
 */

// ===== 媒体直推（M1）：电台直播流 + 播客 RSS =====
// === MEDIA-PURE-BEGIN ===
const MEDIA_QUESTION_RE = /怎么|如何|为什么|什么|哪个|哪里|哪儿|吗|[？?]/;
function classifyMediaPlay(text, programmes) {
  const t = (text ?? '').trim();
  if (!/(放|听|播|打开|播放)/.test(t)) return null;
  if (MEDIA_QUESTION_RE.test(t)) return null;
  let best = null;
  for (const p of programmes ?? []) {
    for (const name of [p.name, ...(p.aliases ?? [])]) {
      if (name && t.includes(name) && (!best || name.length > best.matched.length)) {
        best = { name: p.name, type: p.type, prev: false, matched: name };
      }
    }
  }
  if (!best) return null;
  best.prev = /(上一期|上期|上一集)/.test(t);
  return { name: best.name, type: best.type, prev: best.prev };
}
const MEDIA_LIST_MARKER_RE = /(哪些|什么|有啥|哪几个|列个|列举|清单|列表)/;
function classifyMediaList(text, programmesList) {
  const t = (text ?? '').trim();
  if (!MEDIA_LIST_MARKER_RE.test(t)) return null;
  if (/电视节目|电视剧|微波炉|冰箱|烤箱|洗衣机/.test(t)) return null;
  if (/是什么|介绍一下|讲讲|怎么样/.test(t)) return null;
  if (/(讲了?什么|说了?什么|播了?什么(?!节目)|用什么|需要什么|有什么好看|春晚|晚会)/.test(t)) return null;
  const radio = /(电台|广播|频道)/.test(t);
  const podcast = /播客/.test(t);
  const generic = /(音频|节目)/.test(t);
  if (!radio && !podcast && !generic) return null; // 必须带媒体领域词，防「能放什么菜」类误伤
  for (const p of programmesList ?? []) {
    const names = [p.name, ...(p.aliases ?? [])];
    if (names.some((n) => n && t.includes(n))) return null; // 已点名具体节目 = 内容问答，不是问清单
  }
  if (!radio && !podcast && !/(你能|你可以|音箱|支持|可播|可听|放|播|听)/.test(t)) return null; // 只有泛词时要求能力/指向词
  if (podcast && !radio) return 'podcast';
  if (radio && !podcast) return 'radio';
  return 'all';
}
const MEDIA_ORDINAL_MAP = { 一: 1, 二: 2, 三: 3, 四: 4, 五: 5, 六: 6, 七: 7, 八: 8, 九: 9, 十: 10 };
function matchMediaOrdinal(text) {
  const t = (text ?? '').trim().replace(/[。！!，,\s]+$/g, '');
  if (MEDIA_QUESTION_RE.test(t)) return null;
  const m = t.match(/^(?:请)?(?:就)?(?:播放|打开|放|听|播|选|要|来)?(?:第)?([0-9]{1,2}|[一二三四五六七八九十])(?:个|号|台|套|期|集)?(?:吧|呗|啦)?$/);
  if (!m) return null;
  const n = /^[0-9]+$/.test(m[1]) ? parseInt(m[1], 10) : MEDIA_ORDINAL_MAP[m[1]];
  return n >= 1 && n <= 10 ? n : null;
}
function parseRssEpisodes(xml) {
  const items = String(xml ?? '').match(/<item\b[^>]*>([\s\S]*?)<\/item>/gi) ?? [];
  const out = [];
  for (const it of items) {
    const enc = it.match(/<enclosure\b[^>]*\burl=["']([^"']+)["']/i);
    if (!enc) continue;
    const titleM = it.match(/<title>(?:<!\[CDATA\[)?([\s\S]*?)(?:\]\]>)?<\/title>/i);
    const dateM = it.match(/<pubDate>([^<]+)<\/pubDate>/i);
    out.push({ title: (titleM?.[1] ?? '').trim(), url: enc[1].replace(/&amp;/g, '&'), pubDate: dateM?.[1] ?? '' });
    if (out.length >= 5) break;
  }
  return out;
}
// === MEDIA-PURE-END ===
const MEDIA_ENABLED = true;
const PROGRAMMES_PATH = process.env.MIGPT_PROGRAMMES_PATH || '/app/data/programmes.json';
const PODCAST_CACHE_PATH = process.env.MIGPT_PODCAST_CACHE_PATH || '/app/data/podcast-cache.json';
let programmesList = [];
let programmesMtime = 0;
function loadProgrammesIfChanged() {
  try {
    const st = statSync(PROGRAMMES_PATH);
    if (st.mtimeMs === programmesMtime) return;
    programmesMtime = st.mtimeMs;
    const parsed = JSON.parse(readFileSync(PROGRAMMES_PATH, 'utf8'));
    if (Array.isArray(parsed)) programmesList = parsed;
  } catch { /* 节目表缺失/损坏时保持旧表 */ }
}
let podcastCache = {};
try { podcastCache = JSON.parse(readFileSync(PODCAST_CACHE_PATH, 'utf8')); } catch {}
function savePodcastCache() {
  try {
    const tmp = `${PODCAST_CACHE_PATH}.tmp`;
    writeFileSync(tmp, JSON.stringify(podcastCache, null, 2));
    renameSync(tmp, PODCAST_CACHE_PATH);
  } catch {}
}
let lastMediaCtx = { name: '', type: '', at: 0 };
let lastMediaList = null; // { names: [...], at } 清单播报后的序号选播上下文，90 秒有效
async function probeStream(url) {
  const ctl = new AbortController();
  const tm = setTimeout(() => ctl.abort(), 2000);
  try {
    const r = await fetch(url, { method: 'HEAD', signal: ctl.signal });
    if (r.ok) return true;
    if (![403, 405, 501].includes(r.status)) return false; // 403/405/501 可能是 CDN 不支持 HEAD，回退 GET 探活；404 不回退
  } catch { /* HEAD 不可用时改走 GET 探活 */ } finally { clearTimeout(tm); }
  const ctl2 = new AbortController();
  const tm2 = setTimeout(() => ctl2.abort(), 2000);
  try {
    const r = await fetch(url, { signal: ctl2.signal });
    void r.body?.cancel().catch(() => {});
    return r.ok;
  } catch { return false; } finally { clearTimeout(tm2); }
}
async function resolveFinalUrl(url) {
  const ctl = new AbortController();
  const tm = setTimeout(() => ctl.abort(), 3000);
  try {
    const r = await fetch(url, { method: 'HEAD', redirect: 'follow', signal: ctl.signal });
    void r.body?.cancel().catch(() => {});
    return r.url || url;
  } catch { return url; } finally { clearTimeout(tm); }
}
async function getPodcastEpisodes(p) {
  const c = podcastCache[p.name];
  if (c && Date.now() - c.fetchedAt < 60 * 60 * 1000 && c.episodes?.length) return c.episodes;
  try {
    const ctl = new AbortController();
    const tm = setTimeout(() => ctl.abort(), 4000);
    const r = await fetch(p.rss, { signal: ctl.signal });
    clearTimeout(tm);
    if (!r.ok) throw new Error(`rss HTTP ${r.status}`);
    const xml = await r.text();
    const eps = parseRssEpisodes(xml);
    if (!eps.length) throw new Error('rss no episodes');
    await Promise.all(eps.map(async (ep) => { ep.url = await resolveFinalUrl(ep.url); }));
    podcastCache[p.name] = { fetchedAt: Date.now(), episodes: eps };
    savePodcastCache();
    return eps;
  } catch (e) {
    void chainLog(`podcast fetch failed name=${p.name}: ${e?.message ?? e}`);
    return c?.episodes ?? [];
  }
}
async function playMedia(engine, hit) {
  const p = programmesList.find((x) => x.name === hit.name);
  if (!p) return;
  await engine.speaker.abortXiaoAI().catch(() => {});
  if (p.type === 'radio') {
    for (const u of [p.url, p.backupUrl].filter(Boolean)) {
      if (await probeStream(u)) {
        await engine.speaker.play({ url: u }).catch(() => {});
        lastMediaList = null;
        lastMediaCtx = { name: p.name, type: p.type, at: Date.now() };
        void chainLog(`media radio playing name=${p.name} url=${u}`);
        return;
      }
      void chainLog(`media radio probe failed name=${p.name} url=${u}`);
    }
  } else {
    const eps = await getPodcastEpisodes(p);
    const ep = eps[hit.prev ? 1 : 0] ?? eps[0];
    if (ep) {
      await engine.speaker.play({ url: ep.url }).catch(() => {});
      lastMediaList = null;
      lastMediaCtx = { name: p.name, type: p.type, at: Date.now() };
      void chainLog(`media podcast playing name=${p.name} title="${(ep.title ?? '').slice(0, 40)}"`);
      return;
    }
  }
  await speak(engine, `${p.name}暂时放不了，我记下了。`);
  void chainLog(`media play failed name=${p.name}`);
}
const MEDIA_LIST_SPEAK_CAP = 8;
async function speakMediaList(engine, scope) {
  const radios = programmesList.filter((p) => p.type === 'radio');
  const podcasts = programmesList.filter((p) => p.type === 'podcast');
  const fmt = (arr) => arr.map((p, i) => `${i + 1}，${p.name}`).join('；');
  let listed;
  let reply;
  const more = radios.length > MEDIA_LIST_SPEAK_CAP
    ? `还有 ${radios.length - MEDIA_LIST_SPEAK_CAP} 个电台没念，完整节目单可以在手机留言板里看；`
    : '';
  if (scope === 'podcast') {
    listed = podcasts;
    reply = `能听的播客有 ${podcasts.length} 个：${fmt(podcasts)}。想听哪个，说名字或者第几个都行。`;
  } else if (scope === 'radio') {
    listed = radios.slice(0, MEDIA_LIST_SPEAK_CAP);
    reply = `能放的电台有 ${radios.length} 个：${fmt(listed)}。${more}想听哪个，说名字或者第几个都行。`;
  } else {
    listed = radios.slice(0, MEDIA_LIST_SPEAK_CAP);
    reply = `能放的电台有 ${radios.length} 个：${fmt(listed)}。${more}另外还有 ${podcasts.length} 个播客，想听可以问我有哪些播客；想听哪个电台，说名字或者第几个都行。`;
  }
  lastMediaList = { names: listed.map((p) => p.name), at: Date.now() };
  await speakNoteReply(engine, reply, true);
  void chainLog(`media list spoken scope=${scope} n=${listed.length}`);
}

// 仅测试环境（wiring harness）使用的状态重置钩子，生产不挂载
if (process.env.MIGPT_TEST) {
  globalThis.__migptTestReset = () => {
    history.length = 0;
    clearPending();
    followUpArmedUntil = 0;
    chainTurns = 0;
    lastInjected = { notes: [], at: 0 };
    lastMediaCtx = { name: '', type: '', at: 0 };
    lastMediaList = null;
    lastTurnAt = 0;
    lastAnswerText = '';
    lastAnswerAt = 0;
    lastRelayCtx = null;
    if (wakeTimer) { clearTimeout(wakeTimer); wakeTimer = null; }
  };
}

export default {
  debug: false, // 已稳定：关闭（开启时每次启动会把完整配置打进日志）

  speaker: {
    did: '小爱音箱Pro',
    userId: 'YOUR-XIAOMI-USER-ID',
    password: '',
    passToken: PASSTOKEN,
    heartbeat: 500,
  },

  // 引擎自带 askAI 本方案不用（onMessage 里走自研双线链），这里只放第一条线路占位以满足引擎初始化
  openai: {
    enableProxy: false,
    baseURL: 'https://token.sensenova.cn/v1',
    apiKey: SN_KEY,
    model: 'sensenova-6.8-flash-lite',
    webSearch: { enabled: false },
    extra: { requestOptions: { timeout: 60000 } },
  },

  prompt: { system: SYSTEM_PROMPT },
  context: { historyMaxLength: 10 },
  stream: { maxReplyLength: 100 },
  callAIKeywords: [''],

  async onMessage(engine, msg) {
    if (!engine.config.callAIKeywords?.some((keyword) => msg.text.startsWith(keyword))) {
      return;
    }
    stashedEngine = engine;

    if (wakeTimer) {
      clearTimeout(wakeTimer);
      wakeTimer = null;
    }
    const xiaoAIAnswer =
      typeof msg.metadata?.xiaoAIAnswer === 'string' ? msg.metadata.xiaoAIAnswer.trim() : '';
    // 上下文空闲过期（10 分钟）与「清空记忆」口令拦截
    const now = Date.now();
    if (lastTurnAt && now - lastTurnAt > 10 * 60 * 1000 && history.length) {
      history.length = 0;
      void chainLog('history expired (idle >10min)');
    }
    lastTurnAt = now;
    if (/(清空记忆|清除记忆|忘记之前|忘记上面)/.test(msg.text)) {
      history.length = 0;
      followUpArmedUntil = 0;
      clearPending();
      chainTurns = 0;
      await engine.speaker.abortXiaoAI().catch(() => {});
      await speak(engine, '好的，已经清空了');
      void chainLog(`history cleared by command q="${msg.text.slice(0, 40)}"`);
      return { handled: true };
    }
    // 「有没有没播的留言」查询：现查传声筒待播队列再回答
    if (classifyPendingQuery(msg.text)) {
      followUpArmedUntil = 0;
      clearPending();
      await engine.speaker.abortXiaoAI().catch(() => {});
      let items = null;
      try {
        const ctl = new AbortController();
        const tm = setTimeout(() => ctl.abort(), 3000);
        const r = await fetch(`${RELAY_BASE}/q/${RELAY_SECRET}/pending-list`, { signal: ctl.signal });
        clearTimeout(tm);
        if (r.ok) items = (await r.json())?.items ?? null;
      } catch {}
      if (!items) {
        await speak(engine, '我这会儿查不到留言队列，稍后再问我。');
        void chainLog('pending-query: relay unreachable');
      } else if (!items.length) {
        await speak(engine, '没有待播的留言，都播完了。');
        void chainLog('pending-query: empty');
      } else {
        const dFmt = new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit' });
        const tFmt = new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', hour: '2-digit', minute: '2-digit', hour12: false });
        const dayWord = ts => {
          const d = dFmt.format(new Date(ts * 1000));
          if (d === dFmt.format(new Date())) return '今天';
          if (d === dFmt.format(new Date(Date.now() + 86400000))) return '明天';
          return d;
        };
        const parts = [`有${items.length}条还没播。`];
        items.slice(0, 3).forEach((it, i) => {
          const when = it.deliverAt ? `约了${dayWord(it.deliverAt)}${tFmt.format(new Date(it.deliverAt * 1000))}` : (it.state === 'held' ? '在排队等播' : '马上就播');
          parts.push(`第${i + 1}条，${it.fromName}的，${when}，内容是：${String(it.text).slice(0, 40)}`);
        });
        if (items.length > 3) parts.push(`还有${items.length - 3}条，可以在留言页上看。`);
        await speak(engine, parts.join(''));
        void chainLog(`pending-query: n=${items.length}`);
      }
      return { handled: true };
    }
    // 「给某人发微信」明示口令：把一句话（或刚才的回答）推给指定联系人
    const sendTo = classifySendTo(msg.text);
    const sendToSelfBare = sendTo && (sendTo.to === '我' || sendTo.to === '自己') && (!sendTo.text || SEND_WX_REF_RE.test(sendTo.text));
    if (sendTo && !sendToSelfBare) {
      const keys = loadChanKeys();
      const isSelf = sendTo.to === '我' || sendTo.to === '自己';
      const resolved = isSelf ? null : (keys[sendTo.to] ? sendTo.to : Object.keys(keys).find(k => sendTo.to.startsWith(k) || k.startsWith(sendTo.to)));
      followUpArmedUntil = 0;
      clearPending();
      await engine.speaker.abortXiaoAI().catch(() => {});
      if (!isSelf && !resolved) {
        await speak(engine, `我这儿还没有${sendTo.to}的微信，暂时发不了。`);
        void chainLog(`send-to: unknown contact name=${sendTo.to}`);
      } else if (!sendTo.text) {
        await speak(engine, `你把内容连着一起说，比如：给${isSelf ? '我' : sendTo.to}发微信，晚上早点回来。`);
        void chainLog(`send-to: empty content to=${sendTo.to}`);
      } else {
        let body = sendTo.text;
        if (SEND_WX_REF_RE.test(body)) {
          body = (lastAnswerText && Date.now() - lastAnswerAt <= 30 * 60 * 1000) ? lastAnswerText : null;
        }
        if (!body) {
          await speak(engine, '刚才没有可以发的内容，你先问我点什么吧。');
          void chainLog('send-to: no recent answer for ref text');
        } else {
          const ok = await pushWx(isSelf ? null : resolved, '💌 客厅留言', body);
          await speak(engine, ok ? `已经给${isSelf ? '你' : resolved}发过去了。` : '发送失败了，稍后再试。');
          void chainLog(`send-to ${ok ? 'ok' : 'fail'} to=${isSelf ? 'self' : resolved} len=${body.length}`);
        }
      }
      return { handled: true };
    }
    // 「发微信」明示口令（方案 §3.5）：把上一条大模型回答推给用户本人
    if (classifySendWx(msg.text)) {
      followUpArmedUntil = 0;
      clearPending();
      await engine.speaker.abortXiaoAI().catch(() => {});
      if (!lastAnswerText || Date.now() - lastAnswerAt > 30 * 60 * 1000) {
        await speak(engine, '刚才没有可以发的内容，你先问我点什么吧。');
        void chainLog('send-wx: no recent answer');
      } else if (!selfChanKey()) {
        await speak(engine, '微信推送还没配好，稍后再试。');
        void chainLog('send-wx: no wecom user configured');
      } else {
        const ok = await pushWx(null, '✨ 小爱回答', `────────\n${lastAnswerText}`);
        await speak(engine, ok ? '已经发到你的微信了。' : '发送失败了，稍后再试。');
        void chainLog(`send-wx ${ok ? 'ok' : 'fail'} len=${lastAnswerText.length}`);
      }
      return { handled: true };
    }
    // 传声筒回复窗口（方案 §4）：RELAY_REPLY 态下的一句话默认就是回信
    if (pendingState === 'RELAY_REPLY' && pendingCtx) {
      const ctx = pendingCtx;
      if (!(ctx.windowUntil && now <= ctx.windowUntil)) {
        clearPending(); // 窗口已过，落回普通路由（显式口令 5 分钟内仍可用）
      } else if (RELAY_STOP_RE.test(msg.text.trim())) {
        clearPending();
        if (ctx.id) void reportNoReplyToPage(ctx);
        await engine.speaker.abortXiaoAI().catch(() => {});
        void chainLog(`relay reply cancelled by stop word from=${ctx.fromName}`);
        return { handled: true };
      } else if (FORCE_RE.test(msg.text) || (LOCAL_SKILL_RE.test(msg.text) && !QUESTION_WORD_RE.test(msg.text) && !/(已经|没关|没开|关着|开着)/.test(msg.text))) {
        clearPending(); // 明确的新问题/设备指令：退出回复态，走正常路由
        if (ctx.id) void reportNoReplyToPage(ctx);
        void chainLog('relay reply exited to normal routing');
      } else {
        clearPending();
        await engine.speaker.abortXiaoAI().catch(() => {});
        const [okPage, okWx] = await Promise.all([
          ctx.id ? reportReplyToPage(ctx, msg.text) : Promise.resolve(false),
          pushWx(ctx.fromName, '💬 客厅回话', msg.text),
        ]);
        const ok = okPage || okWx;
        await speak(engine, ok ? '已经回过去了。' : '发送失败了，稍后再试。');
        void chainLog(`relay reply page=${okPage} wx=${okWx} to=${ctx.fromName} len=${msg.text.length}`);
        return { handled: true };
      }
    }
    // 传声筒显式回复口令（回复窗口过后 5 分钟内可用）
    const relayCmd = msg.text.match(RELAY_CMD_RE);
    if (relayCmd && lastRelayCtx && now - lastRelayCtx.at < 5 * 60 * 1000) {
      followUpArmedUntil = 0;
      clearPending();
      await engine.speaker.abortXiaoAI().catch(() => {});
      const replyText = relayCmd[1].trim();
      const [okPage, okWx] = await Promise.all([
        lastRelayCtx.id ? reportReplyToPage(lastRelayCtx, replyText) : Promise.resolve(false),
        pushWx(lastRelayCtx.fromName, '💬 客厅回话', replyText),
      ]);
      const ok = okPage || okWx;
      await speak(engine, ok ? '已经回过去了。' : '发送失败了，稍后再试。');
      void chainLog(`relay reply-explicit page=${okPage} wx=${okWx} to=${lastRelayCtx.fromName}`);
      return { handled: true };
    }
    // 记忆本消歧/两步写入进行中：下一句先交给记忆本消费（须在追问收尾判定之前，
    // 否则「一/二」这类短答会被当作收尾吞掉，永远进不到消歧逻辑）
    if (pendingState === 'NOTE_DISAMBIG') {
      if (await handleNoteIntent(engine, msg)) {
        return { handled: true };
      }
    }
    // 免唤醒追问认定：上一轮大模型回答后已自动唤醒，窗口内到达的算连续对话
    const isFollowUp = followUpArmedUntil > 0 && now <= followUpArmedUntil;
    followUpArmedUntil = 0; // 窗口一次性消费；回答后若再唤醒会重新布防
    if (pendingState === 'FOLLOWUP') clearPending();
    if (isFollowUp) {
      chainTurns += 1;
      const trimmed0 = msg.text.trim();
      const { cls, restText } = classifyClosing(msg.text);
      if (cls === 'polite') {
        // 礼貌收尾：不中止、不接管，让原生那句（不客气/好的/再见）自然播完；不再唤醒，链结束。
        // 原生若回的是失败话术或动作播报则退回静默中止，避免念出不合时宜的内容。
        chainTurns = 0;
        const nativeOk = xiaoAIAnswer && !isXiaoAIAnswerFailure(xiaoAIAnswer) && !isActionAnnouncement(xiaoAIAnswer);
        if (nativeOk) {
          void chainLog(`follow-up closed with native sign-off q="${msg.text.slice(0, 40)}"`);
          return { handled: true }; // 与全文件一致：已处理（未调 abortXiaoAI，原生那句会自然播完）
        }
        await engine.speaker.abortXiaoAI().catch(() => {});
        void chainLog(`follow-up closed silently (native unusable) q="${msg.text.slice(0, 40)}"`);
        return { handled: true };
      }
      if (cls === 'command') {
        await engine.speaker.abortXiaoAI().catch(() => {});
        chainTurns = 0;
        void chainLog(`follow-up closed silently q="${msg.text.slice(0, 40)}"`);
        return { handled: true };
      }
      if (restText !== trimmed0) {
        msg.text = restText;
        void chainLog(`closing prefix stripped -> "${msg.text.slice(0, 40)}"`);
      }
    } else {
      chainTurns = 1;
    }
    // 家庭记忆本（L1）：命中即接管，原生备忘不参与（不可见、不可管理，我方为准）
    if (await handleNoteIntent(engine, msg)) {
      lastMediaList = null;
      return { handled: true };
    }
    // 媒体直推（M1）：命中已登记节目才接管，表外一律放行后续路由（技能守卫/原生）
    if (MEDIA_ENABLED) {
      loadProgrammesIfChanged();
      // 清单问答：按已对接名单确定性播报，布防追问窗等用户报名字/序号
      const listScope = classifyMediaList(msg.text, programmesList);
      if (listScope) {
        followUpArmedUntil = 0;
        clearPending();
        chainTurns = 0;
        await speakMediaList(engine, listScope);
        return { handled: true };
      }
      // 序号选播：清单播报后 90 秒内、整句锚定才认（记忆本消歧 pendingState 优先，不会走到这）
      if (lastMediaList && Date.now() - lastMediaList.at < 90 * 1000) {
        const ord = matchMediaOrdinal(msg.text);
        if (ord && lastMediaList.names[ord - 1]) {
          followUpArmedUntil = 0;
          clearPending();
          chainTurns = 0;
          await playMedia(engine, { name: lastMediaList.names[ord - 1] });
          return { handled: true };
        }
      }
      let mediaHit = classifyMediaPlay(msg.text, programmesList);
      if (!mediaHit && /(?:放|听|播)(?:上一期|上期|上一集)/.test(msg.text) && !MEDIA_QUESTION_RE.test(msg.text)
          && lastMediaCtx.type === 'podcast' && Date.now() - lastMediaCtx.at < 10 * 60 * 1000) {
        mediaHit = { name: lastMediaCtx.name, type: 'podcast', prev: true }; // 裸口令：续上刚播的播客
      }
      if (mediaHit) {
        followUpArmedUntil = 0;
        clearPending();
        chainTurns = 0;
        await playMedia(engine, mediaHit);
        return { handled: true };
      }
    }
    // 强制触发收窄为询问型开头；本地技能守卫：原生办得了的设备/服务指令不抢
    const forceAI = FORCE_RE.test(msg.text);
    const isSkill = !QUESTION_WORD_RE.test(msg.text) && LOCAL_SKILL_RE.test(msg.text);
    if (!forceAI && isSkill && !(xiaoAIAnswer && isXiaoAIAnswerFailure(xiaoAIAnswer))) {
      console.log(`🔈 本地技能放行原生：${msg.text.slice(0, 40)}`);
      return { handled: true };
    }
    if (!forceAI && xiaoAIAnswer && isXiaoAIAnswerFailure(xiaoAIAnswer) && isSkill) {
      console.log(`🔈 本地技能原生失败，不转大模型：${msg.text.slice(0, 40)}`);
      return { handled: true };
    }
    if (!forceAI && !isFollowUp && xiaoAIAnswer && !isXiaoAIAnswerFailure(xiaoAIAnswer)) {
      console.log(`🔈 保留小爱原生回答：${xiaoAIAnswer}`);
      // 原生保留轮也入历史（短答且非动作播报时），免唤醒追问能接上原生刚说的内容
      if (!isActionAnnouncement(xiaoAIAnswer) && xiaoAIAnswer.length <= 120) {
        pushHistory('user', msg.text);
        pushHistory('assistant', xiaoAIAnswer);
      }
      return { handled: true };
    }
    if (xiaoAIAnswer) {
      console.log(forceAI ? `👉 询问型开头强制走 LLM（原生回答：${xiaoAIAnswer}）` : `🤖 小爱无法回答，切换外接 LLM：${xiaoAIAnswer}`);
    }

    const stopped = await engine.speaker.abortXiaoAI();
    if (!stopped) {
      console.warn('⚠️ 未能确认已停止小爱原生播报，继续切换外接 LLM');
    }

    let text = '';
    let comfortPromise = null;
    const useSearch = TIME_SENSITIVE.test(msg.text);
    if (useSearch && !isFollowUp) lastInjected = { notes: [], at: 0 }; // 搜索链新话题同样清保底
    if (useSearch) {
      void speak(engine, '我查一下', 800); // 不等播完，搜索请求并行发出，省约 250ms
      // 搜索超过 6.5 秒还没结果，补一句安抚（正文播报前会等它发完，避免抢播）
      const comfortTimer = setTimeout(() => {
        comfortPromise = speak(engine, '还在查，马上好', 1000);
        void chainLog(`search comfort notice played q="${msg.text.slice(0, 40)}"`);
      }, 6500);
      try {
        text = await askWithArkSearch(msg.text);
      } catch {
        void chainLog('ark search failed, trying DeepSeek search');
        try {
          text = await askWithSearch(msg.text, DS_OFFICIAL_KEY);
        } catch {
          void chainLog(`search ALL-FAILED q="${msg.text.slice(0, 40)}"`);
          if (Date.now() - lastSearchFailPushAt > 3600_000) {
            lastSearchFailPushAt = Date.now();
            searchFailOutstanding = true;
            void pushWx(null, '⚠️ 告警 · 搜索链全挂', `联网搜索两条线路均失败，当前查不了最新消息。\n\n▸ 问题：${msg.text.slice(0, 60)}\n▸ 时间：${bjTimeShort()}`);
          }
        }
      } finally {
        clearTimeout(comfortTimer);
      }
      if (!text) {
        // 方案 B：双线搜索都失败就明说查不到，不落回对话链凭记忆编时效内容
        if (comfortPromise) await comfortPromise;
        await speak(engine, SEARCH_FAIL_NOTICE);
        return { handled: true };
      }
    }
    if (!text) {
      // 慢响应占位：链超过 SLOW_NOTICE_MS 还没出结果，先播一句（搜索路径已有「我查一下」，不重复）
      let slowTimer = null;
      if (!useSearch) {
        slowTimer = setTimeout(() => {
          void speak(engine, '正在思考中', 950);
          void chainLog(`slow notice played q="${msg.text.slice(0, 40)}"`);
        }, SLOW_NOTICE_MS);
      }
      try {
        text = await askChain(msg.text, isFollowUp);
      } catch (e) {
        const c = e?.failureClass ?? classifyError(e);
        void chainLog(
          `ALL-FAILED kind=${c.kind} status=${c.status ?? '-'} detail=${c.detail} q="${msg.text.slice(0, 40)}"`,
        );
        if (Date.now() - lastChatFailPushAt > 3600_000) {
          lastChatFailPushAt = Date.now();
          chatFailOutstanding = true;
          void pushWx(null, '⚠️ 告警 · 对话链全挂', `对话备用线路均失败，当前无法回答问题。\n\n▸ 原因：${c.kind}（${c.detail}）\n▸ 问题：${msg.text.slice(0, 60)}\n▸ 时间：${bjTimeShort()}`);
        }
        // 失败兜底分情况：有可用的原生回答就静默回放（无缝）；没有就播一句提示收尾
        if (xiaoAIAnswer && !isXiaoAIAnswerFailure(xiaoAIAnswer) && !isActionAnnouncement(xiaoAIAnswer)) {
          void chainLog('fallback=native-replay-silent');
          await speakSmart(engine, xiaoAIAnswer);
        } else {
          void chainLog('fallback=notice-only');
          await speak(engine, FAILURE_NOTICE);
        }
        return { handled: true };
      } finally {
        if (slowTimer) clearTimeout(slowTimer);
      }
    }

    if (text) {
      if (useSearch && searchFailOutstanding) {
        searchFailOutstanding = false;
        lastSearchFailPushAt = 0;
        void pushWx(null, '✅ 已恢复 · 搜索链路正常', `联网搜索已恢复可用。\n\n▸ 时间：${bjTimeShort()}`);
        void chainLog('ALL-FAILED kind=search recovered, recovery push sent');
      } else if (!useSearch && chatFailOutstanding) {
        chatFailOutstanding = false;
        lastChatFailPushAt = 0;
        void pushWx(null, '✅ 已恢复 · 对话链路正常', `对话链路已恢复，可正常问答。\n\n▸ 时间：${bjTimeShort()}`);
        void chainLog('ALL-FAILED kind=chat recovered, recovery push sent');
      }
      console.log(`🔊 ${text}`);
      if (text.length >= 15) { lastAnswerText = text; lastAnswerAt = Date.now(); } // 短应答不覆盖上一条实质回答，防「发微信」发错内容
      if (comfortPromise) await comfortPromise;
      // 6 轮软顶：最后一轮附一句收尾提示，之后不再自动唤醒
      const hitCap = chainTurns >= 6;
      const spokenText = hitCap ? `${text}先聊到这儿，想继续喊我一声就行。` : text;
      const speakT0 = Date.now();
      await speakSmart(engine, spokenText);
      if (hitCap) {
        chainTurns = 0;
        void chainLog('auto-wake chain reached 6 turns, stopped');
      } else {
        // 回答播完后自动唤醒：按估算时长补齐等待（play 若阻塞到播完则只剩缓冲）
        let remain;
        if (lastPlayInfo && lastPlayInfo.durationMs > 0) {
          remain = Math.max(600, lastPlayInfo.at + lastPlayInfo.durationMs + 1200 - Date.now());
          void chainLog(`wake timing by real audio duration ${lastPlayInfo.durationMs}ms`);
        } else {
          remain = Math.max(600, estimateSpeechMs(spokenText) - (Date.now() - speakT0) + 500);
        }
        lastPlayInfo = null;
        // 提前布防：窗口从唤醒真正发出后起算 15 秒；若用户在此之前已开口（如用唤醒词），
        // 新消息到达时 onMessage 开头会取消这个待发定时器，不会事后多亮一次灯。
        followUpArmedUntil = Date.now() + remain + 15000;
        setPending('FOLLOWUP', null);
        wakeTimer = setTimeout(() => {
          wakeTimer = null;
          engine.MiOT.doAction(5, 3)
            .then((ok) => {
              if (ok) {
                void chainLog(`wake fired, follow-up window 15s (turn ${chainTurns})`);
              } else {
                followUpArmedUntil = 0;
                if (pendingState === 'FOLLOWUP') clearPending();
                chainTurns = 0;
                void chainLog('wake-failed: doAction returned false, window disarmed');
              }
            })
            .catch(() => {
              followUpArmedUntil = 0;
              if (pendingState === 'FOLLOWUP') clearPending();
              void chainLog('wake-failed: doAction threw, window disarmed');
            });
        }, remain);
      }
      // 播放方式 2（方式 1 不响时改用这行，注释掉上面一行）：
      // await engine.MiOT.doAction(5, 1, text);
    }

    return { handled: true };
  },
};
