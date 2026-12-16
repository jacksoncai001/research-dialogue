import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { installTurnReminders } from '../../dsh/turns.mjs';

const manifest = JSON.parse(readFileSync('package.json', 'utf8'));
const plugin = await import(pathToFileURL(resolve(manifest.exports)));
let skill;
let runtime;
plugin.apply({
  effect: register => register(),
  skills: {
    register(definition) { skill = definition; },
  },
  provide(name, definition) {
    if (name === 'researchDialogueRuntime') runtime = definition;
  },
});

assert.equal(skill.name, 'research-dialogue');
assert.equal(skill.path, resolve('skills/research-dialogue/SKILL.md'));
assert.ok(skill.description.trim());
assert.match(skill.content, /research_open/);
assert.equal(runtime.command, process.execPath);
assert.deepEqual(runtime.args, [resolve('dsh/launch.mjs')]);
assert.ok(readFileSync(manifest.dsh.bundle.patch, 'utf8').includes('researchDialogueRuntime'));
// Simulate Cordis waterfalls, including unrelated agents sharing the same plugin instance.
const listeners = new Map();
plugin.apply({
  on: (type, handler) => listeners.set(type, handler),
  effect: register => register(), skills: { register() {} }, provide() {},
});
const pre = listeners.get('agent/pre-step');
const post = listeners.get('tools/post-execute');
assert.ok(pre && post, 'turn reminders are registered on hosts with ctx.on');
const agent = {};
const other = {};
const input = (text, who = agent) => {
  const messages = [{ source: { kind: 'user' }, content: [{ type: 'text', text }] }];
  return pre({ agent: who, messages }, async () => ({ kind: 'enter', messages }));
};
const tool = (name, data, who = agent, isError = false) => post(
  { agent: who, name: name.startsWith('research_') ? 'mcp__research_dialogue__' + name : name,
    arguments: name === 'research_open' ? { questions: ['请解释原理'] } : {} },
  { isError, value: { structuredContent: data } },
  async () => ({ kind: 'accept', additionalContexts: [{ id: 'another-plugin' }] }),
);
const direct = { lookup_plan: { start: 'single_search' }, next_action: 'answer_questions' };
assert.equal((await input('如何配置键盘？')).messages.length, 1);
await input('/research-dialogue 请解释水箱的原理。');
await tool('research_open', direct);
assert.equal((await tool('web_search', null, other)).additionalContexts.length, 1);
const first = (await tool('web_search')).additionalContexts;
assert.equal(first.length, 2);
assert.ok(first.some(message => message.id === 'another-plugin'));
assert.match(first.find(m => m.content).content[0].text, /research_log_web/);
assert.equal((await tool('web_fetch')).additionalContexts.length, 1);
assert.equal((await tool('research_find_papers')).additionalContexts.length, 2);
assert.equal((await tool('web_fetch')).additionalContexts.length, 1);
await tool('research_log_web', {});
const saved = await tool('research_record_answers', { reply_text: '已答。' });
assert.equal(saved.additionalContexts.length, 2);
assert.match(saved.additionalContexts[1].content[0].text, /reply_text verbatim/);
assert.doesNotMatch(saved.additionalContexts[1].content[0].text, /已答/);
assert.equal((await input('谢谢！')).messages.length, 1);
assert.equal((await input('你好吗？')).messages.length, 1);
const follow = await input('能用冰块举个例子吗？只聊天就好。');
assert.equal(follow.messages.length, 2);
assert.match(follow.messages[1].content[0].text, /reply_text/);
assert.doesNotMatch(follow.messages[1].content[0].text, /pending_questions/);
const reject = { kind: 'reject' };
assert.equal(await pre({ agent, messages: follow.messages }, async () => reject), reject);
const blocked = { kind: 'block' };
assert.equal(await post({ agent, name: 'web_search' }, {}, async () => blocked), blocked);
await tool('research_open', { lookup_plan: { start: 'reuse' } });
assert.equal((await tool('research_record_answers', {
  revise_required: true, reply_text: '部分答案',
})).additionalContexts.length, 1);
assert.match((await input('为什么呢？')).messages[1].content[0].text, /pending_questions/);
assert.equal((await input('能换个说法吗？', other)).messages.length, 1);
assert.equal((await input('已下载')).messages.length, 1);
for (const start of ['verify', 'reuse', 'check_gap', 'answer_if_supported']) {
  await tool('research_open', { lookup_plan: { start } });
  assert.equal((await tool('web_search')).additionalContexts.length, 1);
}
await tool('research_open', { ...direct, next_action: 'search_then_inquire' });
assert.equal((await tool('web_search')).additionalContexts.length, 1);
await tool('research_open', direct);
assert.equal((await tool('web_search', null, agent, true)).additionalContexts.length, 1);
await input('不要记录这次对话，能再举个例子吗？');
assert.equal((await tool('web_search')).additionalContexts.length, 1);
assert.equal((await input('为什么呢？')).messages.length, 1);
await input('/research-dialogue 为什么？');
assert.equal((await input('换个话题，怎么导出表格？')).messages.length, 1);
assert.equal((await input('为什么？')).messages.length, 1);
await input('/research-dialogue 请解释一下。');
assert.equal((await input('/other-skill 这是什么？')).messages.length, 1);
assert.equal((await input('为什么？')).messages.length, 1);

