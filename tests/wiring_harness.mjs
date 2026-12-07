// wiring_harness.mjs — 接线级回归：在 migpt 容器内以 mock fetch + mockEngine
// import 真实 /app/config.js，驱动 onMessage 跑跨轮状态迁移用例。
// 运行：docker exec -e MIGPT_TEST=1 migpt node /app/wiring_harness.mjs
// 与生产进程完全隔离（独立 node 进程、fetch 全 mock）；唯一共享文件是
// notes.json（开跑前快照、结束恢复）与 chain.log（追加测试行）。
import fs from 'node:fs';

const calls = { play: [], abort: 0, doAction: [], setProp: [] };
const spoken = []; // 一切真正出声的文本（原生 {text} 播放 + 晓晓合成入参），按时间序
const llmBodies = [];
const reports = [];
const sends = [];
const acks = [];
let relayItem = null;
let llmDown = false;

const JSON_RESP = (obj, status = 200) =>
  new Response(JSON.stringify(obj), { status, headers: { 'Content-Type': 'application/json' } });

globalThis.fetch = async (url, opts = {}) => {
  const u = String(url);
  const body = opts.body ? String(opts.body) : '';
  if (u.includes('ark.cn-beijing.volces.com/api/v3/responses')) {
    llmBodies.push(body);
    return JSON_RESP({ output: [{ content: [{ type: 'output_text', text: '模拟搜索回答。' }] }] });
  }
  if (u.includes('token.sensenova.cn') || u.includes('ark.cn-beijing.volces.com') || u.includes('api.deepseek.com')) {
    llmBodies.push(body);
    if (llmDown) return JSON_RESP({ error: { message: 'mock outage' } }, 500);
    if (u.includes('api.deepseek.com')) return JSON_RESP({ content: [{ type: 'text', text: '模拟官方搜索回答。' }] });
    return JSON_RESP({ choices: [{ message: { content: '这是模拟的大模型回答。' } }] });
  }
  if (u.includes('qyapi.weixin.qq.com/cgi-bin/gettoken')) return JSON_RESP({ errcode: 0, access_token: 'mock-token', expires_in: 7200 });
  if (u.includes('qyapi.weixin.qq.com/cgi-bin/message/send')) { sends.push(body); return JSON_RESP({ errcode: 0, errmsg: 'ok' }); }
  if (u.includes(':8091')) { try { spoken.push(JSON.parse(body).text); } catch {} return JSON_RESP({ url: '/f/mock.mp3', ms: 5, durationMs: 800 }); }
  if (u.includes('podcast.test/feed')) {
    return { ok: true, status: 200, url: u, json: async () => ({}), text: async () => '<rss><channel><item><title>最新一集</title><pubDate>Fri, 05 Dec 2026 08:00:00 GMT</pubDate><enclosure url="https://podcast.test/ep1.m4a" type="audio/mp4"/></item><item><title>上一集</title><pubDate>Thu, 04 Dec 2026 08:00:00 GMT</pubDate><enclosure url="https://podcast.test/ep2.m4a" type="audio/mp4"/></item></channel></rss>' };
  }
  if (u.includes(':8092')) {
    if (u.includes('/report-reply')) { reports.push({ kind: 'reply', body }); return JSON_RESP({ ok: true }); }
    if (u.includes('/report-noreply')) { reports.push({ kind: 'noreply', body }); return JSON_RESP({ ok: true }); }
    if (u.includes('/ack')) { acks.push(body); return JSON_RESP({ ok: true }); }
    if (u.includes('/pending-list')) return JSON_RESP({ ok: true, items: [], history: [] });
    if (u.includes('/pending')) {
      if (u.includes('ready=1') && relayItem) { const it = relayItem; relayItem = null; return JSON_RESP({ item: it, notices: [] }); }
      return JSON_RESP({ item: null, notices: [] });
    }
    return JSON_RESP({ ok: true });
  }
  return JSON_RESP({});
};

