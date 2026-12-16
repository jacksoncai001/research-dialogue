import { randomUUID } from 'node:crypto';
import { isAbsolute, relative } from 'node:path';

const prefix = 'mcp__research_dialogue__research_';
const lookups = new Set(['web_search', 'web_fetch', prefix + 'find_papers']);
const activate = /(?:^|\s)\/research-dialogue(?=\s|$)/;
const leave = /^(?:\/[a-z0-9-]+(?:\s|$)|(?:请|现在|我们)*(?:换个?话题|换个?主题|另一个话题|退出调研|停止调研)|change (?:the )?topic|switch topics|new topic|stop research)/i;
const privateTurn = /(?:不要|不用|别|禁止|无需|不再|不)(?:再|给我|把这(?:次|轮|段)(?:对话|问答)?)?(?:记录|存档|保存|写入历史)|\b(?:do not|don['’]t|never) (?:log|record|save|archive)\b/i;
const question = /[?？]|解释|举例|打个比方|为什么|没听懂|没看懂|分不清|怎么理解|说说|\b(?:explain|clarify|why|give an example)\b/i;
const housekeeping = /已下载|补充材料|还缺|缺哪|进度如何|报告在哪|保存报告|整理成|生成报告|what.*missing|downloaded|save (?:a |the )?report/i;
const greeting = /^(?:你好|您好|谢谢|在吗|最近怎么样|你好吗|今天天气怎么样|hello|hi|thanks|how are you)[！!?？。\s]*$/i;

// Match DSH's user-role instruction shape. A distinct source prevents recursion.
function reminder(text) {
  return {
    id: randomUUID(), role: 'user', source: { kind: 'research-dialogue', form: 'instructions' },
    content: [{ type: 'text', text }],
  };
}

function withReminder(decision, text) {
  return { ...decision, additionalContexts: [...(decision.additionalContexts ?? []), reminder(text)] };
}

function matchesDirectory(agent, workspace) {
  try {
    const cwd = agent.ctx?.get?.('workingDirectory')?.get(agent.session);
    return typeof cwd === 'string' && typeof workspace === 'string' &&
      isAbsolute(cwd) && isAbsolute(workspace) && relative(cwd, workspace) === '';
  } catch {
    return false;
  }
}

// DSH delivers assistant/message before it knows whether the turn completed.
// Only hold a single candidate between that event and turn/end. Never replay
// the session, copy reasoning blocks, or replace reviewed text in this hook.
function displayReceipts(ctx, deliver) {
  const sessions = new WeakMap();
  const warn = reason => console.warn('[Research Dialogue] Display receipt skipped (' + reason + ').');
  ctx.on('session/event', (session, { type, data, surfaceOp }) => {
    const job = sessions.get(session);
    if (!job) return;
    if (type === 'turn/start' || type === 'working-directory/change') {
      sessions.delete(session);
      return;
    }
    if (type === 'turn/end') {
      sessions.delete(session);
      if (data.turn !== job.turn || data.reason?.kind !== 'completed' || !job.text ||
          job.signal?.aborted || job.agent.session !== session) return;
      const { workspace, receipt, text } = job;
      if (!matchesDirectory(job.agent, workspace)) return warn('workspace');
      try {
        if (!deliver({ workspace, receipt, text })) warn('not confirmed');
      } catch {
        warn('unavailable');
      }
    } else if (type === 'assistant/message' && job.receipt) {
      const message = data.message;
      job.text = undefined;
      if (data.turn !== job.turn || surfaceOp !== 'append' || data.interrupted ||
          message?.role !== 'assistant' || message.source?.kind !== 'model' ||
          !Array.isArray(message.content) ||
          message.content.some(b => b?.type !== 'reasoning' && (b?.type !== 'text' || typeof b.text !== 'string'))) return;
      const text = message.content.filter(b => b.type === 'text').map(b => b.text).join('').trim();
      if (!text || text.length > 32768 || text.includes(job.receipt) ||
          /<\/?(?:think|analysis|system|tool_call)\b|display_receipt|reply_text|research_record_answers|answer_reviews|revise_required/i.test(text)) return;
      job.text = text;
    }
  });
  return {
    reset(agent, turn, signal) {
      sessions.delete(agent.session);
      if (deliver && agent.session && Number.isSafeInteger(turn)) {
        sessions.set(agent.session, { agent, turn, signal });
      }
    },
    observe({ agent, name, arguments: args }, data) {
      const job = sessions.get(agent.session);
      if (!job || job.agent !== agent) return;
      job.receipt = job.text = undefined;
      if (name === prefix + 'open') {
        const items = data?.pending_question_items;
        if (args?.questions?.length !== 1 || items?.length !== 1 || !items[0]?.id ||
            (job.id && job.id !== items[0].id)) return sessions.delete(agent.session);
        job.id = items[0].id;
        job.workspace = args.workspace;
      } else if (name === prefix + 'record_answers') {
        if (!job.id || args?.answers?.length !== 1 || data?.answer_reviews?.length !== 1 ||
            data.answer_reviews[0]?.question_id !== job.id) return sessions.delete(agent.session);
        if (typeof data.display_receipt !== 'string' || !/^[a-f0-9]{64}$/.test(data.display_receipt) ||
            data.revise_required || typeof data.reply_text !== 'string' || !data.reply_text.trim() ||
            data.next_action !== 'answer_questions' ||
            data.pending_questions?.length || data.offer_report) return;
        if (!matchesDirectory(agent, args.workspace) || !matchesDirectory(agent, job.workspace)) {
          return warn('workspace');
        }
        job.receipt = data.display_receipt;
      }
    },
  };
}

export function installTurnReminders(ctx, deliver) {
  if (typeof ctx.on !== 'function') return;
  const displays = displayReceipts(ctx, deliver);
  const turns = new WeakMap();
  ctx.on('agent/pre-step', async ({ agent, messages, signal, turn: number }, next) => {
    const decision = await next();
    if (agent && messages?.some(m => m.source?.kind === 'user')) displays.reset(agent);
    if (!agent || signal?.aborted || decision?.kind !== 'enter' || !decision.messages?.length) return decision;
    const text = messages?.filter(m => m.source?.kind === 'user' && Array.isArray(m.content))
      .flatMap(m => m.content.filter(b => b.type === 'text').map(b => b.text)).join('\n').trim();
    if (!text) return decision;
    const explicit = activate.test(text);
    if (privateTurn.test(text) || (!explicit && leave.test(text))) {
      turns.set(agent, { disabled: true });
      return decision;
    }
    if (explicit || !turns.get(agent)?.disabled) displays.reset(agent, number, signal);
    if (explicit) {
      turns.set(agent, {});
      return decision;
    }
    const turn = turns.get(agent);
    if (!turn || turn.disabled) return decision;
    turn.simple = false;
    if (greeting.test(text) || housekeeping.test(text) || !question.test(text)) return decision;
    const cue = (turn.pending ? 'Check pending_questions before continuing. ' : '') +
      'For a research follow-up, even chat-only, use research_open with the exact question and ' +
      'research_record_answers. Respect opt-outs. Resolve revise_required, then present reply_text ' +
      'verbatim in the user’s language. Keep any existing report unchanged unless asked to edit it.';
    return { ...decision, messages: [...decision.messages, reminder(cue)] };
  });

  ctx.on('tools/post-execute', async (exec, result, next) => {
    const decision = await next();
    const { agent, name } = exec;
    if (!agent || exec.parent) return decision;
    if (decision?.kind !== 'accept' || !result || (result.isError && !lookups.has(name)) ||
        exec.signal?.aborted || Object.hasOwn(decision, 'value')) {
      displays.reset(agent);
      return decision;
    }
    let turn = turns.get(agent);
    if (turn?.disabled) return decision;
    const data = result?.value?.structuredContent;
    // A failed lookup invalidates any receipt but leaves the open question
    // available for a fresh save after another source succeeds.
    displays.observe(exec, data);
    if (result.isError) return decision;
    if (name === prefix + 'open') {
      if (!turn) turns.set(agent, turn = {});
      turn.pending = Boolean(exec.arguments?.questions?.length);
      turn.simple = turn.pending && (!data?.next_action || data.next_action === 'answer_questions') &&
        data?.lookup_plan?.start === 'single_search';
      turn.lookups = 0;
    } else if (turn && name.startsWith(prefix) && !lookups.has(name)) {
      turn.simple = false;
      if (name === prefix + 'record_answers' && typeof data?.reply_text === 'string' &&
          data.reply_text.trim() && !data.revise_required) {
        turn.pending = Boolean(data.pending_questions?.length);
        return withReminder(decision, 'Use the latest saved reply_text verbatim, including its source link. ' +
          'If a correction is needed, resubmit it first. Keep tool fields and review notes private. ' +
          'Append only a required next question, download request or report offer.');
      }
    } else if (turn?.simple && lookups.has(name)) {
      turn.lookups += 1;
      if (turn.lookups !== 1 && turn.lookups !== 3) return decision;
      const cue = 'If the available evidence directly supports this simple answer, use research_log_web ' +
        'and research_record_answers now, without looking for extra examples or numbers. ' +
        'Verify further only for a material gap, conflicting sources or an explicit request.';
      return withReminder(decision, cue);
    }
    return decision;
  });
}
