import test from 'node:test';
import assert from 'node:assert/strict';
import {scopedArgs, SUPERVISION_NOTE} from '../index.js';
import {toolkitTool} from '../toolkit-tool.js';

test('DSH session working directory is used by default', () => {
  const execution = {agent:{session:{header:{cwd:'/workspace/current'}}}};
  assert.deepEqual(scopedArgs({key:'a'}, execution), {key:'a', workspace:'/workspace/current'});
  assert.deepEqual(scopedArgs({workspace:'/workspace/authorized',project_tag:null}, execution),
    {workspace:'/workspace/authorized',project_tag:null});
  assert.throws(() => scopedArgs({}, {}), /supply an absolute workspace/);
  assert.equal(scopedArgs({workspace:'/workspace/explicit'}, {}).workspace,'/workspace/explicit');
});

test('DSH forwards the scoped request to the shared workbench', () => {
  const tool = toolkitTool((action,args) => ({action,args}));
  const execution = {agent:{session:{header:{cwd:'/work'}}}};
  assert.equal(tool.name,'toolkit');
  assert.deepEqual(tool.execute({},execution),{action:'toolkit',args:{workspace:'/work'}});
  assert.deepEqual(tool.execute({status:{key:'case'},project_tag:null},execution),
    {action:'toolkit',args:{workspace:'/work',project_tag:null,status:{key:'case'}}});
  assert.equal(Object.hasOwn(tool.parameters.properties,'serve'),false);
});

test('DSH supervision prompt defaults execution work to YonCode and protects headless supervisor sessions', () => {
  assert.match(SUPERVISION_NOTE, /Default to dispatching substantive execution work.*YonCode.*toolkit\(\{assign:/);
  assert.match(SUPERVISION_NOTE, /Never open or chat inside a headless dsh --profile supervisor session/);
});
