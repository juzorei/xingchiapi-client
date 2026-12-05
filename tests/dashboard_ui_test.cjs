'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '..', 'dashboard.html'), 'utf8');
const inlineScript = html.match(/<script(?:\s[^>]*)?>([\s\S]*?)<\/script>/i)[1];
new vm.Script(inlineScript, { filename: 'dashboard.html' });
const logicSource = inlineScript.split('\n    (() => {')[0];
const context = vm.createContext({ Intl, Date, URLSearchParams });
vm.runInContext(logicSource + '\n globalThis.logic = typeof createDashboardLogic === "function" ? createDashboardLogic() : null;', context);
const logic = context.logic;
const plain = value => JSON.parse(JSON.stringify(value));

function loadJobControls({ onRequest, clipboardError = null } = {}) {
  function node() {
    let ownText = '';
    return {
      disabled: false, hidden: false, value: '', dataset: {}, children: [], attributes: {}, open: false, nodeType: 1, style: {},
      listeners: {}, parentNode: null,
      get textContent() { return ownText + this.children.map(child => child.textContent || '').join(''); },
      set textContent(value) { ownText = String(value); this.children = []; },
      get valueAsNumber() { return this.value === '' ? NaN : Number(this.value); },
      get firstElementChild() { return this.children[0] || null; },
      get nextElementSibling() {
        if (!this.parentNode) return null;
        const siblings = this.parentNode.children;
        return siblings[siblings.indexOf(this) + 1] || null;
      },
      classList: { toggle() {} },
      append(...children) { for (const child of children) child.parentNode = this; this.children.push(...children); },
      insertBefore(child, reference) {
        const index = reference ? this.children.indexOf(reference) : -1;
        child.parentNode = this;
        if (index < 0) this.children.push(child); else this.children.splice(index, 0, child);
        return child;
      },
      replaceChildren(...children) { ownText = ''; for (const child of children) child.parentNode = this; this.children = children; },
      remove() {
        if (!this.parentNode) return;
        const index = this.parentNode.children.indexOf(this);
        if (index >= 0) this.parentNode.children.splice(index, 1);
        this.parentNode = null;
      },
      contains(target) { return target === this || this.children.includes(target); },
      setAttribute(name, value) { this.attributes[name] = String(value); },
      getAttribute(name) { return this.attributes[name] ?? null; },
      removeAttribute(name) { delete this.attributes[name]; },
      addEventListener(name, listener) { (this.listeners[name] ||= []).push(listener); },
      querySelectorAll(selector) {
        const results = [];
        const attribute = /^\[([^\]]+)\]$/.exec(selector);
        if (!attribute) return results;
        const name = attribute[1];
        const datasetName = name.startsWith('data-')
          ? name.slice(5).replace(/-([a-z])/g, (_, char) => char.toUpperCase())
          : name;
        const walk = current => {
          if (Object.prototype.hasOwnProperty.call(current.attributes || {}, name)
              || Object.prototype.hasOwnProperty.call(current.dataset || {}, datasetName)) results.push(current);
          for (const child of current.children || []) walk(child);
        };
        walk(this);
        return results;
      },
      reset() {},
      click() {},
      focus() { document.activeElement = this; },
      showModal() { this.open = true; },
      close() { this.open = false; }
    };
  }
  const elements = new Map();
  for (const match of html.matchAll(/<[a-z][\w:-]*\b([^>]*\sid="([^"]+)"[^>]*)>/gi)) {
    const element = node();
    for (const attribute of match[1].matchAll(/\s([\w:-]+)="([^"]*)"/g)) {
      element.setAttribute(attribute[1], attribute[2]);
      if (['value', 'min', 'max', 'type'].includes(attribute[1])) element[attribute[1]] = attribute[2];
    }
    elements.set(match[2], element);
  }
  for (const match of html.matchAll(/<select\b([^>]*)>([\s\S]*?)<\/select>/gi)) {
    const id = /\sid="([^"]+)"/.exec(match[1]);
    if (!id || !elements.has(id[1])) continue;
    const options = Array.from(match[2].matchAll(/<option\b([^>]*)>([^<]*)<\/option>/gi));
    const selected = options.find(option => /\sselected(?:\s|=|$)/.test(option[1]));
    if (selected) {
      const value = /\bvalue="([^"]*)"/.exec(selected[1]);
      elements.get(id[1]).value = value ? value[1] : selected[2];
    }
  }
  const document = {
    hidden: true, activeElement: null, body: node(), listeners: {},
    createElement: node,
    addEventListener(name, listener) { (this.listeners[name] ||= []).push(listener); },
    getElementById(id) {
      if (!elements.has(id)) throw new Error('Неизвестная DOM-цель: ' + id);
      return elements.get(id);
    }
  };
  const requests = [], logs = [], storageWrites = [], clipboardWrites = [], downloads = [];
  const timers = new Map();
  let timerSequence = 0;
  const storage = { setItem(...args) { storageWrites.push(args); }, getItem() { return null; }, removeItem() {} };
  const location = { protocol: 'http:', hostname: '127.0.0.1', origin: 'http://127.0.0.1:8766' };
  const navigator = { clipboard: { async writeText(value) { if (clipboardError) throw clipboardError; clipboardWrites.push(value); } } };
  class FakeBlob {
    constructor(parts, options = {}) { this.parts = parts; this.type = options.type; }
  }
  class FakeOption {
    constructor(label = '', value = '') { this.textContent = String(label); this.value = String(value); }
  }
  const windowObject = {
    listeners: {}, localStorage: storage, sessionStorage: storage, isSecureContext: true,
    URL: {
      createObjectURL(blob) { downloads.push({ filename: blob.name, text: blob.parts.join('') }); return 'blob:test'; },
      revokeObjectURL() {}
    },
    setTimeout(callback, delay) { const id = ++timerSequence; timers.set(id, { callback, delay }); return id; },
    clearTimeout(id) { timers.delete(id); },
    addEventListener(name, listener) { (this.listeners[name] ||= []).push(listener); }
  };
  // Выполняем реальные объявления UI/API и привязку событий, но не boot-код refreshVisible.
  const bootAt = inlineScript.lastIndexOf('      updateClock(true); updateControls();');
  if (bootAt < 0) throw new Error('Не найдена граница запуска UI');
  const source = inlineScript.slice(0, bootAt) + '\n globalThis.jobUi = { state, accountView, bulkView, selected, jobRows, makeJobRow, updateJobRow, updateControls, updateAccountControls, createJob, openResume, submitResume, makeAccountRow, updateAccountRow, balanceSnapshot, renderAccountBalance, renderDedicated, renderBrowserStatus, loadBrowserStatus, schedulePolling, refreshVisible, stopPolling, renderDetail, detailInfo, jobExecutionMode, executionModeNames, renderAccountKeys, openCreateKeys, closeCreateKeys, submitCreateKeys, loadKeyGroups, copyKeyById, validKeyGroupsPayload, validCreatedKey, clearCreateKeysState, openEnsureKeys, closeEnsureKeys, submitEnsureKeys, loadEnsureGroups, openExportKeys, closeExportKeys, submitExportKeys, downloadTextFile, validBulkResponse, loadAccount, mergeCreatedKeys, maskCreatedKey, startSiteRefresh, stopSiteRefresh, pollSiteRefresh, requestKey, loadAccounts, ACCOUNT_DISABLED_MESSAGE };\n})();';
  const uiContext = vm.createContext({
    Intl, Date, URL, URLSearchParams, AbortController, document, location, navigator, localStorage: storage, sessionStorage: storage,
    Blob: FakeBlob, Option: FakeOption,
    window: windowObject,
    console: Object.fromEntries(['log', 'info', 'warn', 'error', 'debug'].map(method => [method, (...args) => logs.push(args)])),
    fetch(url, options) {
      const request = {
        url, method: options.method, headers: { ...options.headers }, credentials: options.credentials,
        mode: options.mode, cache: options.cache, redirect: options.redirect, signal: options.signal,
        body: options.body === undefined ? null : JSON.parse(options.body),
        fieldsAtSend: Object.fromEntries(['start-captcha-token', 'captcha-token'].map(id => [id, elements.get(id)?.value])),
        stateAtSend: JSON.stringify(uiContext.jobUi.state)
      };
      requests.push(request);
      if (!onRequest) throw new Error('Неожиданный запрос в синтетическом UI-тесте');
      return onRequest(request);
    }
  });
  vm.runInContext(source, uiContext, { filename: 'dashboard-job-controls.js', timeout: 1000 });
  return Object.assign(uiContext.jobUi, {
    elements, document, window: windowObject, requests, logs, storageWrites, clipboardWrites, downloads, location, node, timers,
    emit(target, type, event = {}) {
      for (const listener of (target.listeners && target.listeners[type]) || []) listener(event);
    },
    runTimers() {
      const batch = Array.from(timers.values());
      timers.clear();
      for (const timer of batch) timer.callback();
    },
    pendingTimers() { return timers.size; }
  });
}

for (const method of ['updateJobRow', 'updateControls']) {
  test(method + ' включает Resume для waiting при token без busy', () => {
    const ui = loadJobControls();
    const job = { id: 'synthetic-waiting', kind: 'register', status: 'waiting', total: 1, done: 0, failed: 0, waiting: 1, pending: 0, running: 0, error: null };
    const row = ui.makeJobRow(job); ui.jobRows.set(job.id, row);
    ui.state.token = 'synthetic-token'; row.resume.disabled = true;
    if (method === 'updateJobRow') ui.updateJobRow(row, job); else ui.updateControls();
    assert.equal(row.resume.disabled, false, method + ': Resume должен быть доступен для waiting');
  });

  test(method + ' блокирует Resume без token, при busy, для completed и running', () => {
    const ui = loadJobControls();
    const job = { id: 'synthetic-guards', kind: 'register', status: 'waiting', total: 1, done: 0, failed: 0, waiting: 1, pending: 0, running: 0, error: null };
    const row = ui.makeJobRow(job); ui.jobRows.set(job.id, row);
    for (const scenario of [
      { status: 'waiting', token: null, sessionBusy: false, mutationBusy: false },
      { status: 'waiting', token: 'synthetic-token', sessionBusy: true, mutationBusy: false },
      { status: 'waiting', token: 'synthetic-token', sessionBusy: false, mutationBusy: true },
      { status: 'completed', token: 'synthetic-token', sessionBusy: false, mutationBusy: false },
      { status: 'running', token: 'synthetic-token', sessionBusy: false, mutationBusy: false }
    ]) {
      Object.assign(ui.state, { token: scenario.token, sessionBusy: scenario.sessionBusy, mutationBusy: scenario.mutationBusy });
      job.status = scenario.status; row.resume.disabled = false;
      if (method === 'updateJobRow') ui.updateJobRow(row, job); else ui.updateControls();
      assert.equal(row.resume.disabled, true, method + ': ' + JSON.stringify(scenario));
    }
  });
}

