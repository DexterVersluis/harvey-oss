// Shared sender pool. Credentials remain in local OAuth stores, never this view.
let _mailboxCatalog = [], _mailboxEditing = null, _mailboxDisconnecting = null;
let _mailboxBusy = new Set(), _outboxMailbox = '', _conversationMailbox = '';

const mailboxProviderName = p => p === 'gmail' ? 'Gmail / Google Workspace' : 'Microsoft 365';

async function mailboxRequest(path, method, body) {
  // Provider outages are ordinary action errors, not a dashboard-token failure.
  try {
    const r = await authFetch(path, {method, headers: {'Content-Type': 'application/json'},
      body: body === undefined ? undefined : JSON.stringify(body)});
    if (r.status === 401) { await lockIfRefused(r); return null; }
    const data = await r.json().catch(() => ({}));
    if (!r.ok) return {success: false, message: failMsg(data, 'The mailbox action could not finish.')};
    return data;
  } catch { return {success: false, message: 'Could not reach Harvey. Try again when the dashboard is online.'}; }
}

async function loadMailboxCatalog() {
  const data = await api('/api/mailboxes');
  if (data && Array.isArray(data.mailboxes)) _mailboxCatalog = data.mailboxes;
  return data;
}

function mailboxName(id, from) {
  const m = _mailboxCatalog.find(x => x.id === id);
  return from || (m && m.email) || (id ? 'Mailbox unavailable' : _mailboxCatalog.length ? 'Waiting for sender assignment' : 'Legacy sender');
}

function mailboxNeedsAssignment(item) {
  return _mailboxCatalog.length > 0 && !item.mailbox_id;
}

function mailboxBadge(item) {
  if (!item.mailbox_id && !item.from_email) return '';
  return '<span class="tag mailbox-badge">' + escHtml(mailboxName(item.mailbox_id, item.from_email)) + '</span>';
}

function mailboxMatch(item) {
  if (!item.match_status && !item.match_reason) return '';
  const provider = item.match_provider === 'gmail' ? 'Google' : item.match_provider === 'microsoft' ? 'Microsoft' : '';
  const title = item.match_status === 'known' ? provider + ' inbox match' :
    item.match_status === 'unknown' ? 'Unknown host · shared pool' : 'Inbox matching hold';
  return '<div class="mailbox-match"><span>' + escHtml(title) + '</span>' +
    (item.match_reason ? '<span class="muted">' + escHtml(item.match_reason) + '</span>' : '') + '</div>';
}

function mailboxFilter(id, selected, handler) {
  const choices = _mailboxCatalog.map(m => '<option value="' + escHtml(m.id) + '"' +
    (m.id === selected ? ' selected' : '') + '>' + escHtml(m.label || m.email) + '</option>').join('');
  return '<label class="mailbox-filter" for="' + id + '">Mailbox <select class="form-input" id="' + id +
    '" onchange="' + handler + '(this.value)"><option value="">All mailboxes</option>' + choices + '</select></label>';
}

function setOutboxMailbox(id) { _outboxMailbox = id; loadOutbox(); }
function setConversationMailbox(id) { _conversationMailbox = id; loadConversations(); }

async function loadMailboxes() {
  const host = document.getElementById('mailboxes-list');
  if (!host) return;
  host.setAttribute('aria-busy', 'true');
  const data = await loadMailboxCatalog();
  host.setAttribute('aria-busy', 'false');
  if (!data) {
    host.innerHTML = '<div class="card">' + emptyState(icon('alert'), 'Could not load mailboxes',
      'Your settings have not changed. <button class="btn btn-secondary btn-sm" onclick="loadMailboxes()">Try again</button>') + '</div>';
    return;
  }
  const cap = document.getElementById('mailbox-global-limit');
  if (cap) cap.textContent = String(data.global_daily_limit ?? '—');
  renderMailboxes();
}

