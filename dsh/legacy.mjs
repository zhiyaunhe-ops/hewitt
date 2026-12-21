// Read only the named pre-plugin supervisor log. Emit job lifecycle metadata, never prompts or replies.
import { readFileSync } from 'node:fs';
import { zstdDecompressSync } from 'node:zlib';
import path from 'node:path';
const [file,root] = process.argv.slice(2);
const jobs = new Map();
for (const line of zstdDecompressSync(readFileSync(file)).toString('utf8').split('\n')) {
  if (!line.startsWith('{"type":"job/')) continue;
  const {type,data} = JSON.parse(line);
  if (type !== 'job/registered' && type !== 'job/settled') continue;
  const cmd = (data.label || '').split(/\r?\n/).find(l => /\byon-ctx\.ps1['"]?\s+-Workspace\b/i.test(l) && /-PromptFile\s/i.test(l));
  if (!cmd) continue;
  const found = cmd.match(/-PromptFile\s+(?:'([^']+)'|"([^"]+)"|([^\s;]+))/i);
  if (!found) continue;
  let fileName = found[1] || found[2] || found[3];
  if (/^\$\w+$/.test(fileName)) {
    const assignments = [...data.label.matchAll(/^\s*(\$\w+)\s*=\s*(?:'([^']+)'|"([^"$]+)")\s*$/gm)]
      .filter(match => match[1].toLowerCase() === fileName.toLowerCase());
    if (assignments.length !== 1) continue;
    fileName = assignments[0][2] || assignments[0][3];
  }
  if (!path.win32.isAbsolute(fileName)) continue;
  const ref = path.win32.relative(root,fileName);
  if (ref.startsWith('..') || path.win32.isAbsolute(ref)) continue;
  jobs.set(data.jobId,{job:data.jobId,ref:ref.replaceAll('\\','/'),start:data.startedAt/1000,
    end:data.finishedAt?data.finishedAt/1000:null,status:type==='job/registered'?'started':data.status});
}
console.log(JSON.stringify([...jobs.values()]));
