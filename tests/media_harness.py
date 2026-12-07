import re, subprocess, sys

src = open('/opt/migpt/config.js', encoding='utf-8').read()
m = re.search(r'// === MEDIA-PURE-BEGIN ===\n(.*?)// === MEDIA-PURE-END ===', src, re.S)
assert m, 'pure section not found'
pure = m.group(1)

tests = r'''
let pass = 0, fail = 0;
function eq(name, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g === w) { pass++; } else { fail++; console.log(`FAIL ${name}: got ${g}, want ${w}`); }
}
function ok(name, cond) { if (cond) pass++; else { fail++; console.log(`FAIL ${name}`); } }

const programmes = [
  { name: '中国之声', aliases: [], type: 'radio' },
  { name: '音乐之声', aliases: [], type: 'radio' },
  { name: '中国交通广播', aliases: [], type: 'radio' },
  { name: '随机波动', aliases: [], type: 'podcast' },
  { name: '声动早咖啡', aliases: [], type: 'podcast' },
];
eq('play-zgzs', classifyMediaPlay('放中国之声', programmes), { name: '中国之声', type: 'radio', prev: false });
eq('play-alias', classifyMediaPlay('听环球资讯广播', [...programmes, { name: '环球资讯', aliases: ['环球资讯广播', 'CRI'], type: 'radio' }])?.name, '环球资讯');
eq('generic-tail-not-media', classifyMediaPlay('放交通广播', programmes), null);
eq('play-longest', classifyMediaPlay('播放中国交通广播', programmes)?.name, '中国交通广播');
eq('play-podcast', classifyMediaPlay('听随机波动', programmes), { name: '随机波动', type: 'podcast', prev: false });
eq('play-prev', classifyMediaPlay('播声动早咖啡上一期', programmes), { name: '声动早咖啡', type: 'podcast', prev: true });
eq('song-not-media', classifyMediaPlay('放一首周杰伦的歌', programmes), null);
eq('question-not-media', classifyMediaPlay('中国之声几点开始', programmes), null);
eq('device-not-media', classifyMediaPlay('打开电视', programmes), null);
eq('no-verb', classifyMediaPlay('中国之声', programmes), null);
eq('unknown-name', classifyMediaPlay('放武汉交通广播', programmes), null);

const xml = `<?xml version="1.0"?><rss><channel>
<item><title><![CDATA[第10期：测试标题]]></title><pubDate>Fri, 04 Dec 2026 08:00:00 GMT</pubDate><enclosure length="123" type="audio/mpeg" url="https://cdn.example.com/ep10.mp3?a=1&amp;b=2"/></item>
<item><title>无音频条目</title><pubDate>Thu, 03 Dec 2026 08:00:00 GMT</pubDate></item>
<item><title>第九期</title><enclosure url='https://cdn.example.com/ep9.m4a'/></item>
</channel></rss>`;
const eps = parseRssEpisodes(xml);
eq('rss-count', eps.length, 2);
eq('rss-first', [eps[0].title, eps[0].url], ['第10期：测试标题', 'https://cdn.example.com/ep10.mp3?a=1&b=2']);
eq('rss-second-url', eps[1].url, 'https://cdn.example.com/ep9.m4a');
eq('rss-empty', parseRssEpisodes('<rss></rss>'), []);
const xml2 = `<rss><channel><item rdf:about="x" data-n="1"><title>带属性条目</title><enclosure url="https://cdn.example.com/attr.mp3"/></item></channel></rss>`;
eq('rss-item-attrs', parseRssEpisodes(xml2).map(e => e.url), ['https://cdn.example.com/attr.mp3']);

// 清单问法（动作 1）：必须带媒体领域词
eq('list-radio', classifyMediaList('有哪些电台'), 'radio');
eq('list-radio-2', classifyMediaList('请问能放哪些广播'), 'radio');
eq('list-podcast', classifyMediaList('能听哪些播客'), 'podcast');
eq('list-all-cue', classifyMediaList('你能播什么节目'), 'all');
eq('list-all-cue-2', classifyMediaList('能播什么节目'), 'all');
eq('list-generic-nocue', classifyMediaList('有什么音频节目'), null);
const FIXTURE_PROGRAMMES = [{ name: '声动早咖啡', aliases: [] }, { name: '中国之声', aliases: [] }, { name: '随机波动', aliases: [] }];
eq('list-content-1', classifyMediaList('声动早咖啡最新一期播客讲了什么', FIXTURE_PROGRAMMES), null);
eq('list-content-2', classifyMediaList('播客用什么软件听'), null);
eq('list-content-3', classifyMediaList('听广播需要什么设备'), null);
eq('list-content-4', classifyMediaList('春晚有哪些节目'), null);
eq('list-content-5', classifyMediaList('今天有什么好看的节目'), null);
eq('list-content-6', classifyMediaList('电台现在播什么', programmes), null);
eq('list-content-7', classifyMediaList('广播现在播了什么', programmes), null);
eq('list-named', classifyMediaList('中国之声有哪些节目', FIXTURE_PROGRAMMES), null);
eq('list-content-8', classifyMediaList('那个播客讲什么'), null);
eq('list-fridge', classifyMediaList('冰箱可以放什么菜'), null);
eq('list-microwave', classifyMediaList('微波炉里能放什么'), null);
eq('list-sleep', classifyMediaList('失眠可以听什么音乐'), null);
eq('list-knowledge', classifyMediaList('请问中国之声是什么电台'), null);
eq('list-tv', classifyMediaList('有哪些电视节目'), null);
eq('list-song', classifyMediaList('放什么歌好听'), null);
// 序号选播：整句锚定 + 疑问排除
eq('ord-2', matchMediaOrdinal('第二个'), 2);
eq('ord-punct', matchMediaOrdinal('第二个。'), 2);
eq('ord-tai', matchMediaOrdinal('播放第三台'), 3);
eq('ord-qi', matchMediaOrdinal('来第二期！'), 2);
eq('ord-10', matchMediaOrdinal('放第十个'), 10);
eq('ord-3', matchMediaOrdinal('就第三个吧'), 3);
eq('ord-digit', matchMediaOrdinal('2'), 2);
eq('ord-question', matchMediaOrdinal('第二个怎么做'), null);
eq('ord-time', matchMediaOrdinal('十一点'), null);

console.log(`media harness: ${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
'''

open('/tmp/media_test.mjs', 'w', encoding='utf-8').write(pure + tests)
r = subprocess.run(['node', '/tmp/media_test.mjs'], capture_output=True, text=True)
print(r.stdout)
print(r.stderr[:600])
sys.exit(r.returncode)