function renderMailboxes() {
  const host = document.getElementById('mailboxes-list');
  if (!_mailboxCatalog.length) {
    host.innerHTML = '<div class="card">' + emptyState(icon('outbox'), 'Add your sending mailboxes',
      'Connect Gmail and Microsoft 365 accounts separately. Every active sender is available to every campaign; approvals and opt-outs stay shared.') + '</div>';
    return;
  }
  host.innerHTML = '<div class="table-card mailbox-table"><table><thead><tr><th>Mailbox</th><th>Connection</th>' +
    '<th>Daily limit</th><th>Inbox check</th><th><span class="sr-only">Actions</span></th></tr></thead><tbody>' +
    _mailboxCatalog.map(m => {
      const busy = _mailboxBusy.has(m.id), disabled = busy ? ' disabled' : '';
      const status = m.connection_status || (m.verified ? 'connected' : 'not_connected');
      const statusText = ({connected:'Connected', disconnected:'Not connected', connecting:'Connecting…', error:'Connection failed'})[status] || status.replace(/_/g, ' ');
      const state = status === 'disconnected' || !m.enabled ? 'Not in sender pool' :
        !m.verified || status !== 'connected' ? (m.verified ? 'Reconnect to restore this sender' : 'Connect to verify this sender') :
        m.last_read_error ? 'Sending held · inbox check required' :
        m.paused ? 'Sending paused · replies monitored' : 'Active in every campaign';
      const pauseDisabled = busy || !m.verified || status !== 'connected' ? ' disabled' : '';
      const warmup = Number.isFinite(m.cold_daily_cap) && m.cold_daily_cap < m.max_daily_sends
        ? '<div class="cell-sub">' + (m.cold_daily_cap === 0 ? 'Warmup hold' : 'Cold email cap ' + escHtml(String(m.cold_daily_cap)) + ' today') + '</div>' : '';
      const error = m.last_read_error ? '<div class="mailbox-error">' + escHtml(m.last_read_error) + '</div>' : '';
      const disconnect = _mailboxDisconnecting === m.id ? '<tr><td colspan="5"><div class="mailbox-disconnect">' +
        '<p>Disconnect <b>' + escHtml(m.email) + '</b>? Conversation history stays. Unread reply checks may keep all sending on hold until this account reconnects.</p>' +
        '<label for="mailbox-disposition">Pending emails <select id="mailbox-disposition" class="form-input"><option value="hold">Keep on hold</option><option value="cancel">Cancel pending emails</option></select></label>' +
        '<div class="page-actions"><button class="btn btn-secondary btn-sm" onclick="disconnectMailbox(' + jsq(m.id) + ')"' + disabled + '>Confirm disconnect</button>' +
        '<button class="btn btn-ghost btn-sm" onclick="_mailboxDisconnecting=null;renderMailboxes()">Keep connected</button></div></div></td></tr>' : '';
      return '<tr data-mailbox-id="' + escHtml(m.id) + '"><td><div class="cell-stack"><b>' + escHtml(m.label || m.email) +
        '</b><span>' + escHtml(m.email) + '</span><span class="cell-sub">' + mailboxProviderName(m.provider) + '</span></div></td>' +
        '<td><span class="email-tag ' + (m.verified ? 'verified' : 'guess') + '">' + escHtml(statusText) + '</span>' +
        '<div class="cell-sub">' + escHtml(state) + '</div></td><td><span class="tabular">' + escHtml(String(m.sent_today || 0)) + ' / ' + escHtml(String(m.max_daily_sends)) + '</span>' + warmup + '</td>' +
        '<td>' + (m.last_read_at ? escHtml(formatDate(m.last_read_at)) : '<span class="muted">Not checked yet</span>') + error + '</td>' +
        '<td><div class="mailbox-actions"><button class="btn btn-secondary btn-sm" onclick="mailboxAction(' + jsq(m.id) + ',\'auth\')"' + disabled + '>' +
        (m.verified ? 'Reconnect' : 'Connect') + '</button><button class="btn btn-ghost btn-sm" onclick="mailboxAction(' + jsq(m.id) + ',\'test\')"' + disabled + '>Test</button>' +
        '<button class="btn btn-ghost btn-sm" onclick="pauseMailbox(' + jsq(m.id) + ')"' + pauseDisabled + '>' + (m.paused ? 'Resume' : 'Pause') + '</button>' +
        '<button class="btn btn-ghost btn-sm" onclick="editMailbox(' + jsq(m.id) + ')"' + disabled + '>Edit</button>' +
        '<button class="btn btn-ghost btn-sm" onclick="_mailboxDisconnecting=' + jsq(m.id) + ';renderMailboxes()"' + disabled + '>Disconnect</button></div></td></tr>' + disconnect;
    }).join('') + '</tbody></table></div>';
}

