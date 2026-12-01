const assert = require('node:assert/strict');
const test = require('node:test');
const {harness, response} = require('./browser-fixtures.cjs');

function files(runId) {
  return response({
    files: [{
      name: runId + '.md',
      size: 12,
      url: '/api/runs/' + runId + '/files/download?path=answer.md'
    }]
  });
}

test('switching runs hides previous downloads while the selected list loads', async () => {
  const {ui, context, element} = await harness();
  const list = element('#fileList');

  context.reply = () => files('first');
  ui.createSession('thread', 'First run', 'first');
  await ui.refreshFiles();
  assert.match(list.innerHTML, /\/api\/runs\/first\/files\/download/);

  let resolveSecond;
  const second = new Promise(resolve => { resolveSecond = resolve; });
  context.reply = () => second;
  ui.createSession('thread', 'Second run', 'second');
  const pendingSecond = ui.refreshFiles();
  assert.doesNotMatch(list.innerHTML, /\/files\/download/);

  context.reply = () => files('third');
  ui.createSession('thread', 'Third run', 'third');
  await ui.refreshFiles();
  resolveSecond(files('second'));
  await pendingSecond;

  assert.match(list.innerHTML, /\/api\/runs\/third\/files\/download/);
  assert.doesNotMatch(list.innerHTML, /\/api\/runs\/(?:first|second)\//);
});

test('file downloads use the encoded URL returned by the server', async () => {
  const {ui, context, element, calls} = await harness();
  const url = '/api/runs/run/files/download?path=' + encodeURIComponent('中文 报告.md');
  context.reply = () => response({files: [{name: '中文 报告.md', size: 12, url}]});
  ui.createSession('thread', 'Read files', 'run');
  await ui.refreshFiles();

  assert.equal(calls.at(-1).url, '/api/runs/run/files');
  assert.ok(element('#fileList').innerHTML.includes('href="' + url + '"'));
});
