'use strict';

/* DTUCloudRelay 管理后台前端
 * 依赖：无（原生 JS + Bootstrap 5 仅用于样式与 Tab 切换）
 * 数据面：总览/设备 2 秒轮询，日志走 SSE 实时推送。
 */

const POLL_MS = 2000;
const MAX_LOG_ROWS = 2000;
const LEVEL_ORDER = { DEBUG: 10, INFO: 20, WARN: 30, ERROR: 40 };

const $ = (id) => document.getElementById(id);

/* ------------------------------------------------------------------ */
/* 通用工具                                                             */
/* ------------------------------------------------------------------ */
function esc(value) {
  return String(value === null || value === undefined ? '' : value).replace(
    /[&<>"']/g,
    (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])
  );
}

function humanBytes(n) {
  n = Number(n) || 0;
  if (n < 1024) return n + ' B';
  const units = ['KB', 'MB', 'GB', 'TB'];
  let v = n / 1024, i = 0;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
  return v.toFixed(2) + ' ' + units[i];
}

function parseTs(text) {
  if (!text) return null;
  const d = new Date(String(text).replace(' ', 'T'));
  return isNaN(d.getTime()) ? null : d;
}

function relTime(text) {
  const d = parseTs(text);
  if (!d) return '—';
  const sec = Math.floor((Date.now() - d.getTime()) / 1000);
  if (sec < 0) return '刚刚';
  if (sec < 60) return sec + ' 秒前';
  if (sec < 3600) return Math.floor(sec / 60) + ' 分钟前';
  if (sec < 86400) return Math.floor(sec / 3600) + ' 小时前';
  return Math.floor(sec / 86400) + ' 天前';
}

function fmtDuration(totalSeconds) {
  const s = Math.max(0, Math.floor(totalSeconds));
  const days = Math.floor(s / 86400);
  const hh = String(Math.floor((s % 86400) / 3600)).padStart(2, '0');
  const mm = String(Math.floor((s % 3600) / 60)).padStart(2, '0');
  const ss = String(s % 60).padStart(2, '0');
  return (days > 0 ? days + '天 ' : '') + hh + ':' + mm + ':' + ss;
}

async function api(path, options) {
  const resp = await fetch(path, options);
  const text = await resp.text();
  let body = null;
  try { body = text ? JSON.parse(text) : null; } catch (e) { body = { raw: text }; }
  if (!resp.ok) {
    // 会话过期 / 未登录：直接跳登录页，而不是让每个调用点各自处理。
    // 这里是全站唯一的 fetch 出口，所以 50 多处调用一行都不用改。
    // 后端刻意**不返回 WWW-Authenticate**，浏览器因此不会弹原生框 ——
    // 那个框盖在页面上、没法登出、也没法换账号，正是我们要替掉的东西。
    if (resp.status === 401) {
      location.href = '/login?next=' + encodeURIComponent(location.pathname + location.search);
      // 跳转不会立刻生效，先返回一个空对象让调用方把这一轮渲染跑完
      return {};
    }
    throw Object.assign(new Error('HTTP ' + resp.status), { body, status: resp.status });
  }
  return body;
}

function setBadge(el, text, cls) {
  el.className = 'badge ' + cls;
  el.textContent = text;
}

/* ------------------------------------------------------------------ */
/* 系统总览                                                             */
/* ------------------------------------------------------------------ */
let uptimeBase = 0;
let uptimeAt = 0;

function renderUptime() {
  $('ovUptime').textContent = fmtDuration(uptimeBase + (Date.now() - uptimeAt) / 1000);
}

async function pollOverview() {
  const d = await api('/api/overview');
  // 401 时 api() 返回空对象并已安排跳转 —— 这里直接收手，
  // 免得在"即将离开页面"的几百毫秒里把界面刷成一片"异常"。
  if (!d || !d.listeners) return;

  setBadge(
    $('statusBadge'),
    d.status === 'ok' ? '运行中' : '异常',
    d.status === 'ok' ? 'bg-success' : 'bg-danger'
  );
  $('ovStatus').innerHTML =
    '<span class="badge ' + (d.status === 'ok' ? 'bg-success' : 'bg-danger') + '">' +
    (d.status === 'ok' ? '运行中' : '监听异常') + '</span>' +
    ' <span class="text-secondary fs-6">v' + esc(d.version) + '</span>';

  $('ovOnline').textContent = d.online_count;
  $('ovTotal').textContent = d.total_devices;
  $('ovBound').textContent = d.bound_count;
  $('onlineBadge').textContent = d.online_count;

  uptimeBase = d.uptime_seconds;
  uptimeAt = Date.now();
  renderUptime();

  $('ovDtuListen').textContent = d.listeners.dtu || '未监听';
  $('ovLocalListen').textContent = d.listeners.local || '未监听';
  $('ovWebListen').textContent = location.host;
  $('listenerInfo').textContent = 'DTU ' + (d.listeners.dtu || '—') + ' · 本地 ' + (d.listeners.local || '—');

  $('ovRx').textContent = humanBytes(d.total_rx_bytes);
  $('ovTx').textContent = humanBytes(d.total_tx_bytes);
  $('ovConnects').textContent = d.stats.total_connects;
  $('ovRejected').textContent = d.stats.rejected;

  // 只有启用了认证才显示「退出登录」—— 免认证时点了会跳到一个登录页，
  // 而那个页面上没有密码可填（后端返回 400），纯属误导。
  $('logoutBtn').classList.toggle('d-none', !d.auth_enabled);

  renderContainerHint(d.in_container);
  renderDefaultCredHint(d.default_password);
}

//: 容器提示只渲染一次（每 2 秒重画一遍 alert 会让 hover 中的提示闪烁）。
//: null = 还没渲染过，undefined 之外的任何值都可能随配置变化，所以只在首次决定。
let containerHintDone = false;

function renderContainerHint(inContainer) {
  if (containerHintDone) return;
  containerHintDone = true;
  if (!inContainer) return;

  // 容器里改端口只生效一半：容器内真的换了，宿主机的端口映射不会跟着变
  // （Docker 在容器创建时就固定了）。这是机制，代码改不了，只能在改之前说清楚。
  $('containerHint').innerHTML =
    '<div class="alert alert-warning small">' +
    '<strong>当前运行在容器里：改这里的端口只生效一半。</strong><br>' +
    '容器<strong>内部</strong>会真的换端口，但宿主机的端口映射不会跟着变' +
    '（Docker 在容器创建时就固定了），结果是服务改了、现场 DTU 拿到 ' +
    '<code>Connection refused</code>。两种做法：<br>' +
    '① 容器内外一起改 —— compose 的 <code>ports</code> 与这里同时改；<br>' +
    '② 改用 <code>docker-compose.host.yml</code> 部署（host 网络模式），' +
    '改这里就<strong>完全生效</strong>，顺带修好「本地接入白名单」只看到 ' +
    'Docker 网关 IP 的问题。' +
    '</div>';
}

