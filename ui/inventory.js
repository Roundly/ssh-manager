'use strict';

const {initialize, t, message, locale} = window.SSHI18n;
initialize();

const byId = id => document.getElementById(id);
const token = new URLSearchParams(location.hash.slice(1)).get('token') || '';
const kinds = ['wired', 'wifi', 'tailscale', 'direct'];
const labels = {wired: '有线', wifi: 'Wi-Fi', tailscale: 'Tailscale', direct: '现有地址'};
const kindLabel = kind => t(labels[kind] || kind);
const narrowWorkspace = matchMedia('(max-width: 1140px)');
const selectionStorageKey = 'ssh-inventory-selection';
const draft = new Map();
const noteDrafts = new Map();
const routeChoices = new Map();
const candidateReports = new Map();
let state;
let selection;
let action;
let preview;
let renameTarget;
let previousNetwork;
let networkLoading = false;

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

async function api(path, data) {
  const response = await fetch(path, {
    method: data === undefined ? 'GET' : 'POST',
    headers: {'X-SSH-Manager-Token': token, ...(data === undefined ? {} : {'Content-Type': 'application/json'})},
    body: data === undefined ? undefined : JSON.stringify(data),
    cache: 'no-store',
  });
  const result = await response.json();
  if (!response.ok) {
    const error = new Error(message(result.error || result.message) || t('请求失败'));
    error.status = response.status;
    throw error;
  }
  return result;
}

function status(id, text = '', error = false) {
  const node = byId(id);
  node.textContent = message(text);
  node.hidden = !text;
  node.classList.toggle('error', error);
}

function pill(text, tone = 'neutral') {
  return element('span', 'pill ' + tone, text);
}

function timeLabel(timestamp) {
  return timestamp ? new Date(timestamp).toLocaleString(locale(), {
    month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit',
  }) : '';
}

function formatAddress(host, port) {
  if (!host) return t('未设置');
  if (port === 22) return host;
  return (host.includes(':') ? '[' + host + ']' : host) + ':' + port;
}

const keyOf = item => item.device_id + ':' + item.kind;
const reportsKey = (item, host, path) => JSON.stringify([keyOf(item), item.port, host, path]);
const deviceFor = item => state.devices.find(device => device.id === item.device_id);
const savedEntry = item => state.entries.find(entry => keyOf(entry) === keyOf(item));
const savedNote = item => deviceFor(item).connection_notes?.[item.kind] || '';
const savedJump = item => deviceFor(item)?.proxy_jump || '';
const pathFor = jump => jump ? 'jump:' + jump : 'direct';
const describeRoute = jump => jump ? t('经 {jump}', {jump}) : t('直接连接');
const defaultPath = item => pathFor(savedJump(item));
const reportPath = report => report.path || (report.via_jump ? pathFor(report.jump?.spec || report.jump?.alias) : 'direct');
const latestFor = (item, path) => item.latest_by_route?.[path] ||
  (item.latest && reportPath(item.latest) === path ? item.latest : null);
const noteValue = () => {
  const text = byId('connection-note').value;
  return text.trim() ? text : '';
};

function resultTone(result) {
  if (result === 'ok') return 'good';
  if (['changed', 'failed', 'timeout'].includes(result)) return 'bad';
  if (['unverified', 'unavailable', 'auth_required'].includes(result)) return 'warn';
  return 'neutral';
}

function endpointResult(report) {
  const target = report?.ssh?.status;
  if (target === 'skipped') {
    const hopTcp = report.jump?.tcp?.status;
    const hopSsh = report.jump?.ssh?.status;
    if (['failed', 'timeout'].includes(hopTcp)) return ['跳板不可达', 'bad'];
    if (hopSsh === 'auth_required') return ['跳板需认证', 'warn'];
    if (hopSsh === 'unverified') return ['跳板待核对', 'warn'];
    if (hopSsh === 'changed') return ['跳板密钥冲突', 'bad'];
    if (['failed', 'timeout'].includes(report.tcp?.status)) return ['端口不可达', 'bad'];
  }
  const label = {ok: '已验证', unverified: '待核对', changed: '密钥冲突',
    failed: '失败', timeout: '超时', skipped: '握手未执行', auth_required: '需认证',
    unavailable: '不可用'}[target] || '未测试';
  return [label, resultTone(target)];
}

function selectEntry(item) {
  if (action) return;
  selection = {device_id: item.device_id, kind: item.kind};
  try {
    sessionStorage.setItem(selectionStorageKey, JSON.stringify(selection));
  } catch {
    // Selection remains usable when the browser disables storage.
  }
  status('edit-status');
  status('address-status');
  status('route-status');
  status('connect-status');
  status('note-status');
  renderTable();
  renderEditor();
  if (narrowWorkspace.matches) {
    byId('details').scrollIntoView({block: 'start'});
    byId('detail-title').focus({preventScroll: true});
  } else {
    selectedButton()?.focus({preventScroll: true});
  }
}