// Каждый сценарий защищает контракт, обработку неизвестных данных или гонку ответов.
test('Неизвестные суммы и счётчики не превращаются в достоверный ноль', () => {
  assert.ok(logic, 'Чистая логика панели ещё не реализована');
  for (const value of [null, undefined, '', '10', NaN, Infinity, {}, []]) assert.equal(logic.numeric(value), null);
  assert.equal(logic.numeric(0), 0);
  assert.equal(logic.numeric(-0.25), -0.25);
});

test('Отчёты различают отсутствие, пустой успех, ошибку и сохранённый устаревший snapshot', () => {
  assert.ok(logic);
  const now = Date.parse('2026-11-27T12:00:00Z');
  assert.equal(logic.reportState(null, now).kind, 'unknown');
  assert.equal(logic.reportState({ data: null, error: 'нет доступа', attempted_at: '2026-11-27T12:00:00Z' }, now).kind, 'error');
  assert.equal(logic.reportState({ data: [], checked_at: '2026-11-27T11:59:00Z' }, now).kind, 'empty');
  assert.equal(logic.reportState({ data: { balance: 0 }, checked_at: '2026-11-27T11:59:00Z' }, now).kind, 'fresh');
  assert.equal(logic.reportState({ data: { balance: 5 }, checked_at: '2026-11-27T11:40:00Z' }, now).kind, 'stale');
  assert.equal(logic.reportState({ data: [], checked_at: '2026-11-27T11:59:00Z', error: 'сбой обновления' }, now).kind, 'stale');
  assert.equal(logic.reportState({ data: {}, checked_at: null }, now).kind, 'stale');
  assert.equal(logic.reportState({ data: {}, checked_at: '2026-11-28T00:00:00Z' }, now).kind, 'stale');
});

test('Стоимость Today и Last30d берётся из записи конкретного ключа без наследования', () => {
  assert.ok(logic);
  const stats = JSON.parse('{"7":{"today_actual_cost":0,"total_actual_cost":12.5},"8":{"today_actual_cost":4,"total_actual_cost":20}}');
  assert.deepEqual(plain(logic.keyCosts(stats, 7)), { today: 0, last30: 12.5 });
  assert.deepEqual(plain(logic.keyCosts(stats, 9)), { today: null, last30: null });
  assert.deepEqual(plain(logic.keyCosts(stats, '__proto__')), { today: null, last30: null });
});

test('Периоды включают текущий день и корректно переходят границу месяца', () => {
  assert.ok(logic);
  assert.deepEqual(plain(logic.dateRange('today', '2026-03-01')), { start_date: '2026-03-01', end_date: '2026-03-01' });
  assert.deepEqual(plain(logic.dateRange('7', '2026-03-01')), { start_date: '2026-02-23', end_date: '2026-03-01' });
  assert.deepEqual(plain(logic.dateRange('30', '2026-03-01')), { start_date: '2026-01-31', end_date: '2026-03-01' });
});

test('Запрос usage сохраняет billing_type=0, key scope и только разрешённые фильтры', () => {
  assert.ok(logic);
  const result = logic.usageRequest({ email: 'a+b@example.test', start_date: '2026-11-01', end_date: '2026-11-27', page: 2, page_size: 25, api_key_id: '7', model: 'model-<x>', group_id: '0', request_type: 'ws_v2', billing_type: '0', billing_mode: 'token', injected: 'ignored' });
  assert.equal(result.error, '');
  assert.deepEqual(plain(result.body), { email: 'a+b@example.test', start_date: '2026-11-01', end_date: '2026-11-27', page: 2, page_size: 25, timezone: 'UTC', api_key_id: 7, model: 'model-<x>', group_id: 0, request_type: 'ws_v2', billing_type: 0, billing_mode: 'token' });
  assert.equal(Object.hasOwn(logic.usageRequest({ email: 'a@b.test', start_date: '2026-11-27', end_date: '2026-11-27', api_key_id: '' }).body, 'api_key_id'), false);
});

test('Usage допускает 93 включительных дня и отклоняет 94, перевёрнутые и невозможные даты', () => {
  assert.ok(logic);
  const base = { email: 'a@b.test', start_date: '2026-08-27', end_date: '2026-11-27' };
  assert.equal(logic.usageRequest(base).error, '');
  for (const changes of [{ start_date: '2026-08-26' }, { start_date: '2026-11-28' }, { start_date: '2026-02-30' }, { end_date: '' }, { api_key_id: 'abc' }, { page: -1 }, { request_type: 'anything' }, { billing_type: 2 }, { billing_mode: 'other' }]) {
    const result = logic.usageRequest({ ...base, ...changes });
    assert.ok(result.error, JSON.stringify(changes));
    assert.equal(result.body, null);
  }
});

test('Ответы другого аккаунта, старого запроса или предыдущего ключа отбрасываются', () => {
  assert.ok(logic);
  const current = { email: 'new@example.test', accountVersion: 4, version: 9, keyId: 8 };
  assert.equal(logic.isCurrentRequest({ ...current }, current), true);
  assert.equal(logic.isCurrentRequest({ ...current, email: 'old@example.test' }, current), false);
  assert.equal(logic.isCurrentRequest({ ...current, accountVersion: 3 }, current), false);
  assert.equal(logic.isCurrentRequest({ ...current, version: 8 }, current), false);
  assert.equal(logic.isCurrentRequest({ ...current, keyId: 7 }, current), false);
});

test('Pagination с неизвестным total не выдаёт пустую страницу за последнюю', () => {
  assert.ok(logic);
  assert.deepEqual(plain(logic.usagePagination({ page: 1, page_size: 25, total: null, items: Array(25).fill({}) })), { previous: false, next: true, total: null });
  assert.deepEqual(plain(logic.usagePagination({ page: 2, page_size: 25, total: 26, items: [{}] })), { previous: true, next: false, total: 26 });
  assert.deepEqual(plain(logic.usagePagination({ page: 2, page_size: 25, total: null, items: [] })), { previous: true, next: false, total: null });
});

test('График использует только реальные числовые точки, сохраняя нули и пробелы в ряду', () => {
  assert.ok(logic);
  const rows = [{ date: '2026-11-25', actual_cost: 0 }, { date: '2026-11-26', actual_cost: null }, { date: '2026-11-27', actual_cost: 12 }];
  const result = logic.trendGeometry(rows, 'actual_cost');
  assert.equal(result.points.length, 2);
  assert.equal(result.segments.length, 2);
  assert.equal(result.points[0].value, 0);
  assert.equal(result.points[1].value, 12);
  assert.equal(logic.trendGeometry([{ date: '2026-11-27', actual_cost: null }], 'actual_cost').points.length, 0);
});

test('Usage проверяет аккаунт, страницу и размер ответа до отображения', () => {
  const request = { email: 'new@example.test', page: 2, page_size: 25, start_date: '2026-11-01', end_date: '2026-11-27', api_key_id: 7 };
  const response = { email: request.email, filters: { api_key_id: 7 }, usage: { items: [], total: null, page: 2, page_size: 25 } };
  assert.equal(logic.validateUsageResponse(response, request), '');
  for (const changes of [{ email: 'old@example.test' }, { usage: { ...response.usage, page: 1 } }, { usage: { ...response.usage, page_size: 50 } }, { usage: { ...response.usage, items: null } }, { usage: { ...response.usage, total: -1 } }, { usage: { ...response.usage, items: [null] } }]) {
    assert.ok(logic.validateUsageResponse({ ...response, ...changes }, request));
  }
});

test('Usage отклоняет неверный scope фильтров, сохраняя нулевые коды и частичные ошибки', () => {
  const request = { email: 'a@b.test', page: 1, page_size: 25, api_key_id: 7, billing_type: 0, group_id: 0 };
  const response = { email: request.email, filters: { api_key_id: 7, billing_type: 0, group_id: 0 }, usage: { items: [], total: null, page: 1, page_size: 25 }, stats: null, trend: [], models: [], groups: [], errors: { usage: 'Ошибка отчёта', stats: 'Ошибка сводки' } };
  assert.equal(logic.validateUsageResponse(response, request), '');
  assert.ok(logic.validateUsageResponse({ ...response, filters: { ...response.filters, api_key_id: 8 } }, request));
  assert.ok(logic.validateUsageResponse({ ...response, filters: { ...response.filters, billing_type: 1 } }, request));
  assert.ok(logic.validateUsageResponse({ ...response, filters: { ...response.filters, group_id: 9 } }, request));
  assert.ok(logic.validateUsageResponse({ ...response, filters: { api_key_id: 7 } }, { ...request, api_key_id: undefined }));
});

test('Подтверждённая задача лотереи блокирует пересекающийся набор до завершения', () => {
  assert.equal(logic.hasPendingLottery([['a@b.test']], ['a@b.test']), true);
  assert.equal(logic.hasPendingLottery([['a@b.test']], ['c@d.test']), false);
  assert.equal(logic.hasPendingLottery([['a@b.test']], null), true);
  assert.equal(logic.hasPendingLottery([null], ['c@d.test']), true);
  assert.equal(logic.hasPendingLottery([], ['a@b.test']), false);
  assert.equal(logic.hasPendingLottery([null], []), false);
});