//: 默认口令提示。与容器提示不同，这条**不锁死只渲染一次** ——
//: 它在用户改完密码后必须消失。改密码会踢掉所有会话（web.py），
//: 页面随即跳登录页重来，所以下一次渲染时它自然就没了；
//: 这里仍然按当前值重画，不依赖那个跳转。
function renderDefaultCredHint(isDefault) {
  const box = $('defaultCredHint');
  if (!isDefault) {
    box.innerHTML = '';
    return;
  }
  if (box.firstChild) return;   // 已渲染，别每 2 秒重画一遍（会让 hover 闪烁）

  // 口令本身不写进页面：这里只需要让用户知道"现在这个能被人猜到"。
  box.innerHTML =
    '<div class="alert alert-danger small">' +
    '<strong>后台仍在使用出厂默认账号（用户名 admin / 口令 123456）。</strong><br>' +
    '这个口令是公开的，任何知道本工具的人都能登进来 —— ' +
    '它只挡得住自动扫描器。<strong>公网部署请立即在下面改成自己的密码</strong>' +
    '（用户名可以一起改）。' +
    '</div>';
}

/* ------------------------------------------------------------------ */
/* 设备状态 + 台账（D15）                                                */
/* ------------------------------------------------------------------ */
let regModal = null;
let monModal = null;
let grpPickModal = null;
let grpManageModal = null;
//: 最近一次拉到的设备行，供「修改登记」弹窗回填备注名/备注（不必再发一次请求）
let lastDevices = [];
//: 当前表格里真正渲染出来的行（筛选后）。批量操作只认这些 ——
//: 勾了"仅在线"再点全选，不该把被筛掉的离线行一起删掉。
let visibleDevices = [];
//: 勾选框状态：device_key → true。整表每 2 秒重渲染一次，所以必须存在 DOM 之外，
//: 否则每次轮询都会把用户勾的东西抹掉。
const selectedKeys = new Set();
//: 分组清单（/api/groups）。只用来渲染筛选下拉与两个弹窗的下拉，不进设备表。
let groupList = [];
//: 上一次渲染进下拉的分组清单签名。轮询每 2 秒来一次，若无脑重建 <option>，
//: 用户正在选的筛选项会被重置回第一项 —— 所以只在签名变化时才重建。
let groupSig = '';
//: 「设置分组」弹窗此刻作用于哪些设备（单台 = 长度 1，批量 = 选中集）。
let grpPickKeys = [];

/* 拉一次分组清单。与设备轮询分开，因为分组的变化远没有设备状态频繁 ——
 * 建/改/删分组之后手动调一次即可，不必每 2 秒来一遍。 */
async function loadGroups() {
  const d = await api('/api/groups');
  if (!d || !Array.isArray(d.items)) return;
  groupList = d.items;
  const sig = d.items.map((g) => g.group_id + ':' + g.name).join('|');
  if (sig !== groupSig) {
    groupSig = sig;
    renderGroupFilterOptions();
  }
  renderGroupRows();
}

/* 分组筛选下拉。第一项「全部分组」与第二项「仅未分组」是固定项，
 * 其余按分组清单重建 —— 重建时必须保住用户当前选中的值，否则每 2 秒跳回「全部」。 */
function renderGroupFilterOptions() {
  const sel = $('devGroupFilter');
  if (!sel) return;
  const keep = sel.value;
  sel.innerHTML =
    '<option value="all">全部分组</option>' +
    '<option value="none">仅未分组</option>' +
    groupList
      .map((g) => '<option value="' + esc(g.group_id) + '">' + esc(g.name) + '</option>')
      .join('');
  // 保不住就退回「全部分组」：某个分组刚被删掉时，停在它上面会让页面看起来是空的
  sel.value = keep;
  if (sel.value !== keep) sel.value = 'all';
}

async function pollDevices() {
  const d = await api('/api/devices');
  // 同 pollOverview：401 已安排跳转，别再用空数据刷一遍表格
  if (!d || !Array.isArray(d.items)) return;
  lastDevices = d.items;
  const keyword = $('devSearch').value.trim().toLowerCase();
  const mode = $('devFilter').value;
  const regMode = $('devRegFilter').value;
  const grpMode = $('devGroupFilter').value;

  const rows = d.items.filter((it) => {
    if (mode === 'online' && !it.online) return false;
    if (mode === 'offline' && it.online) return false;
    if (regMode === 'registered' && !it.registered) return false;
    if (regMode === 'unregistered' && it.registered) return false;
    // 分组筛选：「未分组」是一个真实存在的状态（组被删掉、或从没分过），
    // 所以它和"某个具体分组"并列成两个分支，而不是靠 group_id 为空来顺带覆盖。
    if (grpMode === 'none' && it.group_id !== null && it.group_id !== undefined) return false;
    if (grpMode !== 'all' && grpMode !== 'none' && String(it.group_id) !== grpMode) return false;
    if (keyword) {
      const hay = (it.device_key + ' ' + (it.alias || '') + ' ' + (it.ip || '') + ' ' +
        (it.group_name || '')).toLowerCase();
      if (hay.indexOf(keyword) === -1) return false;
    }
    return true;
  });

  const body = $('devBody');
  if (!rows.length) {
    body.innerHTML =
      '<tr><td colspan="15" class="text-center text-secondary py-4">' +
      (d.total === 0
        ? '暂无设备接入。请将 DTU 的服务器地址配置为「' + esc($('listenerInfo').textContent) + '」中的 DTU 端口。'
        : '没有符合筛选条件的设备。') +
      '</td></tr>';
  } else {
    body.innerHTML = rows.map(deviceRow).join('');
  }

  // 勾选状态与行一起重算：设备掉线/上线会改变勾选框的可用性，而整表是重渲染的，
  // 光靠 DOM 上的 checked 属性留不住用户的选择（所以上面用 selectedKeys 存）。
  visibleDevices = rows;
  pruneSelection(rows);
  syncSelectionUI();

  $('onlineBadge').textContent = d.online;
  $('devUpdated').textContent = '更新于 ' + new Date().toLocaleTimeString('zh-CN');
}