const selectedButton = () => byId('devices').querySelector('[aria-pressed="true"]');

function renderTable() {
  const body = byId('devices');
  body.replaceChildren();
  const groups = new Map();
  for (const entry of state.entries) {
    if (!groups.has(entry.group_id)) groups.set(entry.group_id, []);
    groups.get(entry.group_id).push(entry);
  }
  byId('inventory-count').textContent = t('{devices} 台设备 · {connections} 条连接', {devices: groups.size, connections: state.entries.length});
  const query = byId('search').value.trim().toLowerCase();
  for (const [groupId, entries] of groups) {
    const name = entries[0].group;
    if (query && ![name, ...entries.flatMap(item => [item.alias, item.host, kindLabel(item.kind), savedJump(item)])]
      .some(value => value.toLowerCase().includes(query))) continue;
    const row = element('tr');
    row.setAttribute('role', 'row');
    const heading = element('th');
    heading.scope = 'row';
    heading.setAttribute('role', 'rowheader');
    const deviceName = element('span', 'device-name');
    const deviceIcon = element('span', 'device-icon');
    deviceIcon.setAttribute('aria-hidden', 'true');
    deviceName.append(deviceIcon, document.createTextNode(name));
    const metadata = element('span', 'device-row-meta');
    metadata.append(element('span', 'group-count subtle', t('{count} 条连接', {count: entries.length})));
    if (!state.read_only) {
      const button = element('button', 'rename-button', t('改名'));
      button.type = 'button';
      button.dataset.renameGroup = groupId;
      button.setAttribute('aria-label', t('修改设备名') + ' · ' + name + ' · ' + entries[0].alias);
      button.addEventListener('click', () => showRename(groupId, name, entries));
      metadata.append(button);
    }
    heading.append(deviceName, metadata);
    row.append(heading);
    for (const kind of kinds) {
      const cell = element('td');
      cell.setAttribute('role', 'cell');
      const items = entries.filter(item => item.kind === kind);
      if (!items.length && kind !== 'direct' && !state.read_only) {
        const base = entries[0];
        items.push({device_id: base.device_id, kind, group: name, host: ''});
      }
      if (items.length) {
        const label = element('span', 'cell-label', kindLabel(kind));
        label.setAttribute('aria-hidden', 'true');
        cell.append(label);
      }
      for (const item of items) {
        const button = element('button', 'endpoint' + (item.host ? '' : ' empty'));
        button.setAttribute('aria-pressed', String(Boolean(selection && keyOf(selection) === keyOf(item))));
        button.setAttribute('aria-label', [name, kindLabel(kind), item.host || t('添加地址'), item.alias].filter(Boolean).join(t('，')));
        if (item.host) {
          const detail = element('span', 'endpoint-foot');
          const [resultLabel, tone] = endpointResult(latestFor(item, defaultPath(item)));
          const outcome = t(resultLabel);
          const stateLabel = element('span', 'endpoint-state ' + tone);
          const jump = savedJump(item);
          const via = jump && t('经 {jump}', {jump});
          stateLabel.append(element('span', 'dot'), document.createTextNode(outcome));
          detail.append(element('span', '', item.alias), stateLabel);
          button.setAttribute('aria-label', [name, kindLabel(kind), item.host, item.alias, via, outcome].filter(Boolean).join(t('，')));
          button.append(element('span', 'endpoint-address', formatAddress(item.host, item.port)), detail);
          if (via) button.append(element('span', 'endpoint-via', via));
        } else {
          button.textContent = t('+ 添加地址');
        }
        button.addEventListener('click', () => selectEntry(item));
        cell.append(button);
      }
      if (!items.length) {
        cell.className = 'no-endpoint-cell';
        cell.append(element('span', 'no-endpoint subtle', '—'));
      }
      row.append(cell);
    }
    body.append(row);
  }
  if (!body.children.length) {
    const row = element('tr');
    row.setAttribute('role', 'row');
    const empty = element('td', 'empty-row', groups.size ? t('没有匹配的设备。') : t('还没有 SSH 设备。'));
    empty.setAttribute('role', 'cell');
    empty.colSpan = 5;
    row.append(empty);
    body.append(row);
  }
}

function selectionItem() {
  if (!selection) return null;
  const device = deviceFor(selection);
  if (!device) return null;
  return savedEntry(selection) || {...selection, group: device.group || device.name || device.alias,
    port: device.port, host: '', alias: ''};
}

function routePlan(item) {
  const choice = routeChoices.get(keyOf(item)) || 'auto';
  if (choice === 'auto') return {mode: 'auto', jump: savedJump(item)};
  if (choice === 'direct') return {mode: 'direct', jump: ''};
  return {mode: 'jump', jump: choice.slice('jump:'.length)};
}