test('Лотерея создаёт минимальный body и запрещает повтор при pending', () => {
  assert.ok(logic);
  assert.deepEqual(plain(logic.lotteryRequest(null)), { kind: 'lottery' });
  assert.deepEqual(plain(logic.lotteryRequest(['a@b.test', 'a@b.test', 'c@d.test'])), { kind: 'lottery', emails: ['a@b.test', 'c@d.test'] });
  assert.equal(logic.lotteryBlocked({ lottery_pending: true, lottery_tickets: 2 }), true);
  assert.equal(logic.lotteryBlocked({ lottery_pending: false, lottery_tickets: 0 }), true);
  assert.equal(logic.lotteryBlocked({ lottery_pending: false, lottery_tickets: null }), false);
});

function jobResponse(status = 202) {
  return { ok: status < 400, status, async json() { return status < 400 ? { id: 'synthetic-job' } : { error: 'Синтетическая ошибка отправки' }; } };
}
function jsonResponse(data, status = 200) {
  return { ok: status < 400, status, async json() { return data; } };
}
function browserStatusResponse() {
  return jsonResponse({ execution_mode: 'browser', engine: 'camoufox', status: 'ready', active_contexts: 1 });
}
function dashboardRouter() {
  return request => {
    const url = new URL(request.url);
    if (url.pathname === '/api/session') return jsonResponse({ token: 'synthetic-csrf' });
    if (url.pathname === '/api/browser/status') return browserStatusResponse();
    if (url.pathname === '/api/jobs') return jsonResponse({ items: [] });
    if (url.pathname === '/api/accounts') return jsonResponse({ items: [], total: 0, page: 1, page_size: 25 });
    const resume = url.pathname.match(/^\/api\/jobs\/([^/]+)\/resume$/);
    if (resume) return jsonResponse({ id: resume[1] });
    throw new Error('Неожиданный запрос: ' + request.url);
  };
}
async function settle() {
  for (let index = 0; index < 8; index += 1) await Promise.resolve();
}
function prepareMutation(ui, action, token) {
  ui.state.token = 'synthetic-csrf';
  ui.elements.get('execution-mode').value = 'http';
  ui.elements.get('mail-name').value = 'mailtm'; ui.elements.get('target').value = 'all';
  const fieldId = action === 'start' ? 'start-captcha-token' : 'captcha-token';
  // Вход start существует в RED как DOM-double; отдельный тест проверяет реальную HTML-разметку.
  if (!ui.elements.has(fieldId)) ui.elements.set(fieldId, ui.node());
  if (action === 'resume') ui.openResume('synthetic-job');
  const input = ui.elements.get(fieldId); input.value = token;
  return input;
}
function runMutation(ui, action) {
  return action === 'start' ? ui.createJob('register') : ui.submitResume({ preventDefault() {} });
}
function assertNoTokenRetention(ui, token) {
  assert.equal(JSON.stringify(ui.state).includes(token), false, 'CAPTCHA не должна попадать в UI state');
  assert.deepEqual(ui.storageWrites, [], 'CAPTCHA не должна попадать в storage');
  assert.deepEqual(ui.logs, [], 'CAPTCHA не должна попадать в logs');
}

test('Start и Resume имеют необязательные password-поля с label, helper и maxlength 16384', () => {
  const ui = loadJobControls();
  for (const id of ['start-captcha-token', 'captcha-token']) {
    const input = ui.elements.get(id); assert.ok(input, 'Отсутствует поле ' + id);
    assert.equal(input.getAttribute('type'), 'password');
    assert.equal(input.getAttribute('maxlength'), '16384');
    assert.equal(input.getAttribute('autocomplete'), 'off');
    assert.equal(input.getAttribute('name'), null, 'Секрет не должен попасть в native form/URL');
    assert.match(html, new RegExp('<label\\s+for="' + id + '"'));
    for (const helper of input.getAttribute('aria-describedby').split(/\s+/)) assert.ok(ui.elements.has(helper), helper);
  }
});

for (const action of ['start', 'resume']) {
  test(action + ' отправляет ручной CAPTCHA token один раз и очищает поле до реального api/fetch', async () => {
    let release;
    const ui = loadJobControls({ onRequest: () => new Promise(resolve => { release = resolve; }) });
    const token = 'manual-' + action + '-one-use', input = prepareMutation(ui, action, token);
    const pending = runMutation(ui, action);
    const request = ui.requests[0];
    // Сначала завершаем синтетический pending request, затем оцениваем состояние в момент fetch.
    if (release) release(jobResponse());
    await pending;
    assert.equal(ui.requests.length, 1);
    assert.equal(request.body.captcha_token, token);
    assert.equal(request.fieldsAtSend[action === 'start' ? 'start-captcha-token' : 'captcha-token'], '');
    assert.equal(request.stateAtSend.includes(token), false);
    assert.equal(input.value, '');
    assert.equal(request.url, 'http://127.0.0.1:8766/api/jobs' + (action === 'resume' ? '/synthetic-job/resume' : ''));
    assert.equal(request.method, 'POST');
    assert.equal(request.headers['X-CSRF-Token'], 'synthetic-csrf');
    assert.equal(request.credentials, 'same-origin'); assert.equal(request.mode, 'same-origin');
    assert.equal(request.cache, 'no-store'); assert.equal(request.redirect, 'error');
    if (action === 'start') assert.deepEqual(request.body, { kind: 'register', execution_mode: 'http', workers: 1, interval: 1, max_attempts: 3, mail_name: 'mailtm', count: 1, captcha_token: token });
    else assert.deepEqual(request.body, { captcha_token: token });
    assertNoTokenRetention(ui, token);
  });

  test(action + ' при пустом поле не включает captcha_token в настоящий request body', async () => {
    for (const value of ['', '   ']) {
      const ui = loadJobControls({ onRequest: () => jobResponse() });
      const input = prepareMutation(ui, action, value); await runMutation(ui, action);
      assert.equal(ui.requests.length, 1);
      assert.equal(Object.hasOwn(ui.requests[0].body, 'captcha_token'), false);
      assert.equal(input.value, '');
    }
  });

  test(action + ' после ошибки не восстанавливает и не повторяет CAPTCHA token', async () => {
    const ui = loadJobControls({ onRequest: () => jobResponse(503) });
    const token = 'manual-' + action + '-failed', input = prepareMutation(ui, action, token);
    await runMutation(ui, action); await Promise.resolve();
    assert.equal(ui.requests.length, 1, 'Не должно быть автоматического повтора');
    assert.equal(ui.requests[0].fieldsAtSend[action === 'start' ? 'start-captcha-token' : 'captcha-token'], '');
    assert.equal(input.value, ''); assertNoTokenRetention(ui, token);
    assert.equal(ui.state.mutationBusy, false); assert.equal(ui.state.resumeBusy, false);
    await runMutation(ui, action);
    assert.equal(ui.requests.length, 2, 'Следующая попытка должна быть только явной');
    assert.equal(Object.hasOwn(ui.requests[1].body, 'captcha_token'), false, 'Новая явная попытка не переиспользует старый token');
  });

  test(action + ' guards блокируют отправку и чтение поля без CSRF или при busy', async () => {
    for (const guard of [{ token: null }, { sessionBusy: true }, { mutationBusy: true }, ...(action === 'resume' ? [{ resumeBusy: true }] : [])]) {
      const ui = loadJobControls();
      const token = 'manual-' + action + '-guarded', input = prepareMutation(ui, action, token);
      Object.assign(ui.state, guard); await runMutation(ui, action);
      assert.equal(ui.requests.length, 0, JSON.stringify(guard));
      assert.equal(input.value, token, 'Guard должен сработать до извлечения одноразового значения');
      assertNoTokenRetention(ui, token);
    }
  });

  test(action + ' принимает 16384 символа и очищает, но не отправляет превышение лимита', async () => {
    const accepted = loadJobControls({ onRequest: () => jobResponse() });
    prepareMutation(accepted, action, 'x'.repeat(16384)); await runMutation(accepted, action);
    assert.equal(accepted.requests.length, 1);
    assert.equal(accepted.requests[0].body.captcha_token?.length, 16384);
    const rejected = loadJobControls();
    const input = prepareMutation(rejected, action, 'x'.repeat(16385)); await runMutation(rejected, action);
    assert.equal(rejected.requests.length, 0); assert.equal(input.value, '');
    assert.equal(input.getAttribute('aria-invalid'), 'true');
  });
}

test('Browser start скрывает и очищает ручной CAPTCHA token, не добавляя его в body', async () => {
  const ui = loadJobControls({ onRequest: () => jobResponse() });
  ui.state.token = 'synthetic-csrf';
  ui.elements.get('execution-mode').value = 'browser';
  ui.elements.get('mail-name').value = 'mailtm';
  ui.elements.get('start-captcha-token').value = 'browser-manual-secret';
  await ui.createJob('register');
  assert.equal(ui.requests.length, 1);
  assert.equal(ui.requests[0].body.execution_mode, 'browser');
  assert.equal(Object.hasOwn(ui.requests[0].body, 'captcha_token'), false);
  assert.equal(ui.requests[0].fieldsAtSend['start-captcha-token'], '');
  assert.equal(ui.elements.get('start-captcha-token').value, '');
  assert.equal(ui.elements.get('start-captcha-field').hidden, true);
  assert.equal(ui.elements.get('start-captcha-token').disabled, true);
});