const engine = {
  config: { callAIKeywords: [''] },
  speaker: {
    play: async (arg) => { calls.play.push(arg); if (arg && arg.text) spoken.push(arg.text); },
    abortXiaoAI: async () => { calls.abort += 1; return true; },
  },
  MiOT: {
    doAction: async (siid, aiid) => { calls.doAction.push([siid, aiid]); return true; },
    getProperty: async () => 30,
    setProperty: async (siid, piid, v) => { calls.setProp.push([siid, piid, v]); return true; },
  },
};
const msg = (text, xiaoAIAnswer = '') => ({ text, metadata: { xiaoAIAnswer } });
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function waitFor(cond, timeoutMs, label) {
  const t0 = Date.now();
  while (Date.now() - t0 < timeoutMs) { if (cond()) return true; await sleep(300); }
  throw new Error('waitFor timeout: ' + label);
}

let pass = 0, fail = 0;
function check(name, cond) {
  if (cond) { pass++; console.log('ok -', name); }
  else { fail++; console.log('FAIL -', name); }
}
const playTexts = () => spoken.join('\n');
const spokenSince = (i) => spoken.slice(i).join('\n');
const llmCount = () => llmBodies.length;

// ---- 测试隔离（QB5）：全部状态文件指向 /tmp 临时目录，不碰生产 notes/programmes/chain.log ----
const TEST_DIR = '/tmp/wiring-test';
fs.mkdirSync(TEST_DIR, { recursive: true });
process.env.MIGPT_NOTES_PATH = `${TEST_DIR}/notes.json`;
process.env.MIGPT_PROGRAMMES_PATH = `${TEST_DIR}/programmes.json`;
process.env.MIGPT_PODCAST_CACHE_PATH = `${TEST_DIR}/podcast-cache.json`;
process.env.MIGPT_CHAIN_LOG = `${TEST_DIR}/chain.log`;
for (const f of ['notes.json', 'programmes.json', 'podcast-cache.json', 'chain.log']) {
  try { fs.unlinkSync(`${TEST_DIR}/${f}`); } catch {}
}
const NOTES_PATH = process.env.MIGPT_NOTES_PATH;

const watchdog = setTimeout(() => { console.log(`== TIMEOUT ${pass} passed, ${fail} failed`); process.exit(2); }, 240000);