function jumpOptions(item) {
  const candidates = state.entries.filter(entry => entry.host && entry.alias &&
    entry.device_id !== item.device_id && !savedJump(entry) &&
    (entry.host.toLowerCase() !== item.host.toLowerCase() || entry.port !== item.port));
  return candidates.sort((a, b) => (a.kind === 'tailscale' ? 0 : 1) - (b.kind === 'tailscale' ? 0 : 1) ||
    a.alias.localeCompare(b.alias));
}

function renderRouteChoice(item) {
  const select = byId('route-choice');
  const jump = savedJump(item);
  select.replaceChildren(new Option(t('默认 · {route}', {route: describeRoute(jump)}), 'auto'));
  if (jump) select.add(new Option(t('直接连接'), 'direct'));
  for (const entry of item.alias ? jumpOptions(item) : []) {
    if (entry.alias.toLowerCase() === jump.toLowerCase()) continue;
    const via = describeRoute(entry.alias);
    select.add(new Option(entry.kind === 'tailscale' ? via + ' · Tailscale' : via, pathFor(entry.alias)));
  }
  select.value = routeChoices.get(keyOf(item)) || 'auto';
  if (!select.value) {
    routeChoices.delete(keyOf(item));
    select.value = 'auto';
  }
}

function routeStep(name, description, kind) {
  const step = element('li', 'route-step ' + kind);
  const icon = element('span', 'route-node');
  icon.setAttribute('aria-hidden', 'true');
  const label = element('span', 'route-step-label');
  label.append(element('strong', '', name));
  if (description) label.append(element('span', '', description));
  step.append(icon, label);
  return step;
}

function renderRoute(item, host, plan) {
  const jump = state.entries.find(entry => entry.alias.toLowerCase() === plan.jump.toLowerCase());
  const path = byId('route-path');
  path.replaceChildren(routeStep(t('本机'), '', 'origin'));
  if (plan.jump) {
    path.append(routeStep(plan.jump, jump?.kind === 'tailscale' ? 'Tailscale' : t('SSH 跳板'), 'hop'));
  }
  path.append(routeStep(item.alias || item.group, host ? formatAddress(host, item.port) : t('未设置'), 'destination'));
  byId('route-context').textContent = plan.mode === 'auto' ? t('SSH 配置') : t('仅本次');
  const auto = plan.mode === 'auto';
  const command = item.alias ? (plan.mode === 'jump' ? 'ssh -J ' + plan.jump + ' ' :
    plan.mode === 'direct' && savedJump(item) ? 'ssh -o ProxyJump=none -o ProxyCommand=none ' : 'ssh ') + item.alias : '';
  byId('ssh-command').textContent = command;
  byId('route-choice').disabled = Boolean(action) || (!item.alias && !savedJump(item));
  const routeCanChange = !auto && plan.jump !== savedJump(item) && !state.read_only && Boolean(item.alias);
  byId('save-route').hidden = !routeCanChange;
  byId('save-route').disabled = Boolean(action) || host !== item.host;
  const help = byId('route-help');
  help.textContent = plan.jump && host !== item.host ? t('新地址可以先测试直连，保存后再测试跳板路径。') : '';
  help.hidden = !help.textContent;
}

function renderEditor() {
  const item = selectionItem();
  byId('editor').hidden = !item;
  if (!item) return;
  const device = deviceFor(item);
  byId('detail-title').textContent = item.group;
  byId('detail-meta').textContent = device.user + ' · ' + t('SSH 端口') + ' ' + item.port +
    ' · ' + (item.alias || t('新连接'));
  byId('link-kind').textContent = kindLabel(item.kind);
  byId('link-kind').hidden = false;
  byId('target').value = draft.get(keyOf(item)) ?? item.host;
  renderRouteChoice(item);
  byId('connection-part').hidden = !item.alias;
  byId('notes-part').hidden = !item.alias;
  byId('connection-note').value = noteDrafts.get(keyOf(item)) ?? savedNote(item);
  const history = byId('history');
  history.replaceChildren();
  for (const change of item.history || []) {
    const row = element('li', '');
    row.append(element('span', 'subtle', timeLabel(change.changed_at) + '  '),
      element('span', 'mono', formatAddress(change.previous_host, change.previous_port) + ' → ' +
        formatAddress(change.host, change.port)));
    history.append(row);
  }
  if (!history.children.length) history.append(element('li', 'subtle', t('暂无地址修改记录。')));
  renderActions();
  renderReport();
}

