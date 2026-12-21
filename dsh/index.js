import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { existsSync, readFileSync } from 'node:fs';
import { homedir } from 'node:os';
import path from 'node:path';
import { toolkitTool } from './toolkit-tool.js';
export { scopedArgs } from './toolkit-tool.js';

export const name = 'dsh-yonclaw-tasks';
export const inject = ['tools', 'agents', 'systemPrompt'];
const bridge = fileURLToPath(new URL('./bridge.py', import.meta.url));
const legacy = path.join(homedir(), '.dsh', 'yonclaw-tasks.json');
const file = process.env.YONCLAW_TOOLKIT_CONFIG || (existsSync(legacy) ? legacy : path.join(homedir(), '.yonclaw', 'toolkit.json'));
export const SUPERVISION_NOTE = 'Default to dispatching substantive execution work (multi-step code/file/Excel tasks, BIP/browser operations, data reconciliation, imports and audits) to YonCode via toolkit({assign: ...}); handle quick read-only checks, scoping and independent reviews directly in DSH. Use toolkit with no operation for the selected workspace overview. Keep business (bound Issue log), execution (ledger and checked evidence) and member sign-off (signed receipt) separate. For an issue use its existing item_id with plan or step; do not dispatch merely because a row appeared. Report missing sources and ambiguous IDs rather than matching by title. You own scheduling: assign independent authorized work together, record dependencies in the plan, and sequence shared write or page targets. Respect the child model and permission limits. Inspect evidence before review; leave sign-off to project members. Keep titles shareable. Never open or chat inside a headless dsh --profile supervisor session from DSH Desktop.';

export async function apply(ctx) {
  const config = JSON.parse(readFileSync(file, 'utf8'));
  function command(action, args) {
    return new Promise((resolve, reject) => {
      const p = spawn(config.python, ['-X','utf8',bridge,file,action], {windowsHide:true, stdio:'pipe'});
      let out = '', err = '';
      p.stdout.setEncoding('utf8').on('data', s => {out += s;});
      p.stderr.setEncoding('utf8').on('data', s => {err += s;});
      p.on('error',reject);
      p.on('close', code => {try { if (code) throw new Error(err.trim() || 'Toolkit exited ' + code); resolve(JSON.parse(out)); } catch(e) {reject(e);}});
      p.stdin.end(JSON.stringify(args));
    });
  }
  ctx.tools.register(toolkitTool(command));
  const attach = agent => agent.ctx.systemPrompt.context({name:'toolkit-task-supervision',order:141,required:true,interpolate:false,text:()=>SUPERVISION_NOTE});
  const disposers = new Map();
  const add = a => {if (!disposers.has(a)) disposers.set(a,attach(a));};
  for (const a of ctx.agents.list()) add(a);
  ctx.on('agent/created',({agent})=>add(agent));
  ctx.on('agent/disposed',({agent})=>{disposers.get(agent)?.();disposers.delete(agent);});
  ctx.effect(()=>()=>{for(const stop of disposers.values()) stop();});
  await command('start',{});
}
