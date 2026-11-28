// Mock of macOS System Events for the dialog script in server/modo_mcp/dialogs.py.
// Usage: node dialogs_jxa_mock.js <script.js>
const fs = require('fs');
eval(fs.readFileSync(process.argv[2], 'utf8'));
let pressed = [], clicked = [];
function el(role, props) { return Object.assign({role: () => role}, props); }
const dialog = {
  name: () => 'Octane', subrole: () => 'AXDialog',
  entireContents: () => [el('AXStaticText', {value: () => 'Node type 33 is incompatible'}),
                          el('AXButton', {name: () => 'OK', click: () => clicked.push('OK')}),
                          el('AXButton', {name: () => '', description: () => 'Cancel', click: () => clicked.push('Cancel')})],
  actions: {byName: () => ({perform: () => {}})}
};
const main = {name: () => 'Untitled* - Modo17.1v1', subrole: () => 'AXStandardWindow',
              entireContents: () => { throw new Error('must not walk the main window'); }};
const proc = {windows: () => [main, dialog], frontmost: false};
global.Application = () => ({processes: {whose: (q) => q.unixId === 42 ? [proc] : []},
                            keyCode: (k) => pressed.push(k)});
global.delay = () => {};
const list = JSON.parse(run(['42', 'list', '', '']));
console.log(list.windows.length === 2 && list.windows[1].buttons.join() === 'OK,Cancel' && list.windows[1].texts[0].startsWith('Node') ? 'list ok' : 'list FAIL ' + JSON.stringify(list));
let r = JSON.parse(run(['42', 'close', '', 'cancel']));
console.log(r.closed && clicked[0] === 'Cancel' ? 'button ok' : 'button FAIL ' + JSON.stringify(r));
r = JSON.parse(run(['42', 'close', '', '']));
console.log(r.closed && pressed[0] === 53 && r.window.index === 1 ? 'escape ok' : 'escape FAIL ' + JSON.stringify(r));
r = JSON.parse(run(['42', 'close', '', 'Delete']));
console.log(r.error === 'no_button' ? 'no_button ok' : 'FAIL');
r = JSON.parse(run(['7', 'list', '', '']));
console.log(r.error === 'no_process' ? 'no_process ok' : 'FAIL');
proc.windows = () => [main];
r = JSON.parse(run(['42', 'close', '', '']));
console.log(r.error === 'no_dialog' ? 'no_dialog ok' : 'FAIL ' + JSON.stringify(r));
