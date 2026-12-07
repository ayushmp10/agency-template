/**
 * Apex Digital outreach, Gmail side. Runs on Google's servers every 15 minutes,
 * so emails go out and replies are caught even when your laptop is closed.
 *
 * It reads and writes the Notion CRM; your laptop fills in the emails and, when
 * someone replies, the suggested answer. It never sends a reply for you: those
 * become Gmail drafts that you send yourself.
 *
 * Functions you run by hand (pick one in the toolbar, then Run):
 *   setup    once, after pasting this in: checks the Notion connection and starts the 15-minute timer
 *   goLive   when the test emails look right: switches from test mode to real sending
 *   tick     optional: does one round right now instead of waiting for the timer
 */

// ---------------------------------------------------------------- settings
const SENDER_NAME = 'Ayush';            // the name people see in their inbox
const DAILY_LIMIT = 5;                  // most first emails sent on one day
const NUDGE_AFTER_BUSINESS_DAYS = 5;
const TZ = 'America/New_York';
const NOTION_DATA_SOURCE_ID = '41f10e7d-6980-44a0-b1ae-52a0bc027c3f';
const LABEL = 'Apex Digital outreach';
const WINDOWS = {                       // first emails go out Tuesday to Thursday inside these times
  Afternoon: [14 * 60 + 30, 16 * 60],   // restaurants and cafes: after the lunch rush
  Morning: [9 * 60 + 30, 11 * 60],      // everyone else
};
const OPT_OUT = /\b(no thanks|no thank you|not interested|unsubscribe|remove me|stop emailing|don'?t email|do not email|take me off)\b/i;

// ---------------------------------------------------------------- entry points
function setup() {
  const token = PropertiesService.getScriptProperties().getProperty('NOTION_TOKEN');
  if (!token) throw new Error('Add NOTION_TOKEN under Project Settings > Script Properties first.');
  notion_('get', '/data_sources/' + NOTION_DATA_SOURCE_ID);  // throws if the token or sharing is wrong
  ScriptApp.getProjectTriggers().forEach(t => { if (t.getHandlerFunction() === 'tick') ScriptApp.deleteTrigger(t); });
  ScriptApp.newTrigger('tick').timeBased().everyMinutes(15).create();
  if (props_().getProperty('TEST_MODE') === null) props_().setProperty('TEST_MODE', 'true');
  ownerId_();
  Logger.log('Connected to Notion. The 15-minute timer is on. Test mode: ' + testMode_() +
    (testMode_() ? ' (every email goes to ' + testTo_() + ' instead of the business).' : '.'));
  tick();
}

function goLive() {
  const resetFields = {
    // Back to your review, not straight to Queued: going live never sends anything you haven't OK'd.
    'Outreach Status': { select: { name: 'Review concept' } }, 'Thread ID': rich_(''), 'Send At': { date: null },
    'First Sent': { date: null }, 'Nudge Due': { date: null }, 'Messages Seen': { number: null },
    'Last Reply': rich_(''), 'Reply Draft': rich_(''), 'Reply Class': { select: null },
  };
  let n = 0;
  const mine = [me_(), testTo_()].map(e => e.toLowerCase());
  query_({ property: 'Thread ID', rich_text: { starts_with: 'test:' } }).forEach(p => {
    const fields = Object.assign({}, resetFields);
    if (mine.indexOf((email_(p) || '').toLowerCase()) !== -1) {   // a lead you tested with your own address
      fields['Outreach Status'] = { select: { name: 'Needs contact' } };
      fields['Contact Email'] = { email: null };
    }
    updatePage_(p.id, fields);
    n++;
  });
  props_().setProperty('TEST_MODE', 'false');
  Logger.log('Live. ' + n + ' test lead(s) set back to Review concept. Set each to Queued in Notion when you want it sent.');
}

function tick() {
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(5000)) return;
  try {
    schedule_();
    sendDue_();
    nudgeDue_();
    checkThreads_();
    createDrafts_();
  } finally {
    lock.releaseLock();
  }
}