function renderActions() {
  const item = selectionItem();
  if (!item) return;
  const value = byId('target').value.trim();
  const changed = value !== item.host;
  const plan = routePlan(item);
  renderRoute(item, value, plan);
  byId('target').classList.toggle('is-draft', changed);
  const addressNote = byId('address-note');
  addressNote.textContent = changed ? t('待保存地址') : item.host ? '' : t('填写地址后可先运行诊断。');
  addressNote.hidden = !addressNote.textContent;
  byId('target').readOnly = Boolean(action);
  byId('diagnose').disabled = Boolean(action) || !value || (changed && Boolean(plan.jump));
  byId('diagnose').textContent = action === 'diagnose' ? t('诊断中…') : t('运行诊断');
  byId('preview').disabled = Boolean(action) || state.read_only || !value || !changed;
  byId('connect').disabled = Boolean(action) || state.read_only || changed || !item.alias;
  byId('copy').disabled = changed || !item.alias;
  const note = savedNote(item);
  const noteChanged = noteValue() !== note;
  byId('note-state').textContent = noteChanged ? t('待保存') : note ? t('已填写') : t('未填写');
  byId('connection-note').readOnly = Boolean(action) || state.read_only;
  byId('save-note').disabled = Boolean(action) || state.read_only || !item.alias || !noteChanged;
  byId('copy-ai-config').disabled = Boolean(action) || !item.alias || !note || noteChanged;
  byId('reload').disabled = Boolean(action);
}

function checkRow(title, description, label, tone) {
  const row = element('div', 'check');
  row.append(element('strong', '', title), element('span', 'check-text', description), pill(label, tone));
  return row;
}

function currentReport(item, host, path = pathFor(routePlan(item).jump)) {
  const candidate = candidateReports.get(reportsKey(item, host, path));
  const saved = host === item.host ? latestFor(item, path) : null;
  if (candidate && (!saved || Date.parse(candidate.checked_at) >= Date.parse(saved.checked_at))) return candidate;
  return saved;
}

function checkStatus(result, okLabel) {
  const labels = {ok: okLabel, failed: '失败', timeout: '超时', skipped: '未执行',
    unavailable: '不可用', unverified: '待核对', changed: '密钥冲突', auth_required: '需认证'};
  return t(labels[result] || '未测试');
}

function describeTcp(tcp, port) {
  if (tcp.status !== 'ok') return message(tcp.message);
  const pieces = [t('端口 {port}', {port})];
  if (tcp.latency_ms != null) pieces.push(tcp.latency_ms + ' ms');
  if (tcp.message) pieces.push(message(tcp.message));
  return pieces.join(' · ');
}

function describeSsh(ssh) {
  return [message(ssh.message), ssh.fingerprint].filter(Boolean).join(' · ');
}

function renderJumpChecks(content, report) {
  const jump = report.jump || {};
  const jumpTcp = jump.tcp || {};
  const jumpSsh = jump.ssh || {};
  const route = report.route || {};
  const source = jumpTcp.local_address ? t('源地址 {ip}', {ip: jumpTcp.local_address}) : '';
  const routePath = [route.interface, source].filter(Boolean).join(' · ');
  const jumpAddress = jump.address || jump.host || jump.alias;
  const {tcp = {}, ssh = {}} = report;
  const hopDetails = [jumpAddress, routePath, describeTcp(jumpTcp, jump.port)].filter(Boolean).join(' · ');
  content.append(
    checkRow(t('本机 → 跳板'), hopDetails, checkStatus(jumpTcp.status, '端口可达'), resultTone(jumpTcp.status)),
    checkRow(t('跳板 SSH'), describeSsh(jumpSsh), checkStatus(jumpSsh.status, '已验证'), resultTone(jumpSsh.status)),
    checkRow(t('跳板 → 目标'), describeTcp(tcp, report.port), checkStatus(tcp.status, '端口可达'), resultTone(tcp.status)),
    checkRow(t('目标 SSH'), describeSsh(ssh), checkStatus(ssh.status, '已验证'), resultTone(ssh.status)),
  );
}

function renderDirectChecks(content, report) {
  const {route, ping, tcp, ssh} = report;
  const routePath = [route.interface, route.kind && kindLabel(route.kind), report.address].filter(Boolean).join(' · ');
  const source = tcp.local_address ? ' · ' + t('源地址 {ip}', {ip: tcp.local_address}) : '';
  content.append(
    checkRow(t('目标路由'), routePath ? routePath + source : t('未查到通往目标的接口。'),
      route.mismatch ? t('接口不符') : route.interface ? t('已找到') : t('未知'), route.mismatch ? 'warn' : 'neutral'),
    checkRow('Ping', ping.status === 'ok' ? [ping.latency_ms != null && (ping.latency_ms + ' ms'),
      ping.loss != null && t('丢包 {loss}%', {loss: ping.loss})].filter(Boolean).join(' · ') || t('收到 ICMP 回包') :
      message(ping.message) || t('无可测试地址。'), ping.status === 'failed' ? t('无回包') : checkStatus(ping.status, '有回包'), resultTone(ping.status)),
    checkRow('TCP', describeTcp(tcp, report.port) || t('无可测试地址。'),
      checkStatus(tcp.status, '端口可达'), resultTone(tcp.status)),
    checkRow(t('SSH 握手'), describeSsh(ssh), checkStatus(ssh.status, '已验证'), resultTone(ssh.status)),
  );
}