test('Browser Resume использует saved mode, не читает ручной token и доступен для waiting job', async () => {
  const ui = loadJobControls({ onRequest: () => jobResponse() });
  ui.state.token = 'synthetic-csrf';
  ui.state.jobs = [{ id: 'synthetic-job', status: 'waiting', execution_mode: 'browser' }];
  ui.elements.get('execution-mode').value = 'http';
  ui.openResume('synthetic-job');
  assert.equal(ui.elements.get('captcha-field').hidden, true);
  assert.equal(ui.elements.get('captcha-token').disabled, true);
  ui.elements.get('captcha-token').value = 'browser-resume-secret';
  await ui.submitResume({ preventDefault() {} });
  assert.equal(ui.requests.length, 1);
  assert.deepEqual(ui.requests[0].body, {});
  assert.equal(ui.requests[0].fieldsAtSend['captcha-token'], '');
  assert.equal(ui.elements.get('captcha-token').value, '');
});

test('Browser runtime опрашивается и отображается при HTTP в форме и активном browser job', async () => {
  const ui = loadJobControls({ onRequest: dashboardRouter() });
  ui.document.hidden = false;
  ui.state.token = 'synthetic-csrf';
  ui.state.jobs = [{ id: 'browser-job', kind: 'register', status: 'running', execution_mode: 'browser', total: 1, done: 0, failed: 0, waiting: 0, pending: 0, running: 1 }];
  ui.state.jobsLoaded = true;
  ui.elements.get('execution-mode').value = 'browser';
  ui.state.jobsDue = Date.now() + 60000;
  ui.state.accountsDue = Date.now() + 60000;
  ui.state.browserDue = 0;
  ui.schedulePolling();
  assert.notEqual(ui.state.pollTimer, null);
  ui.runTimers();
  await settle();
  assert.equal(ui.state.browserStatus.status, 'ready');

  ui.elements.get('execution-mode').value = 'http';
  ui.emit(ui.elements.get('execution-mode'), 'change');
  ui.state.browserDue = 0;
  ui.runTimers();
  await settle();

  const statusRequests = ui.requests.filter(request => new URL(request.url).pathname === '/api/browser/status');
  assert.equal(statusRequests.length, 2, 'статус должен опрашиваться независимо от режима новой задачи');
  assert.match(ui.elements.get('browser-status').textContent, /готов/);
  assert.doesNotMatch(ui.elements.get('browser-status').textContent, /не используется/);
  assert.notEqual(ui.state.pollTimer, null, 'polling не должен останавливаться при HTTP в форме');
  assert.ok(ui.pendingTimers() > 0);
});

test('Смена mode очищает Start CAPTCHA и не меняет saved mode в Resume', async () => {
  const ui = loadJobControls({ onRequest: dashboardRouter() });
  ui.state.token = 'synthetic-csrf';
  ui.state.jobs = [
    { id: 'browser-job', status: 'waiting', execution_mode: 'browser' },
    { id: 'http-job', status: 'waiting', execution_mode: 'http' }
  ];
  ui.elements.get('execution-mode').value = 'browser';
  ui.elements.get('start-captcha-token').value = 'start-secret';
  ui.emit(ui.elements.get('execution-mode'), 'change');
  assert.equal(ui.elements.get('start-captcha-token').value, '', 'Browser mode очищает Start CAPTCHA');
  assert.equal(ui.elements.get('start-captcha-field').hidden, true);
  assert.equal(ui.elements.get('start-captcha-token').disabled, true);

  ui.elements.get('execution-mode').value = 'http';
  ui.elements.get('start-captcha-token').value = 'http-secret';
  ui.emit(ui.elements.get('execution-mode'), 'change');
  assert.equal(ui.elements.get('start-captcha-field').hidden, false);
  assert.equal(ui.elements.get('start-captcha-token').disabled, false);

  ui.openResume('browser-job');
  assert.equal(ui.elements.get('captcha-field').hidden, true);
  assert.match(ui.elements.get('resume-help').textContent, /Browser-задачи/);
  ui.elements.get('execution-mode').value = 'browser';
  ui.emit(ui.elements.get('execution-mode'), 'change');
  ui.elements.get('execution-mode').value = 'http';
  ui.emit(ui.elements.get('execution-mode'), 'change');
  assert.equal(ui.elements.get('captcha-field').hidden, true, 'saved browser mode не зависит от формы');
  assert.equal(ui.elements.get('captcha-token').value, '');
  await ui.submitResume({ preventDefault() {} });
  const resumes = ui.requests.filter(request => /\/resume$/.test(new URL(request.url).pathname));
  assert.equal(resumes.length, 1);
  assert.deepEqual(resumes[0].body, {});
  assert.equal(resumes[0].url, 'http://127.0.0.1:8766/api/jobs/browser-job/resume');

  ui.openResume('http-job');
  assert.equal(ui.elements.get('captcha-field').hidden, false);
  assert.match(ui.elements.get('resume-help').textContent, /HTTP-задачи/);
  ui.elements.get('captcha-token').value = 'http-resume-token';
  await ui.submitResume({ preventDefault() {} });
  const httpResume = ui.requests.filter(request => /\/resume$/.test(new URL(request.url).pathname))[1];
  assert.equal(httpResume.body.captcha_token, 'http-resume-token');
});

test('visibilitychange и pagehide останавливают polling, видимость возобновляет его', async () => {
  const ui = loadJobControls({ onRequest: dashboardRouter() });
  ui.document.hidden = false;
  ui.state.token = 'synthetic-csrf';
  ui.state.jobs = [{ id: 'browser-job', kind: 'register', status: 'running', execution_mode: 'browser', total: 1, done: 0, failed: 0, waiting: 0, pending: 0, running: 1 }];
  ui.state.jobsLoaded = true;
  ui.elements.get('execution-mode').value = 'http';
  ui.state.jobsDue = Date.now() + 60000;
  ui.state.accountsDue = Date.now() + 60000;
  ui.state.browserDue = Date.now() + 60000;
  ui.schedulePolling();
  assert.notEqual(ui.state.pollTimer, null);

  ui.elements.get('start-captcha-token').value = 'hidden-start-secret';
  ui.elements.get('captcha-token').value = 'hidden-resume-secret';
  ui.document.hidden = true;
  ui.emit(ui.document, 'visibilitychange');
  assert.equal(ui.state.pollTimer, null);
  assert.equal(ui.pendingTimers(), 0);
  assert.equal(ui.elements.get('start-captcha-token').value, '');
  assert.equal(ui.elements.get('captcha-token').value, '');

  const beforeVisible = ui.requests.filter(request => new URL(request.url).pathname === '/api/browser/status').length;
  ui.document.hidden = false;
  ui.emit(ui.document, 'visibilitychange');
  await settle();
  const afterVisible = ui.requests.filter(request => new URL(request.url).pathname === '/api/browser/status').length;
  assert.ok(afterVisible > beforeVisible, 'возврат видимости опрашивает runtime даже при HTTP в форме');
  assert.notEqual(ui.state.pollTimer, null, 'polling возобновлён');
  assert.ok(ui.pendingTimers() > 0);

  ui.elements.get('start-captcha-token').value = 'pagehide-start-secret';
  ui.elements.get('captcha-token').value = 'pagehide-resume-secret';
  ui.state.token = 'synthetic-csrf';
  ui.emit(ui.window, 'pagehide');
  assert.equal(ui.state.pollTimer, null);
  assert.equal(ui.pendingTimers(), 0);
  assert.equal(ui.state.token, null);
  assert.equal(ui.elements.get('start-captcha-token').value, '');
  assert.equal(ui.elements.get('captcha-token').value, '');

  const beforeShow = ui.requests.filter(request => new URL(request.url).pathname === '/api/browser/status').length;
  ui.document.hidden = false;
  ui.emit(ui.window, 'pageshow', { persisted: true });
  await settle();
  const afterShow = ui.requests.filter(request => new URL(request.url).pathname === '/api/browser/status').length;
  assert.ok(afterShow > beforeShow, 'pageshow возобновляет runtime polling');
  assert.equal(ui.state.token, 'synthetic-csrf');
  assert.notEqual(ui.state.pollTimer, null);
});

test('Очередь и details показывают сохранённый execution_mode', () => {
  const ui = loadJobControls();
  const base = { id: 'job-browser', kind: 'register', status: 'waiting', total: 1, done: 0, failed: 0, waiting: 1, pending: 0, running: 0 };
  const browserRow = ui.makeJobRow({ ...base, execution_mode: 'browser' });
  ui.updateJobRow(browserRow, { ...base, execution_mode: 'browser' });
  assert.equal(browserRow.mode.textContent, 'Browser');
  const httpRow = ui.makeJobRow({ ...base, id: 'job-http', execution_mode: 'http' });
  ui.updateJobRow(httpRow, { ...base, id: 'job-http', execution_mode: 'http' });
  assert.equal(httpRow.mode.textContent, 'HTTP');
  const legacyRow = ui.makeJobRow(base);
  ui.updateJobRow(legacyRow, base);
  assert.equal(legacyRow.mode.textContent, 'HTTP', 'job без сохранённого поля трактуется как HTTP');
  assert.ok(ui.detailInfo({ ...base, execution_mode: 'browser' }).includes('Режим: Browser'));
  ui.renderDetail({ ...base, execution_mode: 'browser', items: [] });
  const summary = ui.elements.get('detail-summary').children.map(child => child.textContent);
  assert.ok(summary.includes('Режим: Browser'));
});

function copyTableSetup(ui) {
  ui.state.token = 'synthetic-csrf';
  ui.accountView.email = 'a@example.invalid';
  ui.accountView.data = {
    account: { email: 'a@example.invalid' },
    reports: {
      keys: { data: [{ id: 7, name: 'primary', group_id: 17, key_masked: 'sk-abc…', status: 'active' }] },
      key_usage: { data: { stats: {} } }
    }
  };
  ui.elements.get('account-dialog').open = true;
  ui.renderAccountKeys();
  ui.updateAccountControls();
  return ui.elements.get('account-keys').querySelectorAll('[data-copy-key]')[0];
}