// ---------------------------------------------------------------- 1. schedule
function schedule_() {
  const queued = query_({ property: 'Outreach Status', select: { equals: 'Queued' } });
  const perDay = {};
  queued.forEach(p => { const s = date_(p, 'Send At'); if (s) perDay[dayKey_(s)] = (perDay[dayKey_(s)] || 0) + 1; });
  queued.filter(p => !date_(p, 'Send At')).forEach(p => {
    const when = testMode_() ? new Date() : nextSlot_(select_(p, 'Send Window') || 'Morning', new Date(), perDay);
    perDay[dayKey_(when)] = (perDay[dayKey_(when)] || 0) + 1;
    updatePage_(p.id, { 'Send At': { date: { start: iso_(when) } } });
  });
}

// next Tuesday-Thursday slot inside the window, at most DAILY_LIMIT per day, random minute
function nextSlot_(windowName, from, perDay) {
  const [startMin, endMin] = WINDOWS[windowName] || WINDOWS.Morning;
  const d = new Date(from.getTime() + 10 * 60000);
  for (let i = 0; i < 60; i++) {
    const day = new Date(d.getFullYear(), d.getMonth(), d.getDate() + i);
    const dow = day.getDay();
    if (dow < 2 || dow > 4) continue;
    if ((perDay[dayKey_(day)] || 0) >= DAILY_LIMIT) continue;
    let lo = startMin;
    if (i === 0) lo = Math.max(startMin, d.getHours() * 60 + d.getMinutes());
    if (lo > endMin - 5) continue;
    const m = lo + Math.floor(Math.random() * (endMin - lo));
    return new Date(day.getFullYear(), day.getMonth(), day.getDate(), Math.floor(m / 60), m % 60);
  }
  throw new Error('No free send slot in the next 60 days');
}

function addBusinessDays_(from, n, windowName) {
  const d = new Date(from.getFullYear(), from.getMonth(), from.getDate());
  let added = 0;
  while (added < n) { d.setDate(d.getDate() + 1); if (d.getDay() !== 0 && d.getDay() !== 6) added++; }
  const [s, e] = WINDOWS[windowName] || WINDOWS.Morning;
  const m = s + Math.floor(Math.random() * (e - s));
  return new Date(d.getFullYear(), d.getMonth(), d.getDate(), Math.floor(m / 60), m % 60);
}

// ---------------------------------------------------------------- 2. send
function sendDue_() {
  const now = new Date();
  query_({ property: 'Outreach Status', select: { equals: 'Queued' } })
    .filter(p => date_(p, 'Send At') && date_(p, 'Send At') <= now)
    .forEach(p => {
      const to = email_(p);
      if (!to) { updatePage_(p.id, { 'Outreach Status': { select: { name: 'Needs contact' } } }); return; }
      const subject = text_(p, 'Email Subject'), body = text_(p, 'Email Body');
      if (!subject || !body) return;
      const test = testMode_();
      const sent = send_({
        to: test ? testTo_() : to,
        subject: test ? '[TEST for ' + to + '] ' + subject : subject,
        body: test ? '(Test mode: in live mode this goes to ' + to + '.)\n\n' + body : body,
      });
      label_(sent.threadId);
      updatePage_(p.id, {
        'Outreach Status': { select: { name: test ? 'Test sent' : 'Sent' } },
        'Thread ID': rich_((test ? 'test:' : '') + sent.threadId),
        'First Sent': { date: { start: iso_(now) } },
        'Nudge Due': { date: { start: iso_(test ? new Date(now.getTime() + 15 * 60000)
                                             : addBusinessDays_(now, NUDGE_AFTER_BUSINESS_DAYS, select_(p, 'Send Window'))) } },
        'Messages Seen': { number: 1 },
        'Last Activity': { date: { start: iso_(now) } },
      });
    });
}

