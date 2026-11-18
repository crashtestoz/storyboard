// Run: node tests/reference-video-library.mjs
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
}
const nodes = new Map();
const context = vm.createContext({
  document: {
    createElement: tag => new Element(tag), addEventListener() {},
    querySelector: key => { if (!nodes.has(key)) nodes.set(key, new Element('div')); return nodes.get(key); },
  },
  setTimeout: () => 1, clearTimeout() {},
  API: {
    saveBoard: async (_, board) => ({board: structuredClone(board)}),
    library: async () => ({items: []}),
  }, assert,
});
vm.runInContext(fs.readFileSync(new URL('../js/app.js', import.meta.url), 'utf8'), context);
await vm.runInContext(`(async () => {
  render = () => {}; paintStale = () => {};
  toast = message => { throw new Error(message); };
  state.slug = 'test';
  state.board = {videoRecreation:true,styleRefs: [], shots: [{id:'s1', referenceVideos:[]}]};
  let accepted;
  pickFile = async accept => { accepted = accept; return {name:'motion.MP4', type:'', size:1024}; };
  const video = {path:'test/refs/motion.MP4',url:'/media/test/refs/motion.MP4',label:'motion.MP4'};
  API.uploadRef = async () => video;
  const adding = addStyleReferences();
  await Promise.resolve();
  await $('#pickerUpload').onclick();
  await adding;
  assert.ok(accepted.includes('.mp4'));
  assert.equal(state.board.styleRefs[0].path, video.path);
  assert.equal(isVideoReference(state.board.styleRefs[0]), true);
  assert.equal(isVideoReference({path:'test/refs/portrait.png'}), false);
  let libraryKind;
  API.library = async kind => { libraryKind = kind; return {items:[{...video, project:'test',used:true,uses:['Style reference']}]}; };
  API.adoptRef = async () => video;
  const viewpoint = addShotReferenceImage(state.board.shots[0]);
  for (let i=0;i<4;i++) await Promise.resolve();
  assert.equal(libraryKind, 'visual');
  assert.equal($('#pickerGrid').children[0].children[0].tagName, 'video');
  assert.equal($('#pickerGrid').children[0].children[0].controls, true);
  assert.ok($('#pickerGrid').children[0].children[0].poster.includes('/api/video-thumbnail?'));
  state.board = JSON.parse(JSON.stringify(state.board));
  await $('#pickerGrid').children[0].children.at(-1).onclick({stopPropagation(){}});
  await viewpoint;
  assert.equal(state.board.shots[0].referenceVideos[0].path, video.path);
  assert.equal(state.board.shots[0].referenceImages, undefined);
  // Mixed image/video additions keep their media types and image hints.
  state.board.shots[0].referenceVideos = [];
  await attachShotReferences(state.board.shots[0], [video, {path:'test/refs/set.png',tag:'set',role:'environment'}]);
  assert.equal(state.board.shots[0].referenceVideos.length, 1);
  assert.equal(state.board.shots[0].referenceImages[0].tag, 'set');
  const slots = shotReferenceImages(state.board.shots[0]);
  await slots.children.at(-1).ondrop({preventDefault(){}, dataTransfer:{files:[{name:'motion.MP4',type:'',size:1024}]}});
  assert.equal(state.board.shots[0].referenceVideos.length, 2);
  const messages = [];
  toast = message => messages.push(message);
  await attachShotReferences(state.board.shots[0], [video, video]);
  assert.equal(state.board.shots[0].referenceVideos.length, 2);
  assert.ok(messages.at(-1).includes('3 reference videos'));
  const kept = state.board.shots[0].referenceVideos.length;
  state.board.videoRecreation = false;
  const regularSlots = shotReferenceImages(state.board.shots[0]);
  assert.ok(!regularSlots.children.some(child => child.className === 'reference-videos'));
  assert.equal(regularSlots.children.at(-1).children[0].children[1].textContent,'choose or drop images');
  await attachShotReferences(state.board.shots[0], [video]);
  assert.equal(state.board.shots[0].referenceVideos.length,kept);
  assert.ok(messages.at(-1).includes('Enable Video recreation'));
  state.board.videoRecreation = true;
  state.board.defaults = {model:'wan-i2v'};
  await attachShotReferences(state.board.shots[0], [video]);
  assert.equal(state.board.shots[0].referenceVideos.length, 2);
  assert.ok(messages.at(-1).includes('MiniMax H3'));
})()`, context);
console.log('pass: library accepts MP4 uploads, shows video previews, and Add viewpoint routes picked/dropped videos correctly, including mixed media and limits');