test('Копирование из таблицы: label, toast и timeout 120000', async () => {
  let release;
  const ui = loadJobControls({ onRequest: () => new Promise(resolve => { release = resolve; }) });
  const copy = copyTableSetup(ui);
  assert.ok(copy);
  ui.emit(copy, 'click');
  assert.equal(copy.textContent, 'Копируем…');
  assert.equal(copy.disabled, true);
  assert.match(ui.elements.get('account-toast').textContent, /Запрашиваем ключ/);
  assert.ok(Array.from(ui.timers.values()).some(timer => timer.delay === 120000));
  release(jsonResponse({ api_key: 'sk-full-secret' }));
  await settle();
  await settle();
  assert.equal(copy.textContent, 'Скопировано');
  assert.match(ui.elements.get('account-toast').textContent, /Ключ скопирован/);
  assert.doesNotMatch(ui.elements.get('account-toast').textContent, /sk-full-secret/);
  assert.doesNotMatch(ui.elements.get('account-keys').textContent, /sk-full-secret/);
  assert.ok(Array.from(ui.timers.values()).some(timer => timer.delay === 2000));
  ui.runTimers();
  await settle();
  assert.equal(copy.textContent, 'Копировать');
});

test('Clipboard-ошибка показывает toast, возвращает label и предлагает Показать', async () => {
  const ui = loadJobControls({
    onRequest: () => jsonResponse({ api_key: 'sk-full-secret' }),
    clipboardError: new Error('Document is not focused')
  });
  const copy = copyTableSetup(ui);
  ui.emit(copy, 'click');
  await settle();
  assert.equal(copy.textContent, 'Копировать');
  assert.equal(ui.elements.get('account-toast-error').hidden, false);
  assert.match(ui.elements.get('account-toast-error-text').textContent, /Показать/);
  assert.equal(ui.elements.get('account-toast-reveal').hidden, false);
  assert.doesNotMatch(ui.elements.get('account-toast-error-text').textContent, /sk-full-secret/);
  assert.doesNotMatch(ui.elements.get('account-keys').textContent, /sk-full-secret/);
  assert.equal(ui.requests.length, 1);
  await settle();
  assert.equal(ui.requests.length, 1, 'clipboard-ошибка не повторяется автоматически');
});

test('Показать ключ использует timeout 120000', async () => {
  const ui = loadJobControls({ onRequest: () => new Promise(() => {}) });
  ui.state.token = 'synthetic-csrf';
  ui.state.keyEmail = 'a@example.invalid';
  ui.state.keyId = 7;
  ui.elements.get('key-dialog').open = true;
  void ui.requestKey();
  await Promise.resolve();
  const delays = Array.from(ui.timers.values()).map(timer => timer.delay);
  assert.ok(delays.includes(120000), JSON.stringify(delays));
});

test('Таблица ключей копирует через явный reveal, не показывая полный ключ', async () => {
  const ui = loadJobControls({ onRequest: request => {
    const url = new URL(request.url);
    if (url.pathname === '/api/accounts/key') return jsonResponse({ api_key: 'sk-full-secret' });
    throw new Error('Неожиданный запрос: ' + request.url);
  }});
  assert.equal(ui.elements.get('mail-name').value, 'tinyhost');
  ui.state.token = 'synthetic-csrf';
  ui.accountView.email = 'a@example.invalid';
  ui.accountView.data = {
    account: { email: 'a@example.invalid' },
    reports: {
      keys: { data: [{ id: 7, name: 'primary', group_id: 17, key_masked: 'sk-abc…', status: 'active' }] },
      key_usage: { data: { stats: {} } }
    }
  };
  ui.elements.get('account-dialog').open = true;
  ui.renderAccountKeys();
  ui.updateAccountControls();
  const copy = ui.elements.get('account-keys').querySelectorAll('[data-copy-key]')[0];
  assert.ok(copy, 'Кнопка копирования не отрендерена');
  assert.equal(copy.disabled, false);
  ui.emit(copy, 'click');
  await settle();
  assert.equal(ui.requests.length, 1);
  assert.equal(ui.requests[0].url, 'http://127.0.0.1:8766/api/accounts/key');
  assert.deepEqual(ui.requests[0].body, { email: 'a@example.invalid', key_id: 7 });
  assert.deepEqual(ui.clipboardWrites, ['sk-full-secret']);
  assert.match(ui.elements.get('account-key-copy-status').textContent, /скопирован/);
  assert.doesNotMatch(ui.elements.get('account-keys').textContent, /sk-full-secret/);
  assert.match(ui.elements.get('account-keys').textContent, /Показать/);
  ui.accountView.copyBusy = true;
  ui.updateAccountControls();
  assert.equal(copy.disabled, true);
  ui.emit(copy, 'click');
  await settle();
  assert.equal(ui.requests.length, 1, 'busy guard не должен повторять запрос');
});

test('Диалог создания ключей загружает группы, создаёт последовательно и очищает секреты', async () => {
  const created = [
    { id: 1, name: 'zcode-1', group_id: 17, key: 'sk-created-one', quota: 12.5 },
    { id: 2, name: 'zcode-2', group_id: 17, key: 'sk-created-two' }
  ];
  const ui = loadJobControls({ onRequest: request => {
    const url = new URL(request.url);
    if (url.pathname === '/api/accounts/key-groups') return jsonResponse({ groups: [{ id: 17, name: 'GPT公益' }] });
    if (url.pathname === '/api/accounts/keys/create') return jsonResponse({ email: 'a@example.invalid', created, error: null, uncertain: false });
    if (url.pathname === '/api/accounts/detail') return jsonResponse({ account: { email: 'a@example.invalid' }, reports: {} });
    throw new Error('Неожиданный запрос: ' + request.url);
  }});
  ui.state.token = 'synthetic-csrf';
  ui.accountView.email = 'a@example.invalid';
  ui.elements.get('account-dialog').open = true;
  ui.openCreateKeys();
  await settle();
  assert.equal(ui.elements.get('create-keys-group').children.length, 2);
  assert.equal(ui.elements.get('create-keys-group').value, '');
  ui.elements.get('create-keys-group').value = '17';
  ui.elements.get('create-keys-count').value = '2';
  ui.elements.get('create-keys-quota').value = '0';
  ui.elements.get('create-keys-prefix').value = 'zcode';
  await ui.submitCreateKeys({ preventDefault() {} });
  await settle();
  const createRequest = ui.requests.find(request => new URL(request.url).pathname === '/api/accounts/keys/create');
  assert.deepEqual(createRequest.body, { email: 'a@example.invalid', count: 2, group_id: 17, quota: 0, name_prefix: 'zcode' });
  assert.equal(ui.elements.get('create-keys-results').children.length, 2);
  assert.deepEqual(
    ui.elements.get('create-keys-results').children.map(box => box.children[1].value),
    ['sk-created-one', 'sk-created-two']
  );
  assert.doesNotMatch(ui.elements.get('create-keys-results').textContent, /sk-created-one/);
  assert.match(ui.elements.get('create-keys-results').textContent, /Лимит: 12,5/);
  assert.match(ui.elements.get('create-keys-results').textContent, /Без лимита/);
  assert.match(ui.elements.get('create-keys-status').textContent, /Создано ключей: 2/);
  assert.equal(ui.accountView.createKeysBusy, false);
  assert.equal(ui.elements.get('create-keys-submit').disabled, false);
  assert.deepEqual(ui.logs, []);
  assert.equal(JSON.stringify(ui.accountView).includes('sk-created-one'), false);
  assert.deepEqual(ui.storageWrites, []);
  ui.closeCreateKeys();
  assert.equal(ui.elements.get('create-keys-results').children.length, 0);
  assert.equal(ui.elements.get('create-keys-dialog').open, false);
});

test('api использует 600000 мс для keys/create, 120000 для key-groups и 15000 по умолчанию', async () => {
  const pending = () => new Promise(() => {});
  const groupsUi = loadJobControls({ onRequest: pending });
  groupsUi.state.token = 'synthetic-csrf';
  groupsUi.accountView.email = 'a@example.invalid';
  groupsUi.elements.get('create-keys-dialog').open = true;
  void groupsUi.loadKeyGroups();
  await Promise.resolve();
  const groupsDelays = Array.from(groupsUi.timers.values()).map(timer => timer.delay);
  assert.ok(groupsDelays.includes(120000), JSON.stringify(groupsDelays));

  const createUi = loadJobControls({ onRequest: pending });
  createUi.state.token = 'synthetic-csrf';
  createUi.accountView.email = 'a@example.invalid';
  createUi.accountView.keyGroups = [{ id: 17, name: 'G' }];
  createUi.elements.get('account-dialog').open = true;
  createUi.elements.get('create-keys-dialog').open = true;
  createUi.elements.get('create-keys-group').value = '17';
  createUi.elements.get('create-keys-count').value = '1';
  createUi.elements.get('create-keys-prefix').value = 'zcode';
  void createUi.submitCreateKeys({ preventDefault() {} });
  await Promise.resolve();
  const createDelays = Array.from(createUi.timers.values()).map(timer => timer.delay);
  assert.ok(createDelays.includes(600000), JSON.stringify(createDelays));

  const defaultUi = loadJobControls({ onRequest: pending });
  void defaultUi.loadBrowserStatus();
  await Promise.resolve();
  const defaultDelays = Array.from(defaultUi.timers.values()).map(timer => timer.delay);
  assert.ok(defaultDelays.includes(15000), JSON.stringify(defaultDelays));
});