// ---------------------------------------------------------------- 3. nudge
function nudgeDue_() {
  const now = new Date();
  query_({ or: [{ property: 'Outreach Status', select: { equals: 'Sent' } },
                { property: 'Outreach Status', select: { equals: 'Test sent' } }] })
    .filter(p => date_(p, 'Nudge Due') && date_(p, 'Nudge Due') <= now)
    .forEach(p => {
      const threadId = threadId_(p), body = text_(p, 'Nudge Body');
      if (!threadId || !body) return;
      const first = threadMessages_(threadId)[0];
      const test = text_(p, 'Thread ID').indexOf('test:') === 0;
      send_({
        to: test ? testTo_() : email_(p),
        subject: 'Re: ' + header_(first, 'Subject').replace(/^Re:\s*/i, ''),
        body: body, threadId: threadId,
        inReplyTo: header_(first, 'Message-ID'), references: header_(first, 'Message-ID'),
      });
      updatePage_(p.id, {
        'Outreach Status': { select: { name: 'Nudged' } },
        'Messages Seen': { number: threadMessages_(threadId).length },
        'Last Activity': { date: { start: iso_(now) } },
      });
    });
}

// ---------------------------------------------------------------- 4. replies
function checkThreads_() {
  const watched = ['Sent', 'Test sent', 'Nudged', 'Awaiting your send', 'In conversation'];
  query_({ or: watched.map(s => ({ property: 'Outreach Status', select: { equals: s } })) }).forEach(p => {
    const threadId = threadId_(p);
    if (!threadId) return;
    const msgs = threadMessages_(threadId);
    const seen = num_(p, 'Messages Seen') || 0;
    if (msgs.length <= seen) return;
    const name = text_(p, 'Business Name');
    const test = text_(p, 'Thread ID').indexOf('test:') === 0 ? '[test] ' : '';
    let status = select_(p, 'Outreach Status');
    const update = { 'Messages Seen': { number: msgs.length }, 'Last Activity': { date: { start: iso_(new Date()) } } };

    msgs.slice(seen).forEach(m => {
      const from = header_(m, 'From');
      if (from.toLowerCase().indexOf(me_().toLowerCase()) !== -1) {      // you sent something in the thread
        if (status === 'Awaiting your send') status = 'In conversation';
        return;
      }
      const subject = header_(m, 'Subject');
      if (/mailer-daemon|postmaster/i.test(from) || /delivery status notification|undeliverable|mail delivery failed|returned mail/i.test(subject)) {
        status = 'Bounced';
        notify_(p.id, test + name + ': the email bounced. Check the address in Contact Email.');
        return;
      }
      const auto = header_(m, 'Auto-Submitted');
      if ((auto && auto.toLowerCase() !== 'no') || header_(m, 'X-Autoreply') || header_(m, 'X-Autorespond') ||
          /out of (the )?office|automatic reply|auto[- ]?reply|away from/i.test(subject)) {
        const due = date_(p, 'Nudge Due');                              // out of office: push the nudge back
        if (due && (status === 'Sent' || status === 'Test sent')) {
          update['Nudge Due'] = { date: { start: iso_(addBusinessDays_(due, 3, select_(p, 'Send Window'))) } };
        }
        return;
      }
      const reply = stripQuoted_(bodyText_(m));
      if (OPT_OUT.test(reply) && reply.length < 400) {                  // a plain "no thanks": close quietly
        status = 'Not interested';
        update['Last Reply'] = rich_(reply);
        return;
      }
      status = 'Replied';                                               // your laptop sorts it and drafts an answer
      update['Last Reply'] = rich_(reply);
      update['Reply Class'] = { select: null };
      update['Reply Draft'] = rich_('');
      notify_(p.id, test + name + ' replied: "' + reply.replace(/\s+/g, ' ').slice(0, 140) + (reply.length > 140 ? '...' : '') +
        '" A suggested answer will be drafted the next time your laptop is on.');
    });
    update['Outreach Status'] = { select: { name: status } };
    updatePage_(p.id, update);
  });
}