function renderReport() {
  const item = selectionItem();
  const host = byId('target').value.trim();
  const {jump} = routePlan(item);
  const path = pathFor(jump);
  const pending = action === 'diagnose';
  const report = pending ? null : currentReport(item, host, path);
  const content = byId('diagnostic');
  content.replaceChildren();
  content.setAttribute('aria-busy', String(pending));
  byId('checked-at').textContent = report ? timeLabel(report.checked_at) : '';
  const last = byId('last-success');
  const verified = item.last_verified_by_route ? item.last_verified_by_route[path] :
    path === 'direct' ? item.last_verified : null;
  last.textContent = !pending && verified && report?.ssh?.status !== 'ok' ?
    t('上次验证成功') + ' · ' + formatAddress(verified.host, verified.port) + ' · ' +
    timeLabel(verified.checked_at) : '';
  last.hidden = !last.textContent;
  if (!report) {
    const checks = jump ? [
      [t('本机 → 跳板'), t('跳板 SSH 端口连通性')], [t('跳板 SSH'), t('跳板身份与认证')],
      [t('跳板 → 目标'), t('目标端口连通性')], [t('目标 SSH'), t('密钥交换和主机身份')],
    ] : [
      [t('目标路由'), t('系统出口接口')], ['Ping', t('ICMP 回包和延迟')],
      ['TCP', t('目标端口连通性')], [t('SSH 握手'), t('密钥交换和主机身份')],
    ];
    for (const [title, description] of checks) {
      content.append(checkRow(title, description, pending ? t('测试中') : t('未测试'), 'neutral'));
    }
    return;
  }

  if (report.via_jump) renderJumpChecks(content, report);
  else renderDirectChecks(content, report);
  for (const notice of [report.message, report.notice, report.route?.message, report.history_warning].filter(Boolean)) {
    content.append(element('p', 'diagnostic-message', message(notice)));
  }
}

async function loadInventory() {
  state = await api('/api/inventory');
  if (!selection) {
    try {
      const saved = JSON.parse(sessionStorage.getItem(selectionStorageKey));
      if (saved && state.entries.some(entry => keyOf(entry) === keyOf(saved))) selection = saved;
    } catch {
      // An unavailable or invalid saved selection falls back to the first connection.
    }
  }
  if (!selectionItem()) {
    const initial = state.entries.find(entry => entry.kind === 'wired') || state.entries[0];
    selection = initial ? {device_id: initial.device_id, kind: initial.kind} : null;
  }
  if (!selection) {
    byId('detail-title').textContent = t('连接详情');
    byId('detail-meta').textContent = t('从设备列表选择连接');
    byId('link-kind').hidden = true;
  }
  renderInventory();
}

function renderInventory() {
  renderTable();
  renderEditor();
  byId('table-note').textContent = state.read_only ? t('当前为预览模式。可查看设备和运行诊断。') :
    t('点击地址查看连接详情，或在第一列修改设备名。');
  byId('add-device').hidden = state.read_only;
}

function showRename(groupId, name, entries) {
  if (action || state.read_only) return;
  renameTarget = {groupId, name, revision: state.revision};
  const aliases = [...new Set(entries.map(item => item.alias))];
  byId('rename-context').textContent = t('SSH 别名') + ' · ' + aliases.join(t('、'));
  status('rename-error');
  const input = byId('rename-name');
  input.value = name;
  byId('rename-dialog').showModal();
  input.focus();
  input.select();
}

async function saveName(event) {
  event.preventDefault();
  if (action || state.read_only || !renameTarget) return;
  const target = renameTarget;
  const input = byId('rename-name');
  const name = input.value.trim();
  if (!name) {
    status('rename-error', t('请输入设备名。'), true);
    input.focus();
    return;
  }
  const dialog = byId('rename-dialog');
  if (name === target.name) {
    dialog.close();
    return;
  }
  const devices = state.devices.map(device => device.group_id === target.groupId ? {...device, group: name} : device);
  action = 'rename';
  status('rename-error');
  byId('cancel-rename').disabled = true;
  byId('confirm-rename').disabled = true;
  input.readOnly = true;
  try {
    const result = await api('/api/save', {devices, revision: target.revision});
    dialog.close();
    try {
      await loadInventory();
      status('page-message', result.inventory_warning || t('设备名已更新。'), Boolean(result.inventory_warning));
    } catch {
      status('page-message', t('设备名已保存。请重新读取台账。'), true);
    }
    byId('devices').querySelector('[data-rename-group="' + target.groupId + '"]')?.focus({preventScroll: true});
  } catch (error) {
    status('rename-error', error.message, true);
  } finally {
    input.readOnly = false;
    byId('cancel-rename').disabled = false;
    byId('confirm-rename').disabled = false;
    action = undefined;
    renderActions();
  }
}

