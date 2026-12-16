import { spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { installTurnReminders } from './turns.mjs';

export const name = 'research-dialogue';
export const inject = ['skills'];

export function apply(ctx) {
  const skillDirectory = fileURLToPath(new URL('../skills/research-dialogue/', import.meta.url));
  const skillFile = join(skillDirectory, 'SKILL.md');
  const rawSkill = readFileSync(skillFile, 'utf8');
  const frontMatter = /^---\r?\n[\s\S]*?\r?\n---\r?\n/.exec(rawSkill);
  const description = frontMatter && /^description:[ \t]+([^\r\n]+)$/m.exec(frontMatter[0]);
  if (!description) {
    throw new Error(`Research Dialogue skill requires a one-line description: ${skillFile}`);
  }

  ctx.effect(() => ctx.skills.register({
    name,
    description: description[1].trim(),
    path: skillFile,
    content: rawSkill.slice(frontMatter[0].length),
    source: 'bundled',
    resourceBase: { kind: 'directory', path: skillDirectory },
  }));

  const runtime = {
    command: process.execPath,
    args: [fileURLToPath(new URL('./launch.mjs', import.meta.url))],
    env: process.versions.electron ? { ELECTRON_RUN_AS_NODE: '1' } : {},
  };
  ctx.provide('researchDialogueRuntime', runtime);
  installTurnReminders(ctx, payload => {
    // session/event is synchronous. Finish before a one-shot CLI can exit.
    // Never put the answer on the command line or print it on failure.
    const result = spawnSync(runtime.command, [...runtime.args, '--record-display'], {
      env: { ...process.env, ...runtime.env },
      windowsHide: true, timeout: 5000, stdio: ['pipe', 'ignore', 'ignore'],
      input: Buffer.from(JSON.stringify(payload), 'utf8'),
    });
    return result.status === 0;
  });
}