// ---------------------------------------------------------------- 5. drafts
function createDrafts_() {
  query_({ property: 'Outreach Status', select: { equals: 'Draft ready' } }).forEach(p => {
    const threadId = threadId_(p), draft = text_(p, 'Reply Draft');
    if (!threadId || !draft) return;
    const msgs = threadMessages_(threadId);
    const inbound = msgs.filter(m => header_(m, 'From').toLowerCase().indexOf(me_().toLowerCase()) === -1).pop();
    if (!inbound) return;
    const mid = header_(inbound, 'Message-ID');
    const raw = mime_({
      to: header_(inbound, 'Reply-To') || header_(inbound, 'From'),
      subject: 'Re: ' + header_(inbound, 'Subject').replace(/^Re:\s*/i, ''),
      body: draft, inReplyTo: mid, references: [header_(inbound, 'References'), mid].filter(Boolean).join(' '),
    });
    Gmail.Users.Drafts.create({ message: { raw: raw, threadId: threadId } }, 'me');
    updatePage_(p.id, { 'Outreach Status': { select: { name: 'Awaiting your send' } }, 'Messages Seen': { number: msgs.length } });
    const test = text_(p, 'Thread ID').indexOf('test:') === 0 ? '[test] ' : '';
    notify_(p.id, test + 'A suggested reply to ' + text_(p, 'Business Name') + ' is in your Gmail drafts. Edit if needed and press send.');
  });
}

// ---------------------------------------------------------------- Gmail helpers
function send_(o) {
  const res = Gmail.Users.Messages.send({ raw: mime_(o), threadId: o.threadId }, 'me');
  return { id: res.id, threadId: res.threadId };
}

function mime_(o) {
  const enc = s => '=?UTF-8?B?' + Utilities.base64Encode(s, Utilities.Charset.UTF_8) + '?=';
  const lines = [
    'From: ' + enc(SENDER_NAME) + ' <' + me_() + '>',
    'To: ' + o.to,
    'Subject: ' + enc(o.subject),
    'MIME-Version: 1.0',
    'Content-Type: text/plain; charset=UTF-8',
    'Content-Transfer-Encoding: base64',
  ];
  if (o.inReplyTo) lines.push('In-Reply-To: ' + o.inReplyTo, 'References: ' + (o.references || o.inReplyTo));
  const body = Utilities.base64Encode(o.body, Utilities.Charset.UTF_8).replace(/(.{76})/g, '$1\r\n');
  const msg = lines.join('\r\n') + '\r\n\r\n' + body;
  return Utilities.base64EncodeWebSafe(Utilities.newBlob(msg).getBytes());
}

// thread messages without drafts (a saved draft is listed in its thread too)
function threadMessages_(threadId) {
  const t = Gmail.Users.Threads.get('me', threadId, { format: 'full' });
  return (t.messages || []).filter(m => (m.labelIds || []).indexOf('DRAFT') === -1);
}

function header_(m, name) {
  const h = ((m.payload && m.payload.headers) || []).find(x => x.name.toLowerCase() === name.toLowerCase());
  return h ? h.value : '';
}

function bodyText_(m) {
  const walk = part => {
    if (!part) return '';
    if (part.mimeType === 'text/plain' && part.body && part.body.data) {
      return Utilities.newBlob(Utilities.base64DecodeWebSafe(part.body.data)).getDataAsString('UTF-8');
    }
    for (const sub of part.parts || []) { const t = walk(sub); if (t) return t; }
    return '';
  };
  return walk(m.payload) || m.snippet || '';
}