async function saveConnectionNote() {
  const item = selectionItem();
  if (!item || byId('save-note').disabled) return;
  action = 'save-note';
  renderActions();
  status('note-status');
  const notes = {...deviceFor(item).connection_notes, [item.kind]: noteValue()};
  const devices = state.devices.map(device => device.id === item.device_id ? {...device, connection_notes: notes} : device);
  try {
    const result = await api('/api/save', {devices, revision: state.revision});
    noteDrafts.delete(keyOf(item));
    try {
      await loadInventory();
      status('note-status', result.inventory_warning || t('备注已保存到 SSH 配置。'), Boolean(result.inventory_warning));
    } catch {
      status('note-status', t('备注已保存。请重新读取台账。'), true);
    }
  } catch (error) {
    status('note-status', error.message, true);
  } finally {
    action = undefined;
    renderActions();
  }
}

async function loadNetwork(force = false) {
  if (networkLoading || (!force && document.hidden)) return;
  networkLoading = true;
  try {
    const result = await api('/api/network');
    const signature = locale() + JSON.stringify(result);
    if (signature === previousNetwork) return;
    previousNetwork = signature;
    const strip = byId('interfaces');
    strip.replaceChildren();
    const defaultNic = result.interfaces.find(nic => nic.interface === result.default_route.interface);
    byId('default-route').textContent = !result.available ? t('本机网口读取失败') :
      t('IPv4 默认路由') + ' · ' + (defaultNic ? kindLabel(defaultNic.kind) + ' ' + defaultNic.interface :
        result.default_route.interface || t('未找到'));
    const wired = result.interfaces.filter(nic => nic.kind === 'wired');
    if (result.available && !wired.length) {
      const card = element('div', 'nic');
      const icon = element('span', 'nic-icon wired');
      icon.setAttribute('aria-hidden', 'true');
      const content = element('div');
      content.append(element('strong', '', t('以太网')), element('p', 'nic-meta', t('未检测到以太网接口')));
      card.append(icon, content);
      strip.append(card);
    }
    for (const nic of [...wired, ...result.interfaces.filter(nic => nic.kind === 'wifi')]) {
      const active = nic.status === 'active';
      const card = element('div', 'nic' + (active ? ' active' : ''));
      const icon = element('span', 'nic-icon ' + nic.kind);
      icon.setAttribute('aria-hidden', 'true');
      const content = element('div');
      const heading = element('div', 'nic-title');
      const label = active ? t('链路已建立') : nic.status === 'inactive' ? t('未建立链路') : t('链路未知');
      const title = kindLabel(nic.kind) + ' · ' + nic.interface;
      heading.append(element('strong', '', title), pill(label, active ? 'good' : 'neutral'));
      const addresses = nic.ipv4.length ? nic.ipv4 :
        active ? nic.ipv6.filter(([ip]) => !ip.startsWith('fe80:')).map(([ip, prefix]) => ip + '/' + prefix) : [];
      const addressText = addresses.map(ip => ip.startsWith('169.254.') ? ip + t('（自分配）') : ip).join(', ');
      const detail = [nic.name === kindLabel(nic.kind) ? '' : nic.name, addressText || (active ? t('暂无可用 IP') : ''),
        active && nic.kind === 'wired' && nic.media !== 'none' ? nic.media : ''].filter(Boolean);
      content.append(heading, element('p', 'nic-meta', detail.join(' · ')));
      card.append(icon, content);
      strip.append(card);
    }
    byId('guide-wired').textContent = wired.length ? t('此 Mac 的有线服务') + ' · ' +
      wired.map(nic => nic.name + ' (' + nic.interface + ')').join(t('、')) : '';
  } catch (error) {
    previousNetwork = undefined;
    byId('interfaces').replaceChildren();
    byId('default-route').textContent = t('暂时无法读取网口状态');
  } finally {
    networkLoading = false;
  }
}

