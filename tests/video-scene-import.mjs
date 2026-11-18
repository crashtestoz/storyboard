// Exercise the reviewed video-import dialog without a model or a browser service.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
class Element {
  constructor(tag) { this.tagName = tag; }
  children = []; listeners = {}; style = {}; dataset = {};
  classList = { add() {}, remove() {}, toggle() {} };
  set innerHTML(value) { this.children = []; }
  appendChild(child) { this.children.push(child); return child; }
  append(...children) { this.children.push(...children); }
  setAttribute(key, value) { this[key] = value; }
  addEventListener(event, fn) { this.listeners[event] = fn; }
  querySelectorAll() { return []; }
  pause() { this.paused = true; }
  remove() { this.removed = true; }
}
const nodes = new Map();
const body = new Element('body');
const context = vm.createContext({
  document: {body, createElement:tag=>new Element(tag), addEventListener(){},
    querySelector:key=>{ if(!nodes.has(key)) nodes.set(key,new Element('div')); return nodes.get(key); }},
  setTimeout:()=>1, clearTimeout(){}, assert,
  API: {saveBoard:async (_,board)=>({board:structuredClone(board)})},
});
vm.runInContext(fs.readFileSync(new URL('../js/app.js',import.meta.url),'utf8'),context);
await vm.runInContext(`(async () => {
  render = () => {}; paintStale = () => {};
  const messages=[];
  toast=message=>messages.push(message);
  chooseMedia=async()=>({path:'test/refs/source.mp4',label:'source.mp4'});
  state.slug='test';
  state.board={videoRecreation:true,characters:[{id:'e',name:'Edyta'},{id:'p',name:'Peter'}],shots:[{id:'template',prompt:'Use Edyta and Peter',characterIds:['e','p']}]};
  state.selectedId='template';
  const find=(node,predicate)=>predicate(node)?node:node.children.map(child=>find(child,predicate)).find(Boolean);
  let imports=0;
  const plan={id:'plan',totalFrames:216,detectedCuts:2,segments:[{startFrame:0,endFrame:72},{startFrame:72,endFrame:144},{startFrame:144,endFrame:216}]};
  API.previewVideoScenes=async(slug,options,progress)=>{
    assert.equal(slug,'test'); assert.equal(options.path,'test/refs/source.mp4'); assert.equal(options.maxSeconds,8); assert.equal(options.threshold,0.15); assert.equal(options.minSceneSeconds,0);
    progress({message:'Finding cuts'}); return plan;
  };
  API.createVideoScenes=async(slug,options,progress)=>{
    imports++;
    assert.equal(options.templateShotId,'template'); assert.equal(options.plan,plan);
    assert.equal(options.sceneDirections.length,3);
    assert.equal(options.sceneDirections[1].prompt,'Close-up of Peter singing, alone in frame.');
    assert.equal(options.sceneDirections[1].followReferenceSinging,true);
    assert.deepEqual(Array.from(options.sceneDirections[1].characterIds),['p']);
    assert.equal(options.sceneDirections[0].followReferenceSinging,false);
    progress({message:'Saving'});
    return {board:{shots:[...state.board.shots,{id:'imported'}]},shotIds:['imported']};
  };
  state.board.videoRecreation = false;
  assert.equal(videoRecreationEnabled(),false);
  const childrenBefore = document.body.children.length;
  await importScenesFromVideo();
  assert.equal(document.body.children.length,childrenBefore);
  assert.ok(messages.at(-1).includes('Enable Video recreation'));
  state.board.videoRecreation = true;
  await importScenesFromVideo();
  const modal=document.body.children.at(-1);
  const preview=find(modal,node=>node.textContent==='Preview split');
  const create=find(modal,node=>node.textContent==='Create scenes');
  assert.equal(create.disabled,true);
  assert.equal(imports,0);
  const mode=find(modal,node=>node['aria-label']==='Split method'); mode.value='cuts';
  await preview.onclick();
  assert.equal(create.disabled,false);
  assert.equal(create.textContent,'Create 3 scenes');
  assert.equal(state.board.shots.length,1); // preview does not mutate the board
  const table=find(modal,node=>node.className==='video-import-table');
  assert.equal(table.children[1].children.length,3);
  const jump=table.children[1].children[1].children[0].children[0];
  jump.onclick();
  assert.equal(find(modal,node=>node.tagName==='video').currentTime,3);
  const scenePrompt = find(modal,node=>node['aria-label']==='Scene 2 Shot prompt');
  scenePrompt.value = 'Close-up of Peter singing, alone in frame.'; scenePrompt.oninput();
  const sceneSinging = find(modal,node=>node['aria-label']==='Scene 2 follow reference singing');
  sceneSinging.checked = true; sceneSinging.onchange();
  const sceneCast = find(modal,node=>node['aria-label']==='Scene 2 Cast Edyta');
  sceneCast.checked = false; sceneCast.onchange();
  await create.onclick();
  assert.equal(imports,1);
  assert.equal(state.board.shots.length,2);
  assert.equal(state.selectedId,'imported');
  assert.equal(modal.removed,true);
  // Changing settings invalidates the preview; closing never creates scenes.
  state.selectedId='template';
  await importScenesFromVideo();
  const second=document.body.children.at(-1);
  find(second,node=>node['aria-label']==='Split method').value='fixed';
  await find(second,node=>node.textContent==='Preview split').onclick();
  const secondCreate=find(second,node=>node.textContent==='Create 3 scenes');
  find(second,node=>node['aria-label']==='Group shots shorter than seconds').onchange();
  assert.equal(secondCreate.disabled,true);
  await secondCreate.onclick();
  assert.equal(imports,1);
  find(second,node=>node.textContent==='Close').onclick();
  assert.equal(second.removed,true);
  // The AD opens the same reviewed dialog, with the known source selected.
  let reference;
  importScenesFromVideo = async ref => { reference = ref; };
  const message = await runAssistantOperation({tool:'import_video_scenes',referencePath:'test/refs/source.mp4',templateShotId:'template'});
  assert.equal(reference.path,'test/refs/source.mp4');
  assert.equal(state.selectedId,'template');
  assert.ok(message.includes('preview'));
  assert.equal(imports,1); // opening the dialog never creates scenes
  assert.ok(OPERATION_TOOLS.has('import_video_scenes'));
})()`,context);
console.log('pass: split preview, seek controls, explicit creation, template selection, preserved scenes and invalidation');