test('Abort по таймауту показывает неизвестный результат и не повторяет key-запросы', async () => {
  const aborting = request => new Promise((_, reject) => request.signal.addEventListener('abort', () => {
    const error = new Error('aborted');
    error.name = 'AbortError';
    reject(error);
  }));
  const groupsUi = loadJobControls({ onRequest: aborting });
  groupsUi.state.token = 'synthetic-csrf';
  groupsUi.accountView.email = 'a@example.invalid';
  groupsUi.elements.get('create-keys-dialog').open = true;
  void groupsUi.loadKeyGroups();
  await Promise.resolve();
  assert.equal(groupsUi.requests.length, 1);
  groupsUi.runTimers();
  await settle();
  assert.equal(groupsUi.requests.length, 1, 'key-groups не повторяется автоматически');
  assert.match(groupsUi.elements.get('create-keys-error').textContent, /Сервер не ответил за 120 секунд/);

  const ui = loadJobControls({ onRequest: aborting });
  ui.state.token = 'synthetic-csrf';
  ui.accountView.email = 'a@example.invalid';
  ui.accountView.keyGroups = [{ id: 17, name: 'G' }];
  ui.elements.get('account-dialog').open = true;
  ui.elements.get('create-keys-dialog').open = true;
  ui.elements.get('create-keys-group').value = '17';
  ui.elements.get('create-keys-count').value = '1';
  ui.elements.get('create-keys-prefix').value = 'zcode';
  void ui.submitCreateKeys({ preventDefault() {} });
  await Promise.resolve();
  assert.equal(ui.requests.length, 1);
  ui.runTimers();
  await settle();
  assert.equal(ui.requests.length, 1, 'keys/create не повторяется автоматически');
  assert.match(ui.elements.get('create-keys-error').textContent, /Результат запроса может быть неизвестен/);
  assert.match(ui.elements.get('create-keys-error').textContent, /не выполняется/);
  assert.equal(ui.accountView.createKeysBusy, false);
  assert.equal(ui.accountView.createKeysUncertain, true);
  assert.equal(ui.elements.get('create-keys-submit').disabled, true);
});

test('После таймаута create повтор блокируется до обновления сведений', async () => {
  const aborting = request => new Promise((_, reject) => request.signal.addEventListener('abort', () => {
    const error = new Error('aborted');
    error.name = 'AbortError';
    reject(error);
  }));
  const ui = loadJobControls({ onRequest: request => {
    const url = new URL(request.url);
    if (url.pathname === '/api/accounts/keys/create') return aborting(request);
    if (url.pathname === '/api/accounts/detail') {
      return jsonResponse({ account: { email: 'a@example.invalid' }, reports: {} });
    }
    throw new Error('Неожиданный запрос: ' + request.url);
  }});
  ui.state.token = 'synthetic-csrf';
  ui.accountView.email = 'a@example.invalid';
  ui.accountView.keyGroups = [{ id: 17, name: 'G' }];
  ui.elements.get('account-dialog').open = true;
  ui.elements.get('create-keys-dialog').open = true;
  ui.elements.get('create-keys-group').value = '17';
  ui.elements.get('create-keys-count').value = '1';
  ui.elements.get('create-keys-prefix').value = 'zcode';
  void ui.submitCreateKeys({ preventDefault() {} });
  await Promise.resolve();
  ui.runTimers();
  await settle();
  assert.equal(ui.elements.get('create-keys-submit').disabled, true);
  await ui.loadAccount();
  await settle();
  assert.equal(ui.accountView.createKeysUncertain, false);
  assert.equal(ui.elements.get('create-keys-submit').disabled, false);
});

test('Созданные ключи скрываются через 60с, контейнер без aria-live и с предупреждением', async () => {
  const ui = loadJobControls({ onRequest: request => {
    const url = new URL(request.url);
    if (url.pathname === '/api/accounts/keys/create') return jsonResponse({
      email: 'a@example.invalid',
      created: [{ id: 1, name: 'z-1', group_id: 17, key: 'sk-secret' }],
      error: null, uncertain: false
    });
    if (url.pathname === '/api/accounts/detail') {
      return jsonResponse({ account: { email: 'a@example.invalid' }, reports: {} });
    }
    throw new Error('Неожиданный запрос: ' + request.url);
  }});
  ui.state.token = 'synthetic-csrf';
  ui.accountView.email = 'a@example.invalid';
  ui.accountView.keyGroups = [{ id: 17, name: 'G' }];
  ui.elements.get('account-dialog').open = true;
  ui.elements.get('create-keys-dialog').open = true;
  ui.elements.get('create-keys-group').value = '17';
  ui.elements.get('create-keys-count').value = '1';
  ui.elements.get('create-keys-prefix').value = 'zcode';
  await ui.submitCreateKeys({ preventDefault() {} });
  await settle();
  assert.equal(ui.elements.get('create-keys-results').getAttribute('aria-live'), null);
  assert.match(html, /буфер обмена не очищается/);
  assert.equal(ui.elements.get('create-keys-results').children.length, 1);
  assert.ok(Array.from(ui.timers.values()).some(timer => timer.delay === 60000));
  ui.runTimers();
  await settle();
  assert.equal(ui.elements.get('create-keys-results').children.length, 0);
  assert.match(ui.elements.get('create-keys-status').textContent, /скрыты через 60/);
});

test('Create-диалог ограничивает prefix 61 символом и quota 1e9', async () => {
  const requests = [];
  const ui = loadJobControls({ onRequest: request => {
    requests.push(request);
    return jsonResponse({ email: 'a@example.invalid', created: [], error: null, uncertain: false });
  }});
  ui.state.token = 'synthetic-csrf';
  ui.accountView.email = 'a@example.invalid';
  ui.accountView.keyGroups = [{ id: 17, name: 'G' }];
  ui.elements.get('account-dialog').open = true;
  ui.elements.get('create-keys-dialog').open = true;
  ui.elements.get('create-keys-group').value = '17';
  ui.elements.get('create-keys-count').value = '1';
  for (const [id, value] of [
    ['create-keys-prefix', 'x'.repeat(62)],
    ['create-keys-quota', '1000000001']
  ]) {
    ui.elements.get('create-keys-prefix').value = 'zcode';
    ui.elements.get('create-keys-quota').value = '';
    ui.elements.get(id).value = value;
    await ui.submitCreateKeys({ preventDefault() {} });
    assert.equal(requests.length, 0, id);
    assert.equal(ui.elements.get(id).getAttribute('aria-invalid'), 'true', id);
  }
  ui.elements.get('create-keys-prefix').value = 'x'.repeat(61);
  ui.elements.get('create-keys-quota').value = '1000000000';
  await ui.submitCreateKeys({ preventDefault() {} });
  await settle();
  assert.equal(requests.length, 1);
  assert.deepEqual(requests[0].body, {
    email: 'a@example.invalid', count: 1, group_id: 17,
    name_prefix: 'x'.repeat(61), quota: 1000000000
  });
});

test('Create-keys сразу добавляет новые ключи в details и запускает refresh', async () => {
  const full = 'sk-created-secret-1234567890';
  const ui = loadJobControls({ onRequest: request => {
    const url = new URL(request.url);
    if (url.pathname === '/api/accounts/keys/create') return jsonResponse({
      email: 'a@example.invalid',
      created: [{ id: 10, name: 'di4ko-10', group_id: 17, key: full, quota: 5 }],
      error: null, uncertain: false
    });
    if (url.pathname === '/api/jobs') return jsonResponse({ id: 'refresh-job' });
    if (url.pathname === '/api/jobs/refresh-job') return jsonResponse({
      id: 'refresh-job', status: 'running', total: 1, done: 0, failed: 0
    });
    throw new Error('Неожиданный запрос: ' + request.url);
  }});
  ui.state.token = 'synthetic-csrf';
  ui.accountView.email = 'a@example.invalid';
  ui.accountView.data = {
    account: { email: 'a@example.invalid' },
    reports: {
      keys: { data: [{ id: 1, name: 'old', group_id: 17, key_masked: 'sk-old…', status: 'active' }] },
      key_usage: { data: { stats: {} } }
    }
  };
  ui.accountView.keyGroups = [{ id: 17, name: 'GPT' }];
  ui.elements.get('account-dialog').open = true;
  ui.elements.get('create-keys-dialog').open = true;
  ui.elements.get('create-keys-group').value = '17';
  ui.elements.get('create-keys-count').value = '1';
  ui.elements.get('create-keys-prefix').value = 'di4ko';
  ui.elements.get('create-keys-quota').value = '5';
  await ui.submitCreateKeys({ preventDefault() {} });
  await settle();
  const merged = ui.accountView.data.reports.keys.data;
  assert.ok(merged.some(key => key.id === 10 && key._recent));
  const table = ui.elements.get('account-keys').textContent;
  assert.match(table, /di4ko-10/);
  assert.match(table, /Только что создан/);
  assert.match(table, /Лимит: 5/);
  assert.doesNotMatch(table, /sk-created-secret/);
  assert.match(ui.elements.get('account-keys-notice').textContent, /Только что создано ключей: 1/);
  const job = ui.requests.find(request => new URL(request.url).pathname === '/api/jobs');
  assert.deepEqual(job.body, {
    kind: 'refresh', emails: ['a@example.invalid'], workers: 1, interval: 1, max_attempts: 1
  });
  assert.equal(JSON.stringify(ui.accountView).includes(full), false);
  assert.match(html, /Обновить с сайта/);
  assert.match(html, /сохранённый снимок/);
});

test('Обновить с сайта запускает refresh job, поллит и перечитывает снимок', async () => {
  let polls = 0;
  const ui = loadJobControls({ onRequest: request => {
    const url = new URL(request.url);
    if (url.pathname === '/api/jobs') return jsonResponse({ id: 'refresh-job' });
    if (url.pathname === '/api/jobs/refresh-job') {
      polls += 1;
      return jsonResponse(polls === 1
        ? { id: 'refresh-job', status: 'running', total: 1, done: 0, failed: 0 }
        : { id: 'refresh-job', status: 'completed', total: 1, done: 1, failed: 0 });
    }
    if (url.pathname === '/api/accounts/detail') return jsonResponse({
      account: { email: 'a@example.invalid' },
      reports: {
        keys: { data: [{ id: 10, name: 'new', group_id: 17, key_masked: 'sk-new…', status: 'active' }] },
        key_usage: { data: { stats: {} } }
      }
    });
    throw new Error('Неожиданный запрос: ' + request.url);
  }});
  ui.state.token = 'synthetic-csrf';
  ui.accountView.email = 'a@example.invalid';
  ui.accountView.data = { account: { email: 'a@example.invalid' }, reports: {} };
  ui.elements.get('account-dialog').open = true;
  await ui.startSiteRefresh(false);
  await settle();
  const job = ui.requests.find(request => new URL(request.url).pathname === '/api/jobs');
  assert.deepEqual(job.body, {
    kind: 'refresh', emails: ['a@example.invalid'], workers: 1, interval: 1, max_attempts: 1
  });
  assert.match(ui.elements.get('account-refresh-status').textContent, /Refresh-задача/);
  for (let round = 0; round < 3; round += 1) {
    ui.runTimers();
    await settle();
  }
  assert.equal(polls, 2);
  assert.match(ui.elements.get('account-refresh-status').textContent, /Снимок обновлён/);
  assert.equal(ui.accountView.refreshBusy, false);
  assert.ok(ui.requests.some(request => new URL(request.url).pathname === '/api/accounts/detail'));
  assert.ok(ui.accountView.data.reports.keys.data.some(key => key.id === 10));
});