async function diagnose() {
  const item = selectionItem();
  if (!item || byId('diagnose').disabled) return;
  const host = byId('target').value.trim();
  const plan = routePlan(item);
  action = 'diagnose';
  status('edit-status', plan.jump ? t('正在检查跳板与目标…') : t('正在检查路由、Ping、TCP 和 SSH 握手…'));
  renderActions();
  renderReport();
  try {
    const report = await api('/api/inventory/diagnose', {
      device_id: item.device_id, kind: item.kind, host, revision: state.revision, mode: plan.mode,
      ...(plan.mode === 'jump' ? {jump_alias: plan.jump} : {}),
    });
    const path = reportPath(report);
    candidateReports.set(reportsKey(item, host, path), report);
    const saved = savedEntry(item);
    if (saved?.host === host) {
      saved.latest_by_route = {...saved.latest_by_route, [path]: report};
      if (report.ssh.status === 'ok') {
        saved.last_verified_by_route = {...saved.last_verified_by_route, [path]: report};
      }
      renderTable();
    }
    status('edit-status', host === item.host ? '' : t('新地址诊断已完成，等待保存。'));
  } catch (error) {
    status('edit-status', error.message, true);
  } finally {
    action = undefined;
    renderActions();
    renderReport();
  }
}

async function previewChange(type) {
  const isRoute = type === 'route';
  const source = isRoute ? 'route-status' : 'address-status';
  const item = selectionItem();
  if (!item || byId(isRoute ? 'save-route' : 'preview').disabled) return;
  const host = byId('target').value.trim();
  const jump = routePlan(item).jump;
  action = 'preview';
  renderActions();
  status(source);
  try {
    const devices = state.devices.map(device => {
      if (device.id !== item.device_id) return device;
      if (isRoute) return {...device, proxy_jump: jump};
      return {...device, endpoints: {...device.endpoints, [item.kind]: host}};
    });
    const request = {devices, revision: state.revision};
    const result = await api('/api/preview', request);
    preview = {request, key: keyOf(item), type, source};
    byId('save-summary').textContent = item.group + ' · ' + kindLabel(item.kind);
    byId('save-title').textContent = isRoute ? t('确认默认路径') : t('确认地址修改');
    byId('save-current-label').textContent = isRoute ? t('当前路径') : t('当前地址');
    byId('save-next-label').textContent = isRoute ? t('新路径') : t('新地址');
    byId('save-current').textContent = isRoute ? describeRoute(savedJump(item)) : item.host || t('未设置');
    byId('save-next').textContent = isRoute ? describeRoute(jump) : host;
    const summary = byId('save-test');
    if (isRoute) {
      const aliases = state.entries.filter(entry => entry.device_id === item.device_id).map(entry => entry.alias);
      summary.textContent = t('此修改会更新这些 SSH 别名的默认路径：{aliases}。', {aliases: aliases.join(t('、'))});
    } else {
      const report = currentReport(item, host, 'direct');
      summary.textContent = report ?
        t('最近诊断') + ' · ' + timeLabel(report.checked_at) + ' · ' + (message(report.ssh.message || report.message) || t('握手尚未完成。')) :
        t('这个新地址尚无诊断记录。');
    }
    const diff = byId('diff');
    diff.replaceChildren();
    for (const line of (result.diff || t('无配置差异。')).split('\n')) {
      const tone = {'+': 'diff-add', '-': 'diff-remove', '@': 'diff-hunk'}[line[0]];
      diff.append(element('span', tone, line), document.createTextNode('\n'));
    }
    byId('save-dialog').showModal();
  } catch (error) {
    status(source, error.message, true);
  } finally {
    action = undefined;
    renderActions();
  }
}

async function saveChange() {
  if (!preview || action) return;
  const {request, key, type, source} = preview;
  const isRoute = type === 'route';
  action = 'save';
  byId('confirm-save').disabled = true;
  byId('cancel-save').disabled = true;
  status(source);
  try {
    const result = await api('/api/save', request);
    if (isRoute) routeChoices.delete(key);
    else draft.delete(key);
    byId('save-dialog').close();
    const savedMessage = isRoute ? t('默认路径已保存到 SSH 配置。') : t('地址已保存，SSH 配置与地址历史已更新。');
    status('page-message', result.inventory_warning, Boolean(result.inventory_warning));
    try {
      await loadInventory();
      status(source, savedMessage);
    } catch {
      status('page-message', savedMessage + ' ' + t('台账刷新失败，请点击「重新读取」。'), true);
    }
  } catch (error) {
    byId('save-dialog').close();
    status(source, error.message, true);
  } finally {
    preview = undefined;
    action = undefined;
    byId('confirm-save').disabled = false;
    byId('cancel-save').disabled = false;
    renderActions();
  }
}

async function connect() {
  const item = selectionItem();
  if (!item || byId('connect').disabled) return;
  action = 'connect';
  renderActions();
  status('connect-status');
  const plan = routePlan(item);
  try {
    await api('/api/connect', {device_id: item.device_id, kind: item.kind,
      terminal: byId('terminal').value, revision: state.revision,
      ...(plan.mode === 'direct' && savedJump(item) ? {mode: 'direct'} : {}),
      ...(plan.mode === 'jump' ? {mode: 'jump', jump_alias: plan.jump} : {}),
    });
    status('connect-status', t('已请求打开终端。'));
  } catch (error) {
    status('connect-status', error.message, true);
  } finally {
    action = undefined;
    renderActions();
  }
}