/* 选中集合只保留"此刻还看得见、且还能删"的行。
 * 两条都必要：
 *   · 行已离线/上线会改变可否删除 —— 在线行必须立刻从选中里摘掉，
 *     否则「删除选中」会撞上后端 409；
 *   · 行被筛掉（或已删除）就该从计数里消失，否则工具栏显示"已选 12 台"
 *     而屏幕上只勾得到 3 个，用户没法核对到底要删什么。 */
function pruneSelection(rows) {
  const selectable = new Map();
  rows.forEach((it) => {
    if (canPurgeDevice(it)) selectable.set(it.device_key, true);
  });
  [...selectedKeys].forEach((key) => {
    if (!selectable.has(key)) selectedKeys.delete(key);
  });
}

/* 与后端 DELETE /api/devices/{key} 的 409 判据、以及行内「删除」按钮的
 * canPurge = !online 是同一个条件的三处落点，改一处必须同步另外两处。 */
function canPurgeDevice(it) {
  return !it.online;
}

function syncSelectionUI() {
  const count = selectedKeys.size;
  const all = $('devSelectAll');
  all.checked = count > 0 && count === visibleDevices.filter(canPurgeDevice).length;
  all.indeterminate = count > 0 && !all.checked;

  const btn = $('devPurgeSelected');
  btn.disabled = count === 0;
  btn.textContent = count ? '删除选中（' + count + '）' : '删除选中';

  // 「设置分组」的可用性只看"有没有勾中东西"，与 canPurgeDevice 无关 ——
  // 在线设备也能分组（分组不影响连接），这是它与「删除选中」的关键差别。
  const gbtn = $('devGroupSelected');
  gbtn.disabled = count === 0;
  gbtn.textContent = count ? '设置分组（' + count + '）' : '设置分组';
}

/* 分组徽标：有组 → 蓝底组名；未分组 → 灰色「未分组」。
 * 两种状态都可点（点开「设置分组」弹窗），所以用 button 而不是纯 span ——
 * 未分组的设备同样需要能分组，做成不可点会让"新设备上线后归类"多绕一步。 */
function groupBadge(it) {
  const label = it.group_name ? esc(it.group_name) : '未分组';
  const cls = it.group_name ? 'text-bg-primary' : 'text-bg-light border';
  return (
    '<button type="button" class="badge ' + cls + ' dev-group" ' +
    'data-key="' + esc(it.device_key) + '" ' +
    'title="点击设置分组">' + label + '</button>'
  );
}

/* 登记状态徽标：已登记 → 绿色；未登记 → 灰色 + 一个「加入台账」入口。
 * 未登记不影响任何功能（D15），所以这里只是标记，绝不出现"未登记不可用"的暗示。 */
function registryBadge(it) {
  if (it.registered) {
    return '<span class="badge text-bg-success">已登记</span>';
  }
  return (
    '<span class="badge text-bg-secondary">未登记</span> ' +
    '<button type="button" class="btn btn-link btn-sm p-0 align-baseline reg-add" ' +
    'data-key="' + esc(it.device_key) + '">加入台账</button>'
  );
}

function deviceRow(it) {
  const online = !!it.online;
  // 「删除」按钮只对**在线设备**隐藏（后端 409 拒绝，摆一个必然失败的按钮没意义）。
  // 其余一律显示 —— 台账里那些"登记了但从未上线"的预录设备同样要能删掉，
  // 否则录错一个标识就只能去动数据库。
  const canPurge = canPurgeDevice(it);
  const dot = online
    ? '<span class="dot dot-on"></span>在线'
    : '<span class="dot dot-off"></span>离线';

  const stale = online && it.last_seen && (Date.now() - (parseTs(it.last_seen) || 0)) > 60000;

  const bound = it.bound
    ? '<span class="badge text-bg-primary">透传中</span>' +
      (it.bound_by ? '<div class="small text-secondary">' + esc(it.bound_by) + '</div>' : '')
    : online
      ? '<span class="badge text-bg-light border">未配对</span>'
      : '<span class="text-secondary">—</span>';

  const reconnect = it.conn_count > 1
    ? '<span class="badge text-bg-warning">' + it.conn_count + ' 次</span>'
    : '<span class="text-secondary">' + (it.conn_count || 1) + ' 次</span>';

  // 没有注册 ID ⇒ 标识是回落的源 IP。挂个黄色角标 ——
  // 这是排查 DTU 注册包配置问题的第一现场（§7.2）
  const keyCell =
    '<span class="font-monospace">' + esc(it.device_key) + '</span>' +
    (it.register_id
      ? ''
      : ' <span class="badge text-bg-warning" title="未收到注册包，设备标识回落为源 IP">无注册包</span>');

  const actions = [];
  actions.push(
    '<button type="button" class="btn btn-sm btn-outline-primary dev-monitor" ' +
    'data-key="' + esc(it.device_key) + '">监测</button>'
  );
  if (it.registered) {
    actions.push(
      '<button type="button" class="btn btn-sm btn-outline-secondary dev-edit" ' +
      'data-key="' + esc(it.device_key) + '">修改</button>'
    );
    actions.push(
      '<button type="button" class="btn btn-sm btn-outline-danger dev-unreg" ' +
      'data-key="' + esc(it.device_key) + '">移除登记</button>'
    );
  }
  // 彻底删除：devices 行 + 日志 + 台账一起删。与「移除登记」语义不同，
  // 所以两种按钮都保留，各自标清后果。在线设备后端会拒绝（409），这里直接不渲染。
  if (canPurge) {
    actions.push(
      '<button type="button" class="btn btn-sm btn-outline-danger dev-purge" ' +
      'data-key="' + esc(it.device_key) + '" ' +
      'title="彻底删除该设备的记录、日志与登记">删除</button>'
    );
  }

  return (
    '<tr class="' + (online ? '' : 'row-offline') + '">' +
    '<td class="text-center">' +
      '<input class="form-check-input m-0 dev-pick" type="checkbox" ' +
      'data-key="' + esc(it.device_key) + '"' +
      (canPurge ? '' : ' disabled title="设备在线，请先断开再删除"') +
      (selectedKeys.has(it.device_key) ? ' checked' : '') + '>' +
    '</td>' +
    '<td class="text-nowrap">' + registryBadge(it) + '</td>' +
    '<td>' + keyCell + '</td>' +
    '<td>' + esc(it.alias || '—') + '</td>' +
    '<td class="text-nowrap">' + groupBadge(it) + '</td>' +
    '<td class="text-nowrap">' + dot + '</td>' +
    '<td class="font-monospace">' + esc(it.ip || '—') + '</td>' +
    '<td class="small">' + esc(it.online_since || '—') + '</td>' +
    '<td class="small ' + (stale ? 'text-warning-emphasis fw-semibold' : '') + '">' +
      esc(relTime(it.last_seen)) + '</td>' +
    '<td class="text-end font-monospace">' + humanBytes(it.rx_bytes) + '</td>' +
    '<td class="text-end font-monospace">' + humanBytes(it.tx_bytes) + '</td>' +
    '<td class="text-center">' + reconnect + '</td>' +
    '<td>' + bound + '</td>' +
    '<td class="small text-secondary">' + esc(closeReasonText(it.last_close_reason)) + '</td>' +
    '<td class="text-center text-nowrap">' +
      (actions.join(' ') || '<span class="text-secondary">—</span>') + '</td>' +
    '</tr>'
  );
}

