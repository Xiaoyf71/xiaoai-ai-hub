import re, subprocess, sys

src = open('/opt/migpt/config.js', encoding='utf-8').read()
m = re.search(r'// === NOTES-PURE-BEGIN ===\n(.*?)// === NOTES-PURE-END ===', src, re.S)
assert m, 'pure section not found'
pure = m.group(1)

tests = r'''
let pass = 0, fail = 0;
function eq(name, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g === w) { pass++; } else { fail++; console.log(`FAIL ${name}: got ${g}, want ${w}`); }
}
function ok(name, cond) { if (cond) pass++; else { fail++; console.log(`FAIL ${name}`); } }

// 意图分类
eq('write-basic', classifyNoteIntent('记一下，车停在 B2 的 38 号'), { kind: 'write', content: '车停在 B2 的 38 号' });
eq('advice-null', classifyNoteIntent('记住以后要早点睡'), null);
eq('id-where-ok', classifyNoteIntent('记一下，身份证放钱包里了'), { kind: 'write', content: '身份证放钱包里了' });
eq('id-number-sensitive', classifyNoteIntent('记一下，我的身份证号是 110101199001011234')?.kind, 'write-sensitive');
eq('landline-ok', classifyNoteIntent('记一下，座机号 87654321')?.kind, 'write');
eq('mobile-sensitive', classifyNoteIntent('记一下，手机号 13800138000')?.kind, 'write-sensitive');
eq('loc-passport', classifyNoteIntent('护照放哪了'), { kind: 'query', subject: '护照' });
eq('loc-car', classifyNoteIntent('车停哪了'), { kind: 'query', subject: '车' });
eq('loc-key', classifyNoteIntent('钥匙塞哪了'), { kind: 'query', subject: '钥匙' });
eq('loc-force-strip', classifyNoteIntent('请问护照放哪了'), { kind: 'query', subject: '护照' });
eq('recall-prev', classifyNoteIntent('之前记的地址是什么'), { kind: 'query', subject: '地址' });
eq('recall-have', classifyNoteIntent('有没有记过老婆的生日'), { kind: 'query', subject: '老婆的生日' });
eq('list', classifyNoteIntent('我记了些什么')?.kind, 'list');
eq('list-memo', classifyNoteIntent('备忘里有什么')?.kind, 'list');
eq('delete', classifyNoteIntent('删掉关于车位的那条'), { kind: 'delete', keyword: '车位' });
eq('write-empty', classifyNoteIntent('记一下')?.kind, 'write-empty');
eq('not-note-light', classifyNoteIntent('把灯关了'), null);
eq('not-note-weather', classifyNoteIntent('今天天气怎么样'), null);

// key 抽取与去重
eq('key-ba', extractNoteKey('我把护照放电视柜抽屉了'), '护照');
eq('key-wife', extractNoteKey('老婆的身份证放钱包里'), '老婆的身份证');
ok('key-possessor-differs', dedupeKeyOf('老婆的身份证') !== dedupeKeyOf('我的身份证'));
eq('key-none', extractNoteKey('明天天气不错'), null);
ok('sensitive-bankcard-object', isSensitiveNote('银行卡在钱包里') === false);
ok('sensitive-bankcard-number', isSensitiveNote('银行卡号是 6222021234567890') === true);

// 写入/覆盖/查询/删除（纯函数 over book）
const book = { version: 1, notes: [] };
let r = applyNoteWrite(book, '我的身份证放钱包里了', '2026-12-05 21:00:00');
eq('write1', [r.action, r.note.key], ['created', '我的身份证']);
r = applyNoteWrite(book, '身份证放抽屉里了', '2026-12-05 21:01:00');
eq('write2-update', [r.action, r.prevText, book.notes.length], ['updated', '我的身份证放钱包里了', 1]);
r = applyNoteWrite(book, '老婆的身份证放包里了', '2026-12-05 21:02:00');
eq('write3-wife-created', [r.action, book.notes.length], ['created', 2]);
applyNoteWrite(book, '护照放电视柜抽屉了', '2026-12-05 21:03:00');
applyNoteWrite(book, '护照夹放书房了', '2026-12-05 21:04:00');
eq('query-hit', resolveNoteQuery(book, '电视柜')?.note?.text, '护照放电视柜抽屉了');
eq('query-ambiguous', resolveNoteQuery(book, '护照')?.type, 'ambiguous');
eq('query-none', resolveNoteQuery(book, '驾照')?.type, 'none');
const del = applyNoteDelete(book, '电视柜');
eq('delete-flow', [del.type, book.notes.length], ['deleted', 3]);

// 预筛（待办 A：记忆本注入）
const book2 = { version: 1, notes: [
  { id: 'a', key: null, text: '空调滤网12月1号洗过' },
  { id: 'b', key: null, text: '妈的药每天早上吃一片' },
  { id: 'c', key: '车', text: '车停在B2的38号' },
  { id: 'd', key: '护照', text: '护照放在书房抽屉里' },
]};
eq('prescreen-filter', prescreenNotes(book2, '上次洗滤网是什么时候').map(x => x.text), ['空调滤网12月1号洗过']);
ok('prescreen-filter-score', (prescreenNotes(book2, '上次洗滤网是什么时候')[0]?.score ?? 0) >= 0.5);
eq('prescreen-med', prescreenNotes(book2, '妈的药怎么吃').map(x => x.text), ['妈的药每天早上吃一片']);
eq('prescreen-single-char-key', prescreenNotes(book2, '高铁和动车有什么区别'), []);
eq('prescreen-key-bonus', prescreenNotes(book2, '护照的有效期到什么时候').map(x => x.text), ['护照放在书房抽屉里']);
eq('prescreen-unrelated', prescreenNotes(book2, '讲个笑话吧'), []);
// round-4 反例：字面重合度双门槛（hit>=2 && >=0.67）应拦住的假阳性
eq('prescreen-fp-eat', prescreenNotes(book2, '吃饭了吗'), []);
eq('prescreen-fp-wash', prescreenNotes(book2, '车洗了吗'), []);
eq('prescreen-fp-morning', prescreenNotes(book2, '早上吃什么'), []);
eq('prescreen-fp-dad', prescreenNotes(book2, '爸的药怎么吃'), []);
eq('prescreen-filter-object', prescreenNotes(book2, '滤网洗过没').map(x => x.text), ['空调滤网12月1号洗过']);
// round-5 反例：停用词不缩分母后，跨界词（天早/上吃）不得把短句抬过门槛
eq('prescreen-fp-baozi', prescreenNotes(book2, '今天早上吃包子'), []);
eq('prescreen-fp-mian', prescreenNotes(book2, '今天早上吃面'), []);
eq('strip-filler', stripNoteFiller('上次洗滤网是什么时候'), '洗滤网');

console.log(`notes harness: ${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
'''

open('/tmp/notes_test.mjs', 'w', encoding='utf-8').write(pure + tests)
r = subprocess.run(['node', '/tmp/notes_test.mjs'], capture_output=True, text=True)
print(r.stdout)
print(r.stderr[:600])
sys.exit(r.returncode)
