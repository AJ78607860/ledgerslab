const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const src = fs.readFileSync("runtime/tower_assets/jarvis.js", "utf8");
const context = {isOpen: t => t.open};
vm.runInNewContext(src.slice(src.indexOf("  function watchTasks("), src.indexOf("  function watchLive(")), context);
const state = {tasks: [{project:"A", number:7, open:true}, {project:"B", number:7, open:true},
                       {project:"A", number:8, open:true}, {project:"A", number:9, open:false}]};
const select = (...args) => Array.from(context.watchTasks(state, ...args));
assert.deepEqual(select("", "A", "7"), [state.tasks[0]]);
assert.deepEqual(select("B", "A", "7"), []);
assert.deepEqual(select("", null, "7"), []);
assert.deepEqual(select("A", null, null), [state.tasks[0], state.tasks[2]]);
assert.deepEqual(select("A", "A", "9"), [state.tasks[3]]);
assert.deepEqual(select("", "A", "70"), []);

vm.runInNewContext(src.slice(src.indexOf("  function recoveryStatus("), src.indexOf("  function renderRecovery(")), context);
const receipt = {confirmed_at:100, issue_version:"2027-01-01T00:00:00Z"};
const snapshot = {observed_at:101, projects:[{name:"A", status:"connected"}]};
const task = {open:true, journal_current:true, project:"A", labels:[], updated_at:receipt.issue_version, journal:[], phase:{state:"working"}};
const status = (t={}, s={}) => context.recoveryStatus({...snapshot,...s}, {...task,...t}, receipt);
assert.match(status(), /No new signed/);
assert.match(status({labels:["needs-human"]}, {observed_at:99}), /Waiting/);
assert.match(status({labels:["needs-human"]}), /hold returned/);
assert.match(status({}, {stale:true}), /Cannot verify/);
assert.match(status({project:"B"}), /Cannot verify/);
const start = {action:"start", ts:101, verified:true, function:"build"};
assert.match(status({journal:[{...start, verified:false}, {...start, ts:99}]}), /No new signed/);
assert.match(status({journal:[start]}), /Signed start recorded for build/);
assert.match(status({journal_current:false, journal:[start]}), /unavailable/);

vm.runInNewContext(src.slice(src.indexOf("  function stageElapsed("), src.indexOf("  function watchLive(")), context);
const st = {stage:"review:1", peer:"p1", attempt:1, action:"start", ts:1000};
const fin = {stage:"review:1", peer:"p1", attempt:1, action:"review", ts:1150};
const other = {stage:"review:1", peer:"p2", attempt:1, action:"review", ts:1100};
assert.equal(context.stageElapsed([st, fin], fin, 2000), "Took 3m");
assert.equal(context.stageElapsed([st, fin], st, 2000), "");
const working = {state:"working", stage:"review:1", peer:"p1", since:1000};
assert.equal(context.stageElapsed([st], st, 1030, working), "Running 30s");
// A worker that died, a stale feed and a superseded attempt never look live.
assert.equal(context.stageElapsed([st], st, 90000, {...working, state:"stalled"}), "No outcome recorded");
assert.equal(context.stageElapsed([st], st, 1030, null), "No outcome recorded");
const second = {...st, attempt:2, ts:1500};
assert.equal(context.stageElapsed([st, second], st, 1600, {...working, since:1500}), "No outcome recorded");
assert.equal(context.stageElapsed([st, second], second, 1600, {...working, since:1500}), "Running 2m");
// Attempt numbers restart each round: a later round's result is not this start's.
const again = {...st, ts:3000}, finAgain = {...fin, ts:3060};
assert.equal(context.stageElapsed([st, again, finAgain], st, 4000, null), "No outcome recorded");
assert.equal(context.stageElapsed([st, again, finAgain], finAgain, 4000, null), "Took 1m");
assert.equal(context.stageElapsed([st, other], other, 2000), "Elapsed unknown");
assert.equal(context.stageElapsed([{...st, ts: null}], {...st, ts: null}, 2000), "Elapsed unknown");
assert.equal(context.stageElapsed([{...st, ts:0}, {...fin, ts:7300}], {...fin, ts:7300}, 9000), "Took 2h 2m");
assert.equal(context.stageElapsed([{...st, ts:0}, {...fin, ts:7190}], {...fin, ts:7190}, 9000), "Took 2h 0m");