function openRegistryModal(key, entry) {
  $('regModalTitle').textContent = entry ? '修改登记' : '登记设备';
  $('regKey').value = key || '';
  // 标识是主键：改标识等于换一台设备登记，不如让用户删了重加，语义更清楚
  $('regKey').readOnly = !!entry;
  $('regAlias').value = entry ? entry.alias : '';
  $('regNote').value = entry ? entry.note : '';
  $('regError').textContent = '';
  $('regKeyHint').textContent = entry
    ? '设备标识是主键，不可修改。'
    : '必须与设备页「设备标识」列完全一致。';
  regModal.show();
}

async function saveRegistry() {
  const key = $('regKey').value.trim();
  if (!key) {
    $('regError').textContent = '设备标识不能为空';
    return;
  }
  $('regSave').disabled = true;
  try {
    await api('/api/registry', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        register_id: key,
        alias: $('regAlias').value.trim(),
        note: $('regNote').value.trim(),
      }),
    });
    regModal.hide();
    await safe(pollDevices);
  } catch (err) {
    $('regError').textContent = (err.body && err.body.error) || err.message;
  } finally {
    $('regSave').disabled = false;
  }
}

async function removeRegistry(key) {
  const ok = window.confirm(
    '确定移除「' + key + '」的登记吗？\n\n' +
    '只会删掉这条登记信息，该设备的历史流量与重连统计都会保留。'
  );
  if (!ok) return;
  try {
    await api('/api/registry/' + encodeURIComponent(key), { method: 'DELETE' });
    await safe(pollDevices);
  } catch (err) {
    window.alert('移除失败：' + ((err.body && err.body.error) || err.message));
  }
}

/* 彻底删除一台设备：devices 行 + 它的日志 + 台账登记 + 分组归属，四处一起删。
 * 与「移除登记」是两件不同的事，确认文案必须把差别说透 ——
 * 用户以为只是取消登记、结果把历史流量删了，是没法恢复的。 */
async function purgeDevice(key) {
  const it = lastDevices.find((d) => d.device_key === key) || {};
  const ok = window.confirm(
    '确定彻底删除设备「' + key + '」吗？\n\n' +
    '会一并删除：\n' +
    '  · 该设备的记录（累计收发 ' + humanBytes(it.rx_bytes) + ' / ' + humanBytes(it.tx_bytes) +
    '、重连 ' + (it.conn_count || 0) + ' 次）\n' +
    '  · 该设备相关的全部日志\n' +
    '  · 台账里的登记（若有）\n' +
    '  · 分组归属（若有）\n\n' +
    '此操作不可撤销。设备下次上线会被当成一台全新的设备。\n\n' +
    '（只想取消登记、保留历史？请改用「移除登记」。）'
  );
  if (!ok) return;
  try {
    await api('/api/devices/' + encodeURIComponent(key), { method: 'DELETE' });
    await safe(pollDevices);
  } catch (err) {
    window.alert('删除失败：' + ((err.body && err.body.error) || err.message));
  }
}

/* ------------------------------------------------------------------ */
/* 设备分组（D25）                                                      */
/* ------------------------------------------------------------------ */

/* 打开「设置分组」弹窗。keys 是作用对象：行内徽标传 [单台]，工具栏传 [...selectedKeys]。
 * 预选值只在**单台**时有意义 —— 多台设备本来就可能分属不同组，
 * 硬选一个出来等于暗示"它们现在都在这组"，所以批量时停在「（未分组）」不预选。 */
function openGroupPickModal(keys) {
  grpPickKeys = keys.slice();
  const single = grpPickKeys.length === 1
    ? lastDevices.find((d) => d.device_key === grpPickKeys[0])
    : null;
  const sel = $('grpPickSelect');
  sel.innerHTML =
    '<option value="">（未分组）</option>' +
    groupList
      .map((g) => '<option value="' + esc(g.group_id) + '">' + esc(g.name) + '</option>')
      .join('');
  sel.value = single && single.group_id !== null && single.group_id !== undefined
    ? String(single.group_id)
    : '';
  $('grpPickHint').textContent = single
    ? '当前：' + (single.group_name || '未分组') + '。选「（未分组）」即移出分组。'
    : '将作用于勾选的 ' + grpPickKeys.length + ' 台设备。选「（未分组）」即把它们移出分组。';
  $('grpPickError').textContent = '';
  grpPickModal.show();
}

async function saveGroupPick() {
  if (!grpPickKeys.length) return;
  const raw = $('grpPickSelect').value;
  $('grpPickSave').disabled = true;
  try {
    await api('/api/groups/assign', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        device_keys: grpPickKeys,
        // 空串 = 移出分组，后端按 null 处理
        group_id: raw === '' ? null : Number(raw),
      }),
    });
    grpPickModal.hide();
    // 分组数变了（成员数）要重拉一次，否则「分组管理」里的设备数是旧的
    await safe(loadGroups);
    await safe(pollDevices);
  } catch (err) {
    $('grpPickError').textContent = (err.body && err.body.error) || err.message;
  } finally {
    $('grpPickSave').disabled = false;
  }
}

/* 分组管理弹窗：列表 + 新建。改名走行内 prompt 式的就地编辑太容易误操作，
 * 统一成"点改名 → 弹一个输入框 → 保存"，与其它弹窗的交互一致。 */
function renderGroupRows() {
  const body = $('grpBody');
  if (!body) return;
  if (!groupList.length) {
    body.innerHTML =
      '<tr><td colspan="5" class="text-center text-secondary py-3" id="grpEmpty">' +
      '还没有分组。在下面新建一个，然后在设备页把设备归进去。' +
      '</td></tr>';
    return;
  }
  body.innerHTML = groupList.map((g) =>
    '<tr>' +
    '<td>' + esc(g.name) + '</td>' +
    '<td class="small text-secondary">' + esc(g.note || '—') + '</td>' +
    '<td class="text-center">' + (g.device_count || 0) + '</td>' +
    '<td class="small">' + esc(g.created_at || '—') + '</td>' +
    '<td class="text-center text-nowrap">' +
      '<button type="button" class="btn btn-sm btn-outline-secondary grp-edit" ' +
      'data-gid="' + esc(g.group_id) + '">改名</button> ' +
      '<button type="button" class="btn btn-sm btn-outline-danger grp-del" ' +
      'data-gid="' + esc(g.group_id) + '">删除</button>' +
    '</td>' +
    '</tr>'
  ).join('');
}