try {
  const cfg = (await import('/app/config.js')).default;
  const say = (t, a) => cfg.onMessage(engine, msg(t, a));

  // 用例 1：技能守卫——设备指令保留原生，不进大模型
  let n0 = llmCount();
  await say('把客厅的灯关了', '好的，灯关了');
  check('skill guard keeps native, no LLM call', llmCount() === n0);

  // 用例 2：请问强制走大模型，回答后自动开麦（追问窗布防）
  n0 = llmCount();
  const plays0 = calls.play.length;
  await say('请问量子纠缠是什么', '');
  check('forced question reaches LLM', llmCount() > n0);
  check('LLM answer spoken via play(url)', calls.play.slice(plays0).some((p) => p.url));
  const da0 = calls.doAction.length;
  await waitFor(() => calls.doAction.length > da0, 15000, 'follow-up wake doAction');

  // 用例 3：追问窗内礼貌收尾——原生致谢自然播完，不中止、不进大模型
  n0 = llmCount();
  const ab0 = calls.abort;
  await say('好的谢谢', '不客气');
  check('polite closing: no LLM call', llmCount() === n0);
  check('polite closing: native not aborted', calls.abort === ab0);

  globalThis.__migptTestReset?.();
  // 用例 4：记忆本两条同主题 → 消歧 → 选「第一个」→ 消歧后无 followUp 残留
  await say('记一下，护照放在书房抽屉里');
  check('note write 1 confirmed', playTexts().includes('记好了'));
  await say('记一下，护照的复印件放在卧室柜子里');
  const playsBeforeQ = spoken.length;
  await say('护照放哪了', '');
  const qText = spokenSince(playsBeforeQ);
  check('disambiguation question lists both', qText.includes('书房') && qText.includes('卧室'));
  const playsBeforeSel = spoken.length;
  await say('第一个');
  const selText = spokenSince(playsBeforeSel);
  check('selection reads first note', selText.includes('书房抽屉'));
  n0 = llmCount();
  await say('现在几点', '现在是晚上八点');
  check('no followUp residue after disambiguation', llmCount() === n0);

  // 用例 5：两步写入敏感内容——显式拒记、绝不进大模型、不落盘
  await say('记一下');
  check('two-step write prompts for content', playTexts().includes('要记什么'));
  n0 = llmCount();
  const playsBeforeS = spoken.length;
  await say('我的银行卡密码是123456');
  const sText = spokenSince(playsBeforeS);
  check('sensitive two-step refused aloud', sText.includes('敏感信息'));
  check('sensitive content never sent to LLM', !llmBodies.slice(n0).some((b) => b.includes('123456')));
  const disk = fs.existsSync(NOTES_PATH) ? fs.readFileSync(NOTES_PATH, 'utf8') : '';
  check('sensitive content not persisted', !disk.includes('123456'));

  globalThis.__migptTestReset?.();
  // 用例 8：记忆本注入——事实类问题走聊天链时备忘进 system prompt，搜索链不带（待办 A）
  await say('记一下，空调滤网12月1号洗过');
  n0 = llmCount();
  await say('上次洗滤网是什么时候', '');
  check('fact question injects note into chat prompt', llmBodies.slice(n0).some((b) => b.includes('空调滤网12月1号洗过')));
  n0 = llmCount();
  await say('今天有什么新闻', '');
  check('search chain carries no notes', llmCount() > n0 && !llmBodies.slice(n0).some((b) => b.includes('空调滤网')));

  // 用例 9：媒体直推——登记节目接管播流，歌曲请求不误伤（待办 B）
  globalThis.__migptTestReset?.();
  fs.writeFileSync(process.env.MIGPT_PROGRAMMES_PATH, JSON.stringify([{ name: '中国之声', aliases: [], type: 'radio', url: 'https://media.test/zgzs.m3u8', backupUrl: 'https://media.test/zgzs-bak.m3u8' }]));
  n0 = llmCount();
  const playsBeforeM = calls.play.length;
  await say('放中国之声', '');
  check('media hit plays stream url', calls.play.slice(playsBeforeM).some((p) => p.url === 'https://media.test/zgzs.m3u8'));
  check('media hit bypasses LLM', llmCount() === n0);
  const playsBeforeS2 = calls.play.length;
  await say('放一首周杰伦的歌', '好的，这就为你播放');
  check('song request not hijacked', !calls.play.slice(playsBeforeS2).some((p) => String(p.url || '').includes('media.test')));

  // 用例 10：播客点播 + 裸「上一期」兜底（round-4 补丁 3）
  globalThis.__migptTestReset?.();
  fs.writeFileSync(process.env.MIGPT_PROGRAMMES_PATH, JSON.stringify([{ name: '测试播客', aliases: [], type: 'podcast', rss: 'https://podcast.test/feed.xml' }]));
  const playsB10 = calls.play.length;
  await say('听测试播客', '');
  check('podcast plays latest episode', calls.play.slice(playsB10).some((p) => p.url === 'https://podcast.test/ep1.m4a'));
  const playsB11 = calls.play.length;
  await say('放上一期', '');
  check('bare prev plays second episode', calls.play.slice(playsB11).some((p) => p.url === 'https://podcast.test/ep2.m4a'));
  const playsB12 = calls.play.length;
  const n10 = llmCount();
  await say('上一期讲了什么', '');
  check('prev-episode question not hijacked', !calls.play.slice(playsB12).some((p) => String(p.url || '').includes('podcast.test')) && llmCount() > n10);

  // 用例 11：清单问答 → 序号选播（动作 1）
  globalThis.__migptTestReset?.();
  fs.writeFileSync(process.env.MIGPT_PROGRAMMES_PATH, JSON.stringify([
    { name: '中国之声', aliases: [], type: 'radio', url: 'https://media.test/zgzs.m3u8', backupUrl: '' },
    { name: '经济之声', aliases: [], type: 'radio', url: 'https://media.test/jjzs.m3u8', backupUrl: '' },
    { name: '随机波动', aliases: [], type: 'podcast', rss: 'https://podcast.test/feed.xml' },
  ]));
  const sp11 = spoken.length;
  await say('有哪些电台', '');
  const listText = spokenSince(sp11);
  check('list answer names onboarded radios', listText.includes('中国之声') && listText.includes('经济之声'));
  const playsB11b = calls.play.length;
  await say('第二个', '');
  check('ordinal pick plays second radio', calls.play.slice(playsB11b).some((p) => p.url === 'https://media.test/jjzs.m3u8'));

  // 用例 12：全挂告警按链独立 + 恢复清防抖（v10 1.2）——全挂→告警，成功→恢复推送，再全挂→再告警
  globalThis.__migptTestReset?.();
  const sends0 = sends.length;
  const sentSince = (i, frag) => sends.slice(i).some((b) => b.includes(frag));
  llmDown = true;
  await say('请问火星的直径是多少', '');
  llmDown = false;
  check('chat all-fail pushes alert', await waitFor(() => sentSince(sends0, '告警 · 对话链全挂'), 15000, 'all-fail alert').then(() => true).catch(() => false));
  await say('请问地球的直径是多少', '');
  check('chat recovery pushes recovery notice', await waitFor(() => sentSince(sends0, '已恢复 · 对话链路正常'), 15000, 'recovery push').then(() => true).catch(() => false));
  const sends1 = sends.length;
  llmDown = true;
  await say('请问月球的直径是多少', '');
  llmDown = false;
  check('re-failure after recovery alerts again', await waitFor(() => sentSince(sends1, '告警 · 对话链全挂'), 15000, 're-alert').then(() => true).catch(() => false));

  globalThis.__migptTestReset?.();
  // 用例 6：传声筒——状态陈述「灯已经关了」应作为回话上报页面（P1-2 回归）
  relayItem = { id: 'wt1', fromName: '小美', text: '早点回来吃饭', at: Math.floor(Date.now() / 1000) };
  await waitFor(() => acks.some((b) => b.includes('wt1')), 60000, 'relay item wt1 spoken+acked');
  await sleep(3500); // 等 armRelayReplyWake 开麦并置 windowUntil
  const rep0 = reports.length;
  await say('灯已经关了');
  check('state statement reported as page reply', reports.slice(rep0).some((r) => r.kind === 'reply' && r.body.includes('灯已经关了')));
  check('reply also pushed via wecom (dual channel)', sends.some((b) => b.includes('灯已经关了')));

  // 用例 7：传声筒——「不用回」退出应立即上报 noreply（round-2 补丁 3 回归）
  relayItem = { id: 'wt2', fromName: '小美', text: '明天降温多穿点', at: Math.floor(Date.now() / 1000) };
  await waitFor(() => acks.some((b) => b.includes('wt2')), 60000, 'relay item wt2 spoken+acked');
  await sleep(3500);
  const rep1 = reports.length;
  await say('不用回');
  check('stop word reports noreply at once', reports.slice(rep1).some((r) => r.kind === 'noreply' && r.body.includes('wt2')));
} catch (e) {
  fail++;
  console.log('FAIL - harness error:', e?.message ?? e);
} finally {
  clearTimeout(watchdog);
  console.log(`== wiring harness: ${pass} passed, ${fail} failed`);
  process.exit(fail ? 1 : 0);
}