test('Refresh с сайта блокируется busy и не повторяется при ошибке', async () => {
  const ui = loadJobControls({ onRequest: request => {
    if (new URL(request.url).pathname === '/api/jobs') {
      return jsonResponse({ error: 'synthetic' }, 500);
    }
    throw new Error('Неожиданный запрос: ' + request.url);
  }});
  ui.state.token = 'synthetic-csrf';
  ui.accountView.email = 'a@example.invalid';
  ui.accountView.data = { account: { email: 'a@example.invalid' }, reports: {} };
  ui.elements.get('account-dialog').open = true;
  ui.accountView.refreshBusy = true;
  ui.updateAccountControls();
  assert.equal(ui.elements.get('account-refresh-site').disabled, true);
  assert.equal(await ui.startSiteRefresh(false), false);
  assert.equal(ui.requests.length, 0);
  ui.accountView.refreshBusy = false;
  assert.equal(await ui.startSiteRefresh(false), false);
  await settle();
  assert.equal(ui.requests.length, 1);
  assert.equal(ui.accountView.refreshBusy, false);
  assert.match(ui.elements.get('account-refresh-error').textContent, /synthetic/);
  assert.equal(ui.requests.length, 1);
});

test('410 key-groups закрывает details, показывает notice и перезагружает аккаунты', async () => {
  let accountsRequests = 0;
  const ui = loadJobControls({ onRequest: request => {
    const url = new URL(request.url);
    if (url.pathname === '/api/accounts/key-groups') {
      return jsonResponse({ error: uiAccountDisabledMessage() }, 410);
    }
    if (url.pathname === '/api/accounts') {
      accountsRequests += 1;
      return jsonResponse({ items: [], total: 0, page: 1, page_size: 25 });
    }
    throw new Error('Неожиданный запрос: ' + request.url);
  }});
  function uiAccountDisabledMessage() { return 'Аккаунт отключён на сайте и удалён из панели.'; }
  ui.state.token = 'synthetic-csrf';
  ui.accountView.email = 'a@example.invalid';
  ui.elements.get('account-dialog').open = true;
  ui.elements.get('create-keys-dialog').open = true;
  await ui.loadKeyGroups();
  await settle();
  assert.equal(ui.elements.get('account-dialog').open, false);
  assert.equal(ui.elements.get('accounts-disabled-notice').hidden, false);
  assert.equal(ui.elements.get('accounts-disabled-text').textContent, uiAccountDisabledMessage());
  assert.ok(accountsRequests >= 1);
  assert.doesNotMatch(ui.elements.get('accounts-disabled-text').textContent, /sk-|token|password/i);
});

test('Bulk ensure показывает удалённый аккаунт в errors и закрывает его details', async () => {
  let accountsRequests = 0;
  const ui = loadJobControls({ onRequest: request => {
    const url = new URL(request.url);
    if (url.pathname === '/api/accounts/keys/ensure') return jsonResponse({
      jsonl: '',
      summary: { total: 1, created: 0, reused: 0, failed: 1 },
      errors: [{ email: 'b@example.invalid', error: ui.ACCOUNT_DISABLED_MESSAGE }]
    });
    if (url.pathname === '/api/accounts') {
      accountsRequests += 1;
      return jsonResponse({ items: [], total: 0, page: 1, page_size: 25 });
    }
    throw new Error('Неожиданный запрос: ' + request.url);
  }});
  ui.state.token = 'synthetic-csrf';
  ui.accountView.email = 'b@example.invalid';
  ui.elements.get('account-dialog').open = true;
  ui.elements.get('ensure-keys-dialog').open = true;
  ui.bulkView.ensureGroups = [{ id: 17, name: 'G' }];
  ui.elements.get('ensure-keys-scope').value = 'all';
  await ui.submitEnsureKeys({ preventDefault() {} });
  await settle();
  assert.match(ui.elements.get('ensure-keys-errors').textContent, /b@example\.invalid/);
  assert.match(ui.elements.get('ensure-keys-errors').textContent, /отключён/);
  assert.equal(ui.elements.get('account-dialog').open, false);
  assert.equal(ui.elements.get('accounts-disabled-text').textContent, ui.ACCOUNT_DISABLED_MESSAGE);
  assert.ok(accountsRequests >= 1);
});

test('Accounts polling закрывает details исчезнувшего аккаунта', async () => {
  let calls = 0;
  const ui = loadJobControls({ onRequest: request => {
    if (new URL(request.url).pathname === '/api/accounts') {
      calls += 1;
      return jsonResponse(calls === 1
        ? { items: [{ email: 'gone@example.invalid' }], total: 1, page: 1, page_size: 25 }
        : { items: [], total: 0, page: 1, page_size: 25 });
    }
    throw new Error('Неожиданный запрос: ' + request.url);
  }});
  await ui.loadAccounts(true);
  await settle();
  ui.accountView.email = 'gone@example.invalid';
  ui.accountView.data = { account: { email: 'gone@example.invalid' }, reports: {} };
  ui.elements.get('account-dialog').open = true;
  await ui.loadAccounts(true);
  await settle();
  assert.equal(ui.elements.get('account-dialog').open, false);
  assert.equal(ui.elements.get('accounts-disabled-text').textContent, ui.ACCOUNT_DISABLED_MESSAGE);
});

test('410 при копировании закрывает details и перезагружает список', async () => {
  let accountsRequests = 0;
  const ui = loadJobControls({ onRequest: request => {
    const url = new URL(request.url);
    if (url.pathname === '/api/accounts/key') {
      return jsonResponse({ error: ui.ACCOUNT_DISABLED_MESSAGE }, 410);
    }
    if (url.pathname === '/api/accounts') {
      accountsRequests += 1;
      return jsonResponse({ items: [], total: 0, page: 1, page_size: 25 });
    }
    throw new Error('Неожиданный запрос: ' + request.url);
  }});
  const copy = copyTableSetup(ui);
  ui.emit(copy, 'click');
  await settle();
  assert.equal(ui.elements.get('account-dialog').open, false);
  assert.equal(ui.elements.get('accounts-disabled-text').textContent, ui.ACCOUNT_DISABLED_MESSAGE);
  assert.ok(accountsRequests >= 1);
});

test('Создание ключей блокируется busy и невалидными полями', async () => {
  const ui = loadJobControls();
  ui.state.token = 'synthetic-csrf';
  ui.accountView.email = 'a@example.invalid';
  ui.accountView.keyGroups = [{ id: 17, name: 'G' }];
  ui.elements.get('account-dialog').open = true;
  ui.elements.get('create-keys-dialog').open = true;
  ui.elements.get('create-keys-group').value = '17';
  ui.elements.get('create-keys-count').value = '1';
  ui.accountView.createKeysBusy = true;
  await ui.submitCreateKeys({ preventDefault() {} });
  assert.equal(ui.requests.length, 0);
  ui.accountView.createKeysBusy = false;
  for (const [id, value] of [['create-keys-count', '0'], ['create-keys-quota', '-2'], ['create-keys-prefix', ' bad']]) {
    ui.elements.get('create-keys-count').value = '1';
    ui.elements.get('create-keys-quota').value = '';
    ui.elements.get('create-keys-prefix').value = 'zcode';
    ui.elements.get(id).value = value;
    await ui.submitCreateKeys({ preventDefault() {} });
    assert.equal(ui.requests.length, 0, id);
    assert.equal(ui.elements.get(id).getAttribute('aria-invalid'), 'true', id);
  }
  ui.elements.get('create-keys-count').value = '1';
  ui.elements.get('create-keys-quota').value = '';
  ui.elements.get('create-keys-prefix').value = 'zcode';
  ui.elements.get('create-keys-group').value = '';
  await ui.submitCreateKeys({ preventDefault() {} });
  assert.equal(ui.requests.length, 0);
  assert.equal(ui.elements.get('create-keys-group').getAttribute('aria-invalid'), 'true');
});

test('validCreatedKey ограничивает quota 1e9 и принимает границы', () => {
  const ui = loadJobControls();
  const base = { id: 1, name: 'z-1', group_id: 17, key: 'sk-secret' };
  assert.equal(ui.validCreatedKey({ ...base, quota: 1_000_000_000 }), true);
  assert.equal(ui.validCreatedKey({ ...base, quota: 0 }), true);
  assert.equal(ui.validCreatedKey(base), true);
  for (const quota of [-1, 1_000_000_001, Infinity, NaN, '1']) {
    assert.equal(ui.validCreatedKey({ ...base, quota }), false, String(quota));
  }
});

