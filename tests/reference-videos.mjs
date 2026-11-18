// Exercise the actual UI handlers and save path with an isolated DOM/API.
// Run: node tests/reference-controls.mjs
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
class Element {
  children = []; listeners = {}; style = {}; dataset = {};
  classList = { add() {}, remove() {} };
  appendChild(child) { this.children.push(child); return child; }
  append(...children) { this.children.push(...children); }
  setAttribute(key, value) { this[key] = value; }
  addEventListener(event, fn) { this.listeners[event] = fn; }
}
const indicator = new Element();
let saved;
const context = vm.createContext({
  document: { createElement: () => new Element(), addEventListener() {}, querySelector: () => indicator },
  setTimeout: () => 1, clearTimeout() {},
  API: {
    saveBoard: async (_, board) => {
      saved = structuredClone(board);
      return { board: saved };
    },
    uploadRef: async () => ({ path: 'uploaded.png' }),
  },
  assert,
});
vm.runInContext(fs.readFileSync(new URL('../js/app.js', import.meta.url), 'utf8'), context);
await vm.runInContext(`(async () => {
  render = () => {}; paintStale = () => {};
  updateResolvedPreview = () => {};
  state.board = {shots:[{id:'identity',castIdentityScope:'head'}]};
  const scope = castIdentityControls(state.board.shots[0]);
  const checks = scope.children[1].children.map(row => row.children[0]);
  assert.equal(checks.length,7);
  assert.deepEqual(Array.from(checks, c => c.checked),[true,true,true,false,false,false,false]);
  state.board = JSON.parse(JSON.stringify(state.board));
  checks[4].checked = true; checks[4].onchange();
  assert.deepEqual(Array.from(state.board.shots[0].castIdentityParts),['face','hair','head','clothing']);
  checks[6].checked = true; checks[6].onchange();
  assert.ok(state.board.shots[0].castIdentityParts.includes('makeup'));
  for (const check of checks) { check.checked = false; check.onchange(); }
  assert.equal(state.board.shots[0].castIdentityParts.length,0);
  const messages = [];
  toast = (message) => messages.push(message);
  state.slug = 'test';
  state.board = { videoRecreation:true, shots: [{ id: 's1', referenceVideos: [] }] };
  const ref = {path:'test/refs/motion.mp4',url:'/media/test/refs/motion.mp4',label:'motion.mp4'};
  let shot = state.board.shots[0];
  assert.equal(shotReferenceVideos(shot).children.length, 0);
  await attachShotReferences(shot, [ref]);
  shot = state.board.shots[0];
  const wrap = shotReferenceVideos(shot);
  assert.equal(wrap.children.length, 1); // attached media only; no separate upload or library controls
  const player = wrap.children[0].children[1];
  assert.equal(player.controls, true);
  assert.equal(player.src, ref.url);
  const combined = shotReferenceImages(shot);
  assert.equal(combined.children[0].className, 'reference-videos');
  assert.equal(combined.children.at(-1).className, 'ref-slot ref-slot-add');
  state.board = JSON.parse(JSON.stringify(state.board));
  await wrap.children[0].children[2].onclick();
  assert.equal(state.board.shots[0].referenceVideos.length, 0);
})()`, context);
assert.equal(saved.shots[0].referenceVideos.length, 0);
console.log('pass: unified reference panel, one Add viewpoint entry, video playback, removal and persistence');