function stripQuoted_(text) {
  const out = [];
  for (const line of text.split(/\r?\n/)) {
    if (/^On .+wrote:\s*$/.test(line) || /^-{2,}\s*Original Message/i.test(line) || /^From: /.test(line)) break;
    if (line.startsWith('>')) continue;
    out.push(line);
  }
  return out.join('\n').trim();
}

function label_(threadId) {
  const label = GmailApp.getUserLabelByName(LABEL) || GmailApp.createLabel(LABEL);
  GmailApp.getThreadById(threadId).addLabel(label);
}

function me_() { return Session.getEffectiveUser().getEmail(); }
// in test mode emails go here; set TEST_TO to a second address you own so you can reply from it
function testTo_() { return props_().getProperty('TEST_TO') || me_(); }

// ---------------------------------------------------------------- Notion helpers
function notion_(method, path, body) {
  const res = UrlFetchApp.fetch('https://api.notion.com/v1' + path, {
    method: method, muteHttpExceptions: true, contentType: 'application/json',
    headers: { Authorization: 'Bearer ' + props_().getProperty('NOTION_TOKEN'), 'Notion-Version': '2025-09-03' },
    payload: body ? JSON.stringify(body) : undefined,
  });
  const code = res.getResponseCode();
  if (code >= 300) throw new Error('Notion ' + code + ': ' + res.getContentText().slice(0, 300));
  return JSON.parse(res.getContentText());
}

function query_(filter) {
  let out = [], cursor;
  do {
    const r = notion_('post', '/data_sources/' + NOTION_DATA_SOURCE_ID + '/query',
      Object.assign({ filter: filter, page_size: 100 }, cursor ? { start_cursor: cursor } : {}));
    out = out.concat(r.results);
    cursor = r.has_more ? r.next_cursor : null;
  } while (cursor);
  return out;
}

function updatePage_(id, properties) { notion_('patch', '/pages/' + id, { properties: properties }); }

function notify_(pageId, message) {
  const id = ownerId_();
  const parts = id ? [{ type: 'mention', mention: { user: { id: id } } }, { type: 'text', text: { content: ' ' } }] : [];
  parts.push({ type: 'text', text: { content: message.slice(0, 1900) } });
  try {
    notion_('post', '/comments', { parent: { page_id: pageId }, rich_text: parts });
  } catch (e) {  // a missing comment permission must never block sending or status updates
    console.warn('Notion notification failed: ' + e.message + ' | ' + message);
  }
}

function ownerId_() {
  let id = props_().getProperty('NOTION_OWNER_ID');
  if (!id) {
    const person = notion_('get', '/users').results.find(u => u.type === 'person');
    id = person ? person.id : '';
    props_().setProperty('NOTION_OWNER_ID', id);
  }
  return id;
}

function text_(p, name) {
  const x = p.properties[name];
  if (!x) return '';
  if (x.type === 'title' || x.type === 'rich_text') return x[x.type].map(t => t.plain_text).join('');
  return '';
}
function select_(p, name) { const x = p.properties[name]; return x && x.select ? x.select.name : ''; }
function email_(p) { const x = p.properties['Contact Email']; return x ? x.email : ''; }
function num_(p, name) { const x = p.properties[name]; return x ? x.number : null; }
function date_(p, name) { const x = p.properties[name]; return x && x.date && x.date.start ? new Date(x.date.start) : null; }
function threadId_(p) { return text_(p, 'Thread ID').replace(/^test:/, ''); }
function rich_(s) { return { rich_text: s ? [{ type: 'text', text: { content: s.slice(0, 1900) } }] : [] }; }
function iso_(d) { return Utilities.formatDate(d, TZ, "yyyy-MM-dd'T'HH:mm:ssXXX"); }
function dayKey_(d) { return Utilities.formatDate(d, TZ, 'yyyy-MM-dd'); }
function props_() { return PropertiesService.getScriptProperties(); }
function testMode_() { return props_().getProperty('TEST_MODE') !== 'false'; }