async function createGroup() {
  const name = $('grpNewName').value.trim();
  if (!name) {
    $('grpManageError').textContent = '分组名称不能为空';
    return;
  }
  $('grpNewSave').disabled = true;
  try {
    await api('/api/groups', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: name, note: $('grpNewNote').value.trim() }),
    });
    $('grpNewName').value = '';
    $('grpNewNote').value = '';
    $('grpManageError').textContent = '';
    await safe(loadGroups);
    await safe(pollDevices);
  } catch (err) {
    $('grpManageError').textContent = (err.body && err.body.error) || err.message;
  } finally {
    $('grpNewSave').disabled = false;
  }
}

async function renameGroup(gid) {
  const g = groupList.find((x) => String(x.group_id) === String(gid));
  if (!g) return;
  const name = window.prompt('修改分组名称（备注可在下方新建区之外单独改，此处只改名字）', g.name);
  if (name === null) return;
  const trimmed = name.trim();
  if (!trimmed || trimmed === g.name) return;
  try {
    await api('/api/groups', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ group_id: g.group_id, name: trimmed, note: g.note || '' }),
    });
    await safe(loadGroups);
    await safe(pollDevices);
  } catch (err) {
    $('grpManageError').textContent = (err.body && err.body.error) || err.message;
  }
}

/* 删除分组：确认文案要把"不删设备"说透 —— 用户最怕的是点一下把组里的设备一起删了。
 * 成员数是现成的（list_groups 带 device_count），直接报出来让人核对。 */
async function deleteGroup(gid) {
  const g = groupList.find((x) => String(x.group_id) === String(gid));
  if (!g) return;
  const n = g.device_count || 0;
  const ok = window.confirm(
    '确定删除分组「' + g.name + '」吗？\n\n' +
    (n
      ? '组内 ' + n + ' 台设备会回到「未分组」—— 它们照常在线、照常透传，只是不再有分组。\n'
      : '这个分组目前没有设备。\n') +
    '\n不会删除：设备记录、台账登记、日志。'
  );
  if (!ok) return;
  try {
    await api('/api/groups/' + encodeURIComponent(gid), { method: 'DELETE' });
    await safe(loadGroups);
    await safe(pollDevices);
  } catch (err) {
    $('grpManageError').textContent = (err.body && err.body.error) || err.message;
  }
}

/* 批量删除：把「删除选中」与「清理垃圾行」两条入口收敛到同一个执行器。
 *
 * 后端没有批量接口，也刻意不加 —— 单进程单账号后台，几十个 DELETE 走的是同一条
 * 已有路径（409 判据、四处同删、落库后返回），多一个批量接口就多一份要同步维护的
 * 语义。这里顺序发请求即可，几十条在局域网/云服务器上不到一秒。
 *
 * **一台一台报结果**：中间失败（比如设备在这几百毫秒里上线了 → 409）不能中断整批，
 * 更不能让人以为全删了。结束后把失败的原样列出来。 */
async function purgeMany(keys) {
  if (!keys.length) return;

  // 与单台删除同一套文案口径：把"删了什么"逐项说清，不可撤销要写明
  const rows = keys.map((k) => lastDevices.find((d) => d.device_key === k) || { device_key: k });
  const totalRx = rows.reduce((sum, r) => sum + (Number(r.rx_bytes) || 0), 0);
  const totalTx = rows.reduce((sum, r) => sum + (Number(r.tx_bytes) || 0), 0);
  const registered = rows.filter((r) => r.registered).length;

  const preview = rows.slice(0, 20).map((r) => '  · ' + r.device_key).join('\n');
  const more = rows.length > 20 ? '\n  … 以及另外 ' + (rows.length - 20) + ' 台' : '';

  const ok = window.confirm(
    '确定彻底删除选中的 ' + rows.length + ' 台设备吗？\n\n' +
    preview + more + '\n\n' +
    '会一并删除（每台）：\n' +
    '  · 该设备的记录（合计累计收发 ' + humanBytes(totalRx) + ' / ' + humanBytes(totalTx) +
    '）\n' +
    '  · 该设备相关的全部日志\n' +
    '  · 台账里的登记（若有）\n' +
    '  · 分组归属（若有）\n' +
    (registered
      ? '  · 其中 ' + registered + ' 台已在台账里登记，登记也会一并删掉\n'
      : '') +
    '\n此操作不可撤销。设备下次上线会被当成一台全新的设备。\n\n' +
    '（只想取消登记、保留历史？请改用每行的「移除登记」。）'
  );
  if (!ok) return;

  const btn = $('devPurgeSelected');
  const label = btn.textContent;
  btn.disabled = true;
  const failed = [];
  for (let i = 0; i < keys.length; i++) {
    btn.textContent = '删除中… ' + (i + 1) + '/' + keys.length;
    try {
      await api('/api/devices/' + encodeURIComponent(keys[i]), { method: 'DELETE' });
      selectedKeys.delete(keys[i]);
    } catch (err) {
      failed.push(keys[i] + '（' + ((err.body && err.body.error) || err.message) + '）');
    }
  }
  btn.textContent = label;
  // 先按当前选中集恢复按钮态：万一下面的 pollDevices 失败（safe 会吞掉异常），
  // 按钮不能卡在"删除中…"上变成一块点不动的死板。
  syncSelectionUI();

  await safe(pollDevices);
  if (failed.length) {
    window.alert('有 ' + failed.length + ' 台未能删除：\n\n' + failed.join('\n'));
  }
}

/* 「清理垃圾行」：按与 tools/purge_scan_junk.py 完全一致的判据（离线且未登记）
 * 自动勾选，再走同一个 purgeMany —— 预览、确认、逐台报错都不另写一套。
 *
 * 只勾选**当前筛选可见**的行，不偷偷扩大范围：用户先把筛选调成
 * 「仅离线 + 仅未登记」，得到的就是清理脚本那份名单，一眼可核。 */