byId('inventory-link').href = '/' + location.hash;
byId('settings').href = '/settings' + location.hash;
byId('add-device').href = '/settings?add=1' + location.hash;
byId('search').addEventListener('input', () => { if (state) renderTable(); });
byId('route-choice').addEventListener('change', event => {
  const item = selectionItem();
  if (!item || action) return;
  const choice = event.target.value;
  if (choice === 'auto') routeChoices.delete(keyOf(item));
  else routeChoices.set(keyOf(item), choice);
  status('route-status');
  status('edit-status');
  status('connect-status');
  renderActions();
  renderReport();
});
byId('save-route').addEventListener('click', () => previewChange('route'));
byId('target').addEventListener('input', () => {
  const item = selectionItem();
  const host = byId('target').value.trim();
  if (host !== item.host) draft.set(keyOf(item), byId('target').value);
  else draft.delete(keyOf(item));
  status('edit-status');
  status('address-status');
  renderActions();
  renderReport();
});
byId('target').addEventListener('keydown', event => { if (event.key === 'Enter') diagnose(); });
byId('diagnose').addEventListener('click', diagnose);
byId('preview').addEventListener('click', () => previewChange('address'));
byId('confirm-save').addEventListener('click', saveChange);
byId('save-dialog').addEventListener('cancel', event => { if (action === 'save') event.preventDefault(); });
byId('save-dialog').addEventListener('close', () => { preview = undefined; });
byId('rename-form').addEventListener('submit', saveName);
byId('cancel-rename').addEventListener('click', () => byId('rename-dialog').close());
byId('rename-dialog').addEventListener('cancel', event => { if (action === 'rename') event.preventDefault(); });
byId('rename-dialog').addEventListener('close', () => { renameTarget = undefined; });
byId('connection-note').addEventListener('input', () => {
  const item = selectionItem();
  const text = noteValue();
  if (text === savedNote(item)) noteDrafts.delete(keyOf(item));
  else noteDrafts.set(keyOf(item), text);
  status('note-status');
  renderActions();
});
byId('save-note').addEventListener('click', saveConnectionNote);
byId('copy-ai-config').addEventListener('click', async () => {
  const item = selectionItem();
  if (!item?.alias) return;
  const lookup = state.paths.lookup || state.paths.project + '/ssh_lookup.py';
  const command = "/usr/bin/python3 '" + lookup.replaceAll("'", "'\\''") + "' " + item.alias;
  const instruction = t('请先运行 {command}，读取这个 SSH 别名的地址、跳板和连接备注。确认网络条件后，再按任务要求用 SSH 别名连接。', {command});
  try {
    await navigator.clipboard.writeText(instruction);
    status('note-status', t('已复制给 AI 的提示。'));
  } catch {
    status('note-status', t('无法访问剪贴板。配置位于 {path}。', {path: state.paths.managed}), true);
  }
});
byId('connect').addEventListener('click', connect);
byId('refresh-network').addEventListener('click', () => loadNetwork(true));
byId('open-guide').addEventListener('click', () => byId('guide').showModal());
byId('back-to-list').addEventListener('click', () => {
  const button = selectedButton();
  if (button) {
    button.focus({preventScroll: true});
    button.scrollIntoView({block: 'center'});
  } else {
    byId('search').focus();
  }
});
byId('copy').addEventListener('click', async () => {
  try {
    await navigator.clipboard.writeText(byId('ssh-command').textContent);
    status('connect-status', t('SSH 命令已复制。'));
  } catch {
    status('connect-status', t('无法复制。可以手动选择下面的命令。'), true);
  }
});
byId('reload').addEventListener('click', async () => {
  if (action) return;
  action = 'reload';
  renderActions();
  try {
    await loadInventory();
    status('page-message', draft.size || noteDrafts.size ? t('配置已重新读取，待保存的编辑仍保留。') : t('已重新读取本机 SSH 配置。'));
  } catch (error) {
    status('page-message', error.message, true);
  } finally {
    action = undefined;
    renderActions();
  }
});
window.addEventListener('beforeunload', event => {
  if (draft.size || noteDrafts.size) {
    event.preventDefault();
    event.returnValue = '';
  }
});
document.addEventListener('ssh-language-change', () => {
  if (state) renderInventory();
  loadNetwork(true);
});
document.addEventListener('visibilitychange', () => { if (!document.hidden) loadNetwork(); });
setInterval(loadNetwork, 5000);
loadNetwork(true);
loadInventory().catch(error => {
  byId('inventory-count').textContent = t('读取失败');
  status('page-message', error.status === 403 ? t('请通过 ssh-manager 打开本次会话的完整链接。') : error.message, true);
});