// Replay the public DSH events with isolated agents. No DSH install, workspace
// files or subprocesses are needed to check the delivery boundary.
const handlers = new Map();
const receipts = [];
installTurnReminders({ on: (name, fn) => handlers.set(name, fn) }, payload => {
  receipts.push(payload);
  return true;
});
const workspace = resolve('中文 调研目录');
const receipt = 'a'.repeat(64);
const question = '雨滴为什么是圆的？';
const answer = '小雨滴接近球形。';
const runTurn = async ({ prompt = question, open = {}, openArgs = {}, cwd = workspace } = {}) => {
  const session = {};
  const controller = new AbortController();
  const agent = { session, ctx: { get: key => key === 'workingDirectory' && { get: s => s === session && cwd } } };
  const event = (type, data) => handlers.get('session/event')(session, { type, data, surfaceOp: 'append' });
  const begin = text => {
    const messages = [{ source: { kind: 'user' }, content: [{ type: 'text', text }] }];
    return handlers.get('agent/pre-step')({ agent, messages, turn: 3, signal: controller.signal },
      async () => ({ kind: 'enter', messages }));
  };
  const execute = (name, args, data, isError) => handlers.get('tools/post-execute')(
    { agent, name: name.startsWith('web_') ? name : 'mcp__research_dialogue__research_' + name,
      arguments: { workspace, ...args } },
    { isError, value: { structuredContent: data } }, async () => ({ kind: 'accept' }));
  if (prompt) await begin(prompt);
  await execute('open', { questions: [question], ...openArgs }, { ...direct, pending_question_items: [{ id: 'q' }], ...open });
  return {
    begin,
    controller,
    execute,
    save: (data, args, error) => execute('record_answers', { answers: [{ question, answer }], ...args }, {
      next_action: 'answer_questions', reply_text: answer, display_receipt: receipt, answer_reviews: [{ question_id: 'q' }],
      ...data,
    }, error),
    show: (text = answer, params = {}, blocks = []) => event('assistant/message', {
      turn: 3, message: { role: 'assistant', source: { kind: 'model' }, content: [
        { type: 'reasoning', text: 'private reasoning' }, { type: 'text', text }, ...blocks,
      ] }, ...params,
    }),
    end: (kind = 'completed', turn = 3) => event('turn/end', { turn, reason: { kind } }),
    changeDirectory: () => event('working-directory/change', {}),
  };
};
const a = await runTurn();
const b = await runTurn();
await a.save({ display_receipt: 'b'.repeat(64) });
await a.save();
await b.save();
b.show('另一个会话');
a.show('小雨滴大致呈球形。');
assert.deepEqual(receipts, []);
a.end();
a.end();
b.end('aborted');
assert.deepEqual(receipts.splice(0), [{ workspace, receipt, text: '小雨滴大致呈球形。' }]);

// A failed lookup can be recovered without re-opening the same question.
// A second evidence log and save must use only the updated receipt.
for (const lookup of ['web_fetch', 'web_search', 'find_papers']) {
  const t = await runTurn();
  await t.execute(lookup, {}, undefined, true);
  await t.execute('log_web');
  await t.save({ display_receipt: 'b'.repeat(64) });
  await t.execute('log_web');
  await t.save();
  t.show();
  t.end();
  assert.deepEqual(receipts.splice(0), [{ workspace, receipt, text: answer }], lookup);
}

for (const options of [
  { prompt: '' }, { prompt: '请不要记录这次对话。' }, { prompt: '换个话题' },
  { openArgs: { questions: [question, '还有吗？'] } }, { open: { pending_question_items: [] } },
]) {
  const t = await runTurn(options);
  await t.save();
  t.show();
  t.end();
}
for (const data of [
  { revise_required: true }, { display_receipt: 'invalid' }, { reply_text: '' },
  { answer_reviews: [{ question_id: 'other' }] }, { next_action: 'wait_for_pdfs' }, { offer_report: true },
]) {
  const t = await runTurn();
  await t.save();
  await t.save(data);
  t.show();
  t.end();
}
for (const action of [
  t => t.show(answer, { interrupted: true }), t => t.show(answer, { turn: 4 }),
  t => t.show(answer, {}, [{ type: 'tool-call' }]), t => t.show('reply_text ' + answer),
  t => t.show(receipt), t => t.changeDirectory(), t => t.controller.abort(),
  t => t.begin('不再保存'), t => t.save({}, {}, true), t => t.save({}, { answers: [{}, {}] }),
  t => t.execute('web_fetch', {}, undefined, true), t => t.execute('log_web'),
  t => t.end('max-tokens'), t => t.end('completed', 5),
]) {
  const t = await runTurn();
  await t.save();
  t.show();
  await action(t);
  t.end();
}
const originalWarn = console.warn;
const warnings = [];
try {
  console.warn = message => warnings.push(message);
  const t = await runTurn({ cwd: resolve('other') });
  await t.save();
  t.show();
  t.end();
} finally {
  console.warn = originalWarn;
}
assert.deepEqual(warnings, ['[Research Dialogue] Display receipt skipped (workspace).']);
assert.deepEqual(receipts, []);
console.log(`Verified ${manifest.name}@${manifest.version}, skill and MCP launch settings.`);