function selectJunkRows() {
  const targets = visibleDevices.filter((it) => canPurgeDevice(it) && !it.registered);
  if (!targets.length) {
    window.alert(
      '当前筛选下没有「离线且未登记」的设备。\n\n' +
      '公网扫描器留下的行通常就是这个特征（标识是源 IP、无注册包）。\n' +
      '若页面上仍有这类行，把上方的筛选改成「仅离线 + 仅未登记」再点一次。'
    );
    return;
  }
  selectedKeys.clear();
  targets.forEach((it) => selectedKeys.add(it.device_key));
  syncSelectionUI();
  // 勾完直接进确认框：这一步的语义就是"把这些垃圾清掉"，
  // 让人再去点一次「删除选中」只是多一个可点错的地方。
  purgeMany([...selectedKeys]);
}

/* 台账行里的按钮走事件委托：设备表每 2 秒整体重渲染一次，
 * 逐个绑定既浪费又容易漏绑。 */
function onDeviceRowClick(e) {
  const pick = e.target.closest('.dev-pick');
  if (pick) {
    // 勾选框直接改 DOM 的 checked 状态，不触发重渲染 ——
    // 重渲染会把滚动位置和用户正在输入的内容一起冲掉。
    if (pick.checked) selectedKeys.add(pick.dataset.key);
    else selectedKeys.delete(pick.dataset.key);
    syncSelectionUI();
    return;
  }
  const grp = e.target.closest('.dev-group');
  if (grp) {
    // 行内徽标只作用于这一台；批量入口在工具栏，两者共用同一个弹窗
    openGroupPickModal([grp.dataset.key]);
    return;
  }
  const add = e.target.closest('.reg-add');
  if (add) {
    openRegistryModal(add.dataset.key, null);
    return;
  }
  const edit = e.target.closest('.dev-edit');
  if (edit) {
    const entry = lastDevices.find((it) => it.device_key === edit.dataset.key);
    openRegistryModal(edit.dataset.key, entry || { alias: '', note: '' });
    return;
  }
  const unreg = e.target.closest('.dev-unreg');
  if (unreg) {
    removeRegistry(unreg.dataset.key);
    return;
  }
  const purge = e.target.closest('.dev-purge');
  if (purge) {
    purgeDevice(purge.dataset.key);
    return;
  }
  const mon = e.target.closest('.dev-monitor');
  if (mon) openMonitor(mon.dataset.key);
}

/* ------------------------------------------------------------------ */
/* 报文监测（D16）                                                       */
/* ------------------------------------------------------------------ */
let monSource = null;
let monKey = null;
let monPaused = false;
let monPending = [];
let monRows = 0;

async function openMonitor(key) {
  const row = lastDevices.find((it) => it.device_key === key) || {};
  monKey = key;
  monPaused = false;
  monPending = [];
  monRows = 0;
  $('monKey').textContent = key;
  $('monAlias').textContent = row.alias ? '（' + row.alias + '）' : '';
  $('monView').innerHTML = '<div class="mon-empty">加载中…</div>';
  $('monCount').textContent = '';
  $('monPause').textContent = '暂停';
  setMonState('secondary', '读取中…');
  monModal.show();

  let snap;
  try {
    snap = await api('/api/monitor/' + encodeURIComponent(key));
  } catch (err) {
    setMonState('danger', '读取失败：' + err.message);
    return;
  }

  // 总开关关掉时直接提示，不建立 SSE —— 后台也不会推任何报文
  if (!snap.enabled) {
    setMonState('warning', '报文监测已在系统配置中关闭。');
    $('monView').innerHTML =
      '<div class="mon-empty">报文监测已在系统配置中关闭。<br>' +
      '如需查看，请在「系统配置 → 报文监测」中启用后重试。</div>';
    return;
  }

  renderMonChunks(snap.chunks, false);
  if (snap.bound) {
    setMonState('warning', '已绑定本地连接，监测已停止（缓冲保留最后 ' +
      humanBytes(snap.buffered_bytes) + '）。');
    return;                       // 已绑定：不建立 SSE，只展示静态内容
  }
  if (!snap.online) {
    setMonState('secondary', '设备当前不在线，没有可展示的报文。');
    return;
  }

  setMonState('success', '未绑定 · 实时抓取中');
  connectMonitorStream(key);
}

function setMonState(kind, text) {
  const box = $('monState');
  box.className = 'alert py-2 small alert-' + kind;
  box.textContent = text;
}

function monRow(chunk) {
  return (
    '<div class="mon-row">' +
    '<span class="mon-ts">' + esc(String(chunk.ts || '').slice(11)) + '</span>' +
    '<span class="mon-size">' + chunk.size + ' B</span>' +
    '<span class="mon-hex">' + esc(chunk.hex) + '</span>' +
    (chunk.truncated ? '<span class="mon-truncated">…已截断</span>' : '') +
    '</div>'
  );
}

function renderMonChunks(chunks, stick) {
  const view = $('monView');
  if (!chunks.length && !monRows) {
    view.innerHTML = '<div class="mon-empty">尚未收到任何报文。<br>' +
      '设备连上了但还没发数据 —— 检查 DTU 串口接线与设备供电。</div>';
    return;
  }
  if (monRows === 0) view.innerHTML = '';
  chunks.forEach((c) => {
    view.insertAdjacentHTML('beforeend', monRow(c));
    monRows++;
  });
  if (stick) view.scrollTop = view.scrollHeight;
  $('monCount').textContent = '已显示 ' + monRows + ' 块';
}

function onMonChunk(chunk) {
  if (monPaused) {
    monPending.push(chunk);
    if (monPending.length > 5000) monPending.shift();
    $('monCount').textContent = '已暂停（缓存 ' + monPending.length + ' 块）';
    return;
  }
  renderMonChunks([chunk], true);
}

function connectMonitorStream(key) {
  if (monSource) monSource.close();
  monSource = new EventSource('/api/monitor/' + encodeURIComponent(key) + '/stream');

  monSource.addEventListener('chunk', (e) => {
    try { onMonChunk(JSON.parse(e.data)); } catch (err) { /* 忽略畸形事件 */ }
  });

  // 配对建立（或设备掉线）时服务端会推一条 stopped 并结束这条流。
  // EventSource 收到流结束后会自动重连，所以这里必须显式 close，否则会反复重连。
  monSource.addEventListener('stopped', (e) => {
    let reason = '';
    try { reason = JSON.parse(e.data).reason || ''; } catch (err) { /* 忽略 */ }
    closeMonitorStream();
    if (reason === 'bound') {
      setMonState('warning', '已绑定本地连接，监测已停止（缓冲保留最后 ' + monRows + ' 块）。');
    } else if (reason === 'disabled') {
      setMonState('warning', '报文监测已在系统配置中关闭。');
    } else {
      setMonState('secondary', '设备已离线，监测结束。');
    }
  });

  monSource.onerror = () => {
    // 只在还持有连接时提示；close 之后触发的 error 不该覆盖 stopped 的结论
    if (monSource) setMonState('danger', '监测连接中断，自动重连中…');
  };
}

