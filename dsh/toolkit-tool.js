import {readFileSync} from 'node:fs';

const spec = JSON.parse(readFileSync(new URL('../runtime/workspace-tool.json', import.meta.url), 'utf8'));

export function scopedArgs(args, execution) {
  const workspace = args.workspace ?? execution?.agent?.session?.header?.cwd;
  if (!workspace) throw new Error('DSH has no workspace for this session; supply an absolute workspace directory.');
  return {...args, workspace};
}

export function toolkitTool(command) {
  return {
    name:spec.name,
    description:spec.description + ' Workspace defaults to this session.',
    parameters:spec.inputSchema,
    output:{schema:{type:'object'},render:(_a,v)=>[{type:'text',text:JSON.stringify(v)}]},
    execute:(input,execution)=>command('toolkit',scopedArgs(input,execution)),
  };
}