test('Ensure-диалог загружает группы, передаёт scope/quota и скачивает JSONL', async () => {
  const groupsRequest = [];
  const ensureBody = '{"email":"a@example.invalid","key_id":1,"name":"z-1","group_id":17,"quota":5,"created":true,"key":"sk-ensure-one"}\n{"email":"b@example.invalid","key_id":2,"name":"old","group_id":17,"quota":null,"created":false,"key":"sk-ensure-two"}';
  const ui = loadJobControls({ onRequest: request => {
    const url = new URL(request.url);
    if (url.pathname === '/api/accounts/key-groups') {
      groupsRequest.push({ method: request.method, body: request.body });
      return jsonResponse({ groups: [{ id: 17, name: 'GPT' }] });
    }
    if (url.pathname === '/api/accounts/keys/ensure') {
      return jsonResponse({ jsonl: ensureBody, summary: { total: 2, created: 1, reused: 1, failed: 0 }, errors: [] });
    }
    throw new Error('Неожиданный запрос: ' + request.url);
  }});
  ui.state.token = 'synthetic-csrf';
  ui.state.accounts = [
    { email: 'a@example.invalid', stage: 'complete' },
    { email: 'b@example.invalid', stage: 'complete' }
  ];
  ui.state.accountsLoaded = true;
  ui.openEnsureKeys();
  await settle();
  assert.equal(ui.elements.get('ensure-keys-source').value, 'local');
  assert.deepEqual(groupsRequest, []);
  ui.elements.get('ensure-keys-source').value = 'site';
  for (const listener of ui.elements.get('ensure-keys-source').listeners.change || []) listener();
  await settle();
  assert.deepEqual(groupsRequest, [{ method: 'POST', body: { email: 'a@example.invalid' } }]);
  assert.equal(ui.elements.get('ensure-keys-scope').children.length, 2);
  assert.equal(ui.elements.get('ensure-keys-scope').value, 'all');
  assert.equal(ui.elements.get('ensure-keys-group').children.length, 2);
  ui.elements.get('ensure-keys-group').value = '17';
  ui.elements.get('ensure-keys-quota').value = '5';
  ui.elements.get('ensure-keys-prefix').value = 'z';
  await ui.submitEnsureKeys({ preventDefault() {} });
  await settle();
  const request = ui.requests.find(item => new URL(item.url).pathname === '/api/accounts/keys/ensure');
  assert.deepEqual(request.body, { name_prefix: 'z', all: true, group_id: 17, quota: 5, source: 'site' });
  assert.equal(ui.downloads.length, 1);
  assert.equal(ui.downloads[0].filename, 'keys-ensure.jsonl');
  assert.match(ui.downloads[0].text, /sk-ensure-one/);
  assert.match(ui.elements.get('ensure-keys-summary').textContent, /Аккаунтов: 2/);
  assert.match(ui.elements.get('ensure-keys-summary').textContent, /создано: 1/);
  assert.match(ui.elements.get('ensure-keys-summary').textContent, /переиспользовано: 1/);
  assert.doesNotMatch(ui.elements.get('ensure-keys-summary').textContent, /sk-ensure/);
  assert.equal(ui.elements.get('ensure-keys-errors').hidden, true);
  assert.equal(JSON.stringify(ui.state).includes('sk-ensure'), false);
  assert.deepEqual(ui.logs, []);
  assert.deepEqual(ui.storageWrites, []);
});

test('Ensure/export scope selected передаёт emails и скачивает оба JSONL', async () => {
  const ui = loadJobControls({ onRequest: request => {
    const url = new URL(request.url);
    if (url.pathname === '/api/accounts/key-groups') return jsonResponse({ groups: [{ id: 17, name: 'GPT' }] });
    if (url.pathname === '/api/accounts/keys/ensure') return jsonResponse({
      jsonl: '{"email":"b@example.invalid","key_id":1,"name":"z-1","group_id":17,"quota":null,"created":true,"key":"sk-b"}\n',
      summary: { total: 1, created: 1, reused: 0, failed: 0 }, errors: []
    });
    if (url.pathname === '/api/accounts/keys/export') return jsonResponse({
      jsonl: '{"email":"b@example.invalid","key_id":1,"name":"z-1","group_id":17,"quota":null,"quota_used":0,"status":"active","key":"sk-b"}\n',
      summary: { total: 1, created: 0, reused: 1, failed: 0 }, errors: []
    });
    throw new Error('Неожиданный запрос: ' + request.url);
  }});
  ui.state.token = 'synthetic-csrf';
  ui.state.accounts = [
    { email: 'a@example.invalid', stage: 'complete' },
    { email: 'b@example.invalid', stage: 'complete' }
  ];
  ui.selected.add('b@example.invalid');
  ui.openEnsureKeys();
  await settle();
  ui.elements.get('ensure-keys-source').value = 'site';
  for (const listener of ui.elements.get('ensure-keys-source').listeners.change || []) listener();
  await settle();
  assert.equal(ui.elements.get('ensure-keys-scope').value, 'selected');
  ui.elements.get('ensure-keys-group').value = '17';
  await ui.submitEnsureKeys({ preventDefault() {} });
  await settle();
  const ensure = ui.requests.find(item => new URL(item.url).pathname === '/api/accounts/keys/ensure');
  assert.deepEqual(ensure.body, { name_prefix: 'zcode', emails: ['b@example.invalid'], group_id: 17, source: 'site' });
  ui.closeEnsureKeys();
  ui.openExportKeys();
  await settle();
  assert.equal(ui.elements.get('export-keys-scope').value, 'selected');
  assert.equal(ui.elements.get('export-keys-source').value, 'local');
  await ui.submitExportKeys({ preventDefault() {} });
  await settle();
  const exportRequest = ui.requests.find(item => new URL(item.url).pathname === '/api/accounts/keys/export');
  assert.deepEqual(exportRequest.body, { emails: ['b@example.invalid'], source: 'local' });
  assert.equal(ui.downloads.at(-1).filename, 'keys-export.jsonl');
  assert.match(ui.elements.get('export-keys-summary').textContent, /ключей: 1/);
});

test('Bulk-кнопки блокируются busy, scope без выбора и timeout 600000', async () => {
  const pending = () => new Promise(() => {});
  const ui = loadJobControls({ onRequest: pending });
  ui.state.token = 'synthetic-csrf';
  ui.elements.get('ensure-keys-dialog').open = true;
  ui.bulkView.ensureGroups = [{ id: 17, name: 'G' }];
  ui.elements.get('ensure-keys-scope').value = 'selected';
  ui.elements.get('ensure-keys-group').value = '17';
  await ui.submitEnsureKeys({ preventDefault() {} });
  assert.equal(ui.requests.length, 0);
  assert.match(ui.elements.get('ensure-keys-error').textContent, /Выберите/);
  ui.elements.get('ensure-keys-scope').value = 'all';
  ui.bulkView.ensureBusy = true;
  ui.updateControls();
  assert.equal(ui.elements.get('accounts-keys-ensure').disabled, true);
  assert.equal(ui.elements.get('ensure-keys-submit').disabled, true);
  ui.bulkView.ensureBusy = false;
  void ui.submitEnsureKeys({ preventDefault() {} });
  await Promise.resolve();
  const delays = Array.from(ui.timers.values()).map(timer => timer.delay);
  assert.ok(delays.includes(600000), JSON.stringify(delays));

  const exportUi = loadJobControls({ onRequest: pending });
  exportUi.state.token = 'synthetic-csrf';
  exportUi.elements.get('export-keys-dialog').open = true;
  void exportUi.submitExportKeys({ preventDefault() {} });
  await Promise.resolve();
  const exportDelays = Array.from(exportUi.timers.values()).map(timer => timer.delay);
  assert.ok(exportDelays.includes(600000), JSON.stringify(exportDelays));
});

test('Start и Resume сохраняют общий single-mutation guard во время отправки', async () => {
  let release;
  const ui = loadJobControls({ onRequest: () => new Promise(resolve => { release = resolve; }) });
  const startInput = prepareMutation(ui, 'start', 'manual-start-pending');
  ui.state.resumeId = 'synthetic-job'; ui.elements.get('captcha-token').value = 'manual-resume-pending';
  const pending = ui.createJob('register');
  const busyDuringRequest = ui.state.mutationBusy;
  await ui.createJob('register'); await ui.submitResume({ preventDefault() {} });
  const requestCountWhilePending = ui.requests.length;
  release(jobResponse()); await pending;
  assert.equal(busyDuringRequest, true); assert.equal(requestCountWhilePending, 1);
  assert.equal(startInput.value, ''); assert.equal(ui.elements.get('captcha-token').value, 'manual-resume-pending');
  assertNoTokenRetention(ui, 'manual-start-pending');
});

test('Баланс сохраняет точность Number: ноль, 600, малая сумма и длинная дробь', () => {
  const ui = loadJobControls();
  for (const [value, expected] of [[0, '0'], [600, '600'], [0.0000004, '4e-7'], [0.12345678901234568, '0,12345678901234568'], [5e-324, '5e-324'], [1.7976931348623157e308, '1,7976931348623157e+308']]) {
    assert.equal(ui.balanceSnapshot({ balance: value }).amount, expected);
  }
});
test('Неизвестный или некорректный баланс остаётся прочерком, а не нулём', () => {
  const ui = loadJobControls();
  for (const balance of [null, undefined, '', '600', NaN, Infinity, -Infinity, {}, []]) assert.equal(ui.balanceSnapshot({ balance }).amount, '—');
});
test('Строка аккаунта, основной и выделенный баланс в details показывают малую сумму без усечения', () => {
  const ui = loadJobControls();
  const account = { email: 'synthetic@example.test', balance: 0.0000004, balance_checked_at: '2026-11-27T00:00:00Z' };
  const row = ui.makeAccountRow(account); ui.updateAccountRow(row, account);
  assert.equal(row.balance.textContent, '4e-7');
  ui.accountView.data = { account, reports: { dedicated: { data: { enabled: true, balance: 0.0000004, groups: [] }, checked_at: '2026-11-27T00:00:00Z' } } };
  ui.renderAccountBalance(); ui.renderDedicated();
  const mainMetrics = ui.elements.get('account-balance').children.find(child => child.className === 'metrics');
  const dedicatedMetrics = ui.elements.get('account-dedicated').children.find(child => child.className === 'metrics');
  assert.equal(mainMetrics.children[0].children[1].textContent, '4e-7');
  assert.equal(dedicatedMetrics.children[1].children[1].textContent, '4e-7');
});