function closeMonitorStream() {
  if (monSource) {
    monSource.close();
    monSource = null;
  }
}

function closeReasonText(reason) {
  return {
    normal: '正常断开',
    reset: '连接被重置',
    replaced: '被新连接替换',
    error: '读取异常',
    cancelled: '任务取消',
    server_stop: '服务停止',
    server_restart: '服务重启',
  }[reason] || (reason || '—');
}

/* ------------------------------------------------------------------ */
/* 实时日志                                                             */
/* ------------------------------------------------------------------ */
let logSource = null;
let logPaused = false;
let logPending = [];
let logRows = 0;

function passFilter(ev) {
  const level = $('logLevel').value;
  const category = $('logCategory').value;
  const device = $('logDevice').value.trim();

  if (category && ev.category !== category) return false;
  if (device && String(ev.device_key || '').indexOf(device) === -1) return false;
  if (level) {
    const order = LEVEL_ORDER[ev.level] || 20;
    if (level === 'WARN') return order >= LEVEL_ORDER.WARN;
    return ev.level === level;
  }
  return true;
}

function nearBottom() {
  const box = $('logView');
  return box.scrollHeight - box.scrollTop - box.clientHeight < 60;
}

function appendLogRow(ev, stick) {
  if (logRows >= MAX_LOG_ROWS) {
    const first = $('logView').firstElementChild;
    if (first) first.remove();
  } else {
    logRows++;
  }
  const row = document.createElement('div');
  row.className = 'log-row log-' + (ev.level || 'INFO').toLowerCase();
  row.innerHTML =
    '<span class="log-ts">' + esc(ev.ts) + '</span>' +
    '<span class="log-level">' + esc(ev.level) + '</span>' +
    '<span class="log-cat">' + esc(ev.category) + '</span>' +
    '<span class="log-dev">' + esc(ev.device_key || '') + '</span>' +
    '<span class="log-msg">' + esc(ev.message) + '</span>';
  const box = $('logView');
  box.appendChild(row);
  if (stick) box.scrollTop = box.scrollHeight;
}

function onLogEvent(ev) {
  if (logPaused) {
    logPending.push(ev);
    if (logPending.length > 5000) logPending.shift();
    $('logState').textContent = '已暂停（缓存 ' + logPending.length + ' 条）';
    return;
  }
  if (!passFilter(ev)) return;
  appendLogRow(ev, nearBottom());
  $('logCount').textContent = logRows;
}

function connectLogStream() {
  if (logSource) logSource.close();
  logSource = new EventSource('/api/logs/stream');
  logSource.onmessage = (e) => {
    try { onLogEvent(JSON.parse(e.data)); } catch (err) { /* 忽略畸形事件 */ }
  };
  logSource.onerror = () => {
    $('logState').textContent = '连接中断，自动重连中…';
  };
  logSource.onopen = () => {
    if (!logPaused) $('logState').textContent = '实时接收中';
  };
}

async function loadLogHistory() {
  const params = new URLSearchParams({ limit: '200' });
  if ($('logLevel').value) params.set('level', $('logLevel').value);
  if ($('logCategory').value) params.set('category', $('logCategory').value);
  if ($('logDevice').value.trim()) params.set('device_key', $('logDevice').value.trim());

  const d = await api('/api/logs?' + params.toString());
  $('logView').innerHTML = '';
  logRows = 0;
  d.items.slice().reverse().forEach((ev) => appendLogRow(ev, false));
  $('logView').scrollTop = $('logView').scrollHeight;
  $('logCount').textContent = logRows;
}

/* ------------------------------------------------------------------ */
/* 系统配置                                                             */
/* ------------------------------------------------------------------ */
//: 回填失败（<select> 里没有匹配的 option）的字段名。
//: 这些字段绝不参与提交 —— 详见 fillConfig 里的说明。
const brokenFields = new Set();

function fillConfig(values) {
  brokenFields.clear();

  document.querySelectorAll('[data-key]').forEach((el) => {
    const key = el.dataset.key;
    const value = values[key];

    if (el.dataset.type === 'bool') {
      el.checked = value === true || value === 'true' || value === 'True';
      return;
    }

    const want = value === null || value === undefined ? '' : String(value);
    el.value = want;

    // <select> 被赋一个不存在的 option 时会**静默失败**、停在第一项。
    // 若不拦住，collectConfig 就会把"第一项"当成用户的选择提交上去 ——
    // 用户明明只改了保留天数，日志级别却被悄悄改成第一项 DEBUG。
    // 宁可整个字段不提交（后端做的是部分更新），也绝不提交一个错的值。
    if (el.tagName === 'SELECT' && el.value !== want) {
      brokenFields.add(key);
    }
  });
}

function collectConfig() {
  const payload = {};
  document.querySelectorAll('[data-key]').forEach((el) => {
    const key = el.dataset.key;
    if (brokenFields.has(key)) return;

    const type = el.dataset.type;
    if (type === 'bool') payload[key] = el.checked;
    else if (type === 'int') payload[key] = Number(el.value);
    else payload[key] = el.value;
  });
  return payload;
}

async function loadConfig() {
  const d = await api('/api/config');
  fillConfig(d.values);

  // 回填失败的字段必须让人看见，不能只留在控制台 ——
  // 它们已经从提交中剔除了，界面上显示的值不是真实值。
  if (brokenFields.size) {
    console.error('以下配置项无法回填，已从提交中排除：', [...brokenFields]);
    $('cfgState').textContent =
      '⚠ 以下配置项无法回填，保存时不会提交：' + [...brokenFields].join('、');
    return;
  }
  $('cfgState').textContent = '已加载当前配置';
}

function showConfigResult(result) {
  const box = $('cfgAlert');
  box.classList.remove('d-none', 'alert-success', 'alert-warning', 'alert-danger');

  if (!result.ok) {
    box.classList.add('alert-danger');
    box.innerHTML = '<strong>保存失败，配置未生效：</strong><ul class="mb-0">' +
      result.errors.map((e) => '<li>' + esc(e) + '</li>').join('') + '</ul>';
  } else if (result.need_restart.length) {
    box.classList.add('alert-warning');
    box.innerHTML = '<strong>已应用：</strong>' + esc(result.applied.join('、') || '无') +
      '<br><strong>以下配置需重启进程才生效：</strong>' + esc(result.need_restart.join('、'));
  } else {
    box.classList.add('alert-success');
    box.textContent = result.applied.length
      ? '已成功应用：' + result.applied.join('、')
      : '没有需要变更的配置项。';
  }
  box.classList.remove('d-none');
  setTimeout(() => box.classList.add('d-none'), 8000);
}

