// Applying Storyboard AD's delete_shots and move_shots, without a server.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const source = fs.readFileSync(new URL('../js/app.js', import.meta.url), 'utf8');
const cut = (from, to) => source.slice(source.indexOf(from), source.indexOf(to));
const calls = [];
let refuse = false;
let failInsert = false;
const context = vm.createContext({
  state: {slug: 'b', selectedId: 's1', dirty: false, board: {shots: []}},
  OPERATION_TOOLS: new Set(['assemble']), BOARD_TOOLS: new Set(),
  API: {
    changeShots: async (slug, changes) => {
      if (refuse) throw new Error('rendering');
      calls.push(['change', JSON.parse(JSON.stringify(changes))]);
      return {slug, board: {}, stale: {}, summary: 'Deleted.'};
    },
    insertShots: async (slug) => {
      if (failInsert) throw new Error('busy');
      calls.push(['insert']);
      return {slug, board: {}, stale: {}, summary: 'Inserted.'};
    },
  },
  saveNow: async () => {}, setBoard() {}, render() {}, shotById: () => null, assistantShot: (s) => s,
  applyBoardEditActions: (a) => { if (a.length) calls.push(['edit', a.map((x) => x.tool)]); },
  runAssistantOperation: async (a) => { calls.push([a.tool]); return ''; }, refreshSoundtrackStatus() {},
});
vm.runInContext(cut('const ARRANGE_TOOLS', "// Storyboard AD's whole-board actions."), context);
vm.runInContext(cut('async function applyAssistantActions', 'const AD_THINKING_LINES'), context);

const actions = [
  {tool: 'delete_shots', shotIds: ['s2'], summary: 'Delete scene 2'},
  {tool: 'move_shots', shotIds: ['s4'], afterShotId: 's1'},
  {tool: 'add_shot', shot: {}, beforeShotId: 's3'},
  {tool: 'update_shot', shotId: 's1', fields: {}},
  {tool: 'assemble'},
];
refuse = true;
await assert.rejects(context.applyAssistantActions(actions));
assert.deepEqual(calls, []);                       // refused: nothing else was applied
refuse = false;
failInsert = true;
await assert.rejects(context.applyAssistantActions(actions));
failInsert = false;
await context.applyAssistantActions(actions);      // Apply again: the delete is not asked for twice
assert.deepEqual(calls, [
  ['change', [{delete: ['s2']}, {move: ['s4'], after: 's1'}]],
  ['insert'], ['edit', ['update_shot']], ['assemble'],
]);
console.log('ok');
