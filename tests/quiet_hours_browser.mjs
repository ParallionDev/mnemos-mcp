import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';

const [url, mode] = process.argv.slice(2);
const exe = process.env.MNEMOS_TEST_EDGE;
const profile = await mkdtemp(join(tmpdir(), 'mnemos-browser-test-'));
const child = spawn(exe, ['--headless=new', '--disable-gpu', '--no-first-run', '--disable-background-networking',
  '--disable-default-apps', '--remote-debugging-port=0', '--user-data-dir=' + profile, 'about:blank'],
{ windowsHide: true, stdio: 'ignore' });
let socket;
const waitFor = async (label, read) => {
  for (let i = 0; i < 240; i++) {
    try { const value = await read(); if (value) return value; } catch {}
    await sleep(250);
  }
  throw Error('Timed out waiting for ' + label);
};
try {
  const port = await waitFor('browser debugger', async () =>
    Number((await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n')[0]));
  const tabs = await (await fetch('http://127.0.0.1:' + port + '/json/list')).json();
  socket = new WebSocket(tabs.find(t => t.type === 'page').webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    socket.addEventListener('open', resolve, { once: true });
    socket.addEventListener('error', reject, { once: true });
  });
  let nextId = 0;
  const pending = new Map();
  const network = {};
  const exceptions = [];
  socket.addEventListener('message', event => {
    const msg = JSON.parse(event.data);
    if (msg.id) { pending.get(msg.id)?.(msg); pending.delete(msg.id); }
    if (msg.method === 'Network.responseReceived' && msg.params.type === 'Fetch') {
      const { url, status } = msg.params.response;
      network[new URL(url).pathname.split('/').at(-1)] = status;
    }
    if (msg.method === 'Runtime.exceptionThrown') {
      const err = msg.params.exceptionDetails;
      if (/\/log\/|\/shared\/room/.test(err.url || err.stackTrace?.callFrames?.[0]?.url || ''))
        exceptions.push(err.exception?.description || err.text);
    }
  });
  const call = (method, params = {}) => new Promise((resolve, reject) => {
    const id = ++nextId;
    pending.set(id, msg => msg.error ? reject(Error(JSON.stringify(msg.error))) : resolve(msg.result));
    socket.send(JSON.stringify({ id, method, params }));
  });
  const evaluate = async expression => {
    const result = await call('Runtime.evaluate', { expression, returnByValue: true });
    if (result.exceptionDetails) throw Error(result.exceptionDetails.text);
    return result.result.value;
  };
  await call('Network.enable');
  await call('Runtime.enable');
  await call('Page.navigate', { url });
  if (mode === 'running') {
    const state = await waitFor('running Dream in the timeline', () => evaluate(
      'document.querySelector("#state")?.textContent.includes("running") && document.querySelector(".ev.hour")?.innerText'));
    assert.match(state, /running/i);
    assert.equal(network['life.json'], 200);
    assert.equal(network['memories.json'], 200);
    console.log('Active Dream rendered in the header and timeline with both endpoints HTTP 200.');
  } else {
    await waitFor('Settings tab', () => evaluate('Boolean(document.querySelector("[data-tab=settings]"))'));
    await evaluate('document.querySelector("[data-tab=settings]").click()');
    const settings = await waitFor('registered Codex hours', () => evaluate(`(() => {
      const sw = document.querySelector("[data-hours-on]");
      if (sw?.getAttribute("aria-checked") !== "true") return null;
      return { text: sw.closest(".set").innerText, times: [...document.querySelectorAll("[data-hours-time]")].map(el => el.value) };
    })()`));
    assert.match(settings.text, /run Codex.*ChatGPT plan/);
    assert.match(settings.text, /Scheduled on this machine/);
    assert.deepEqual(settings.times.slice(0, 2), ['12:11', '13:12']);
    assert.equal(network['life.json'], 200);
    assert.equal(network['memories.json'], 200);
    await evaluate(`(() => {
      const input = document.querySelector("[data-hours-time=ours]");
      input.value = "13:17";
      input.dispatchEvent(new Event("input", { bubbles: true }));
      document.querySelector("[data-hours-save]").click();
    })()`);
    await waitFor('successful Settings save', () => evaluate(`(() => {
      const hour = window.__log?.life?.schedule.find(p => p.kind === "ours");
      return hour?.when?.Minute === 17 && document.querySelector("[data-hours-save]")?.disabled &&
        document.querySelector("[data-hours-on]")?.closest(".set")?.innerText.includes("Scheduled on this machine.");
    })()`));
    assert.equal(network.act, 200);
    assert.equal(await evaluate('window.__log.life.hoursRunner.runner'), 'codex');
    console.log('Settings showed all three registered Codex hours, saved 13:17 and refreshed from Task Scheduler.');
  }
  assert.deepEqual(exceptions, []);
} finally {
  socket?.close();
  child.kill();
  await sleep(500);
  await rm(profile, { recursive: true, force: true, maxRetries: 4 }).catch(() => {});
}