/* ------------------------------------------------------------------ */
/* 启动与轮询调度                                                       */
/* ------------------------------------------------------------------ */
async function safe(fn) {
  try {
    await fn();
  } catch (err) {
    setBadge($('statusBadge'), '连接断开', 'bg-danger');
  }
}

async function tick() {
  if (document.hidden) return;
  await Promise.all([safe(pollOverview), safe(pollDevices)]);
}

function bindEvents() {
  $('logoutBtn').addEventListener('click', async () => {
    try {
      await api('/api/logout', { method: 'POST' });
    } catch (err) {
      // 登出接口失败也要跳 —— 用户点了「退出登录」却留在页面上，
      // 比"服务端可能还留着一条会话"更让人困惑。
    }
    location.href = '/login';
  });

  $('devSearch').addEventListener('input', () => safe(pollDevices));
  $('devFilter').addEventListener('change', () => safe(pollDevices));
  $('devRegFilter').addEventListener('change', () => safe(pollDevices));
  $('devGroupFilter').addEventListener('change', () => safe(pollDevices));
  $('devRefresh').addEventListener('click', () => safe(pollDevices));
  $('devBody').addEventListener('click', onDeviceRowClick);

  // 表头全选：只作用于**能删的行**（在线行的勾选框本身是 disabled 的），
  // 免得"全选"勾上一堆删不掉的，再让人去分辨哪几台被跳过了。
  $('devSelectAll').addEventListener('change', () => {
    selectedKeys.clear();
    if ($('devSelectAll').checked) {
      visibleDevices.filter(canPurgeDevice).forEach((it) => selectedKeys.add(it.device_key));
    }
    // 直接改 DOM，不重渲染：与行内勾选框同理
    document.querySelectorAll('.dev-pick').forEach((el) => {
      el.checked = selectedKeys.has(el.dataset.key);
    });
    syncSelectionUI();
  });
  $('devPurgeSelected').addEventListener('click', () => purgeMany([...selectedKeys]));
  $('devCleanJunk').addEventListener('click', selectJunkRows);

  // 「设置分组」批量入口：作用于勾选集，与行内徽标共用同一个弹窗
  $('devGroupSelected').addEventListener('click', () => {
    if (selectedKeys.size) openGroupPickModal([...selectedKeys]);
  });
  $('grpPickSave').addEventListener('click', saveGroupPick);

  $('devManageGroups').addEventListener('click', async () => {
    $('grpManageError').textContent = '';
    await safe(loadGroups);
    grpManageModal.show();
  });
  $('grpNewSave').addEventListener('click', createGroup);
  $('grpNewName').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') createGroup();
  });
  // 分组管理弹窗里的按钮同样是**每行重渲染**的，所以走事件委托而不是逐行绑定
  $('grpBody').addEventListener('click', (e) => {
    const edit = e.target.closest('.grp-edit');
    if (edit) { renameGroup(edit.dataset.gid); return; }
    const del = e.target.closest('.grp-del');
    if (del) deleteGroup(del.dataset.gid);
  });

  $('devAddRegistry').addEventListener('click', () => openRegistryModal('', null));
  $('regSave').addEventListener('click', saveRegistry);
  $('regKey').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') saveRegistry();
  });

  $('monPause').addEventListener('click', () => {
    monPaused = !monPaused;
    $('monPause').textContent = monPaused ? '继续' : '暂停';
    if (!monPaused) {
      const buffered = monPending;
      monPending = [];
      renderMonChunks(buffered, true);
    }
  });
  $('monClear').addEventListener('click', () => {
    $('monView').innerHTML = '';
    monRows = 0;
    monPending = [];
    $('monCount').textContent = '';
  });
  // 弹窗关闭即断开 SSE —— 监测只在弹窗打开且设备未绑定时才有数据流动，
  // 不打开则完全零开销（§7.5）
  $('monModal').addEventListener('hidden.bs.modal', () => {
    closeMonitorStream();
    monKey = null;
  });

  $('logPause').addEventListener('click', () => {
    logPaused = !logPaused;
    $('logPause').textContent = logPaused ? '继续' : '暂停';
    if (!logPaused) {
      const buffered = logPending;
      logPending = [];
      const stick = nearBottom();
      buffered.forEach((ev) => { if (passFilter(ev)) appendLogRow(ev, stick); });
      $('logView').scrollTop = $('logView').scrollHeight;
      $('logCount').textContent = logRows;
      $('logState').textContent = '实时接收中';
      $('logScrollBtn').classList.add('d-none');
    }
  });

  $('logClear').addEventListener('click', () => {
    $('logView').innerHTML = '';
    logRows = 0;
    $('logCount').textContent = '0';
  });

  ['logLevel', 'logCategory', 'logDevice'].forEach((id) => {
    $(id).addEventListener('change', () => safe(loadLogHistory));
  });

  $('logView').addEventListener('scroll', () => {
    $('logScrollBtn').classList.toggle('d-none', nearBottom());
  });
  $('logScrollBtn').addEventListener('click', () => {
    $('logView').scrollTop = $('logView').scrollHeight;
    $('logScrollBtn').classList.add('d-none');
  });

  $('cfgForm').addEventListener('submit', async (e) => {
    e.preventDefault();
    $('cfgState').textContent = '保存中…';
    try {
      const result = await api('/api/config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(collectConfig()),
      });
      showConfigResult(result);
      await loadConfig();
      await tick();
    } catch (err) {
      const body = err.body || {};
      showConfigResult({ ok: false, applied: [], need_restart: [], errors: body.errors || [err.message] });
    } finally {
      $('cfgState').textContent = '最后保存于 ' + new Date().toLocaleTimeString('zh-CN');
    }
  });

  $('cfgReload').addEventListener('click', () => safe(loadConfig));
}

async function main() {
  bindEvents();
  regModal = new bootstrap.Modal($('regModal'));
  monModal = new bootstrap.Modal($('monModal'));
  grpPickModal = new bootstrap.Modal($('grpPickModal'));
  grpManageModal = new bootstrap.Modal($('grpManageModal'));
  await tick();
  await safe(loadGroups);
  await safe(loadConfig);
  await safe(loadLogHistory);
  connectLogStream();

  setInterval(tick, POLL_MS);
  setInterval(renderUptime, 1000);
}

document.addEventListener('DOMContentLoaded', main);