function editMailbox(id) {
  const m = _mailboxCatalog.find(x => x.id === id);
  _mailboxEditing = m ? m.id : null;
  const form = document.getElementById('mailbox-form');
  form.hidden = false;
  document.getElementById('mailbox-form-title').textContent = m ? 'Edit mailbox' : 'Add mailbox';
  for (const key of ['label', 'email', 'display_name', 'signature', 'auth_profile']) {
    document.getElementById('mailbox-' + key).value = m && m[key] || '';
  }
  const provider = document.getElementById('mailbox-provider');
  provider.value = m ? m.provider : 'gmail';
  provider.disabled = !!m;
  document.getElementById('mailbox-email').readOnly = !!m;
  document.getElementById('mailbox-auth_profile').readOnly = !!m;
  document.getElementById('mailbox-max_daily_sends').value = m ? m.max_daily_sends : 50;
  document.getElementById('mailbox-enabled').checked = m ? m.enabled : true;
  document.getElementById('mailbox-warmup_start').value = m && m.warmup && m.warmup.start_date || '';
  document.getElementById('mailbox-form-message').textContent = '';
  document.getElementById('mailbox-label').focus();
}

function closeMailboxForm() {
  document.getElementById('mailbox-form').hidden = true;
  _mailboxEditing = null;
}

async function saveMailbox(event) {
  event.preventDefault();
  const button = document.getElementById('mailbox-save');
  if (button.disabled) return;
  const body = {};
  for (const key of ['label', 'email', 'display_name', 'signature', 'auth_profile', 'provider']) {
    body[key] = document.getElementById('mailbox-' + key).value.trim();
  }
  body.max_daily_sends = Number(document.getElementById('mailbox-max_daily_sends').value);
  body.enabled = document.getElementById('mailbox-enabled').checked;
  const old = _mailboxCatalog.find(x => x.id === _mailboxEditing);
  body.warmup = {...(old && old.warmup || {}), start_date: document.getElementById('mailbox-warmup_start').value};
  if (old) { delete body.provider; delete body.email; delete body.auth_profile; }
  button.disabled = true;
  button.textContent = 'Saving…';
  const data = await mailboxRequest('/api/mailboxes' + (_mailboxEditing ? '/' + encodeURIComponent(_mailboxEditing) : ''), _mailboxEditing ? 'PATCH' : 'POST', body);
  button.disabled = false;
  button.textContent = 'Save mailbox';
  if (!data || data.success === false) {
    document.getElementById('mailbox-form-message').textContent = failMsg(data, 'Could not save mailbox.');
    return;
  }
  closeMailboxForm();
  showToast('Mailbox saved. Connect it to verify the sending address.', 'success');
  loadMailboxes();
}

async function mailboxAction(id, action, body) {
  if (_mailboxBusy.has(id)) return;
  _mailboxBusy.add(id); renderMailboxes();
  const data = await mailboxRequest('/api/mailboxes/' + encodeURIComponent(id) + '/' + action, 'POST', body || {});
  _mailboxBusy.delete(id);
  if (data && data.success !== false && data.ok !== false) {
    showToast(data.detail || (action === 'auth' ? 'Finish signing in in your browser. The mailbox status will update here.' : action === 'disconnect' ? 'Mailbox disconnected. Conversation history is kept.' : 'Mailbox connection checked.'), 'success');
  } else showToast(failMsg(data, 'The mailbox action could not finish.'), 'error');
  await loadMailboxes();
  if (action === 'auth' && data && data.success !== false) {
    // Refresh only account rows, leaving any unsaved mailbox form untouched.
    let polls = 0;
    const timer = setInterval(async () => {
      if (++polls > 15 || currentTab !== 'settings' || _locked) { clearInterval(timer); return; }
      await loadMailboxes();
      const m = _mailboxCatalog.find(x => x.id === id);
      if (m && m.connection_status !== 'connecting') clearInterval(timer);
    }, 2000);
  }
}

async function pauseMailbox(id) {
  const m = _mailboxCatalog.find(x => x.id === id);
  if (!m || _mailboxBusy.has(id)) return;
  _mailboxBusy.add(id); renderMailboxes();
  const data = await mailboxRequest('/api/mailboxes/' + encodeURIComponent(id), 'PATCH', {paused: !m.paused});
  _mailboxBusy.delete(id);
  if (!data || data.success === false) showToast(failMsg(data, 'Could not change mailbox pause.'), 'error');
  await loadMailboxes();
}

async function disconnectMailbox(id) {
  const disposition = document.getElementById('mailbox-disposition').value;
  await mailboxAction(id, 'disconnect', {pending_action: disposition});
  _mailboxDisconnecting = null;
  renderMailboxes();
}
