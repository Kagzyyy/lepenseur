'use strict';
const $ = id => document.getElementById(id);
const VIEW = {auth: 'auth', graph: 'graphView', learn: 'learn', stats: 'stats', data: 'data'};
let topicId = null, conceptId = null, busy = false, loggedIn = false, lastLesson = null, tutorFor = null, lessonPolls = 0;
let kg = null, G = null, awaiting = false, knownMine = null, activeArea = null, shownId = null;
let graphTimer = null, lessonTimer = null, actTimer = null, resizeTimer = null;

async function api(path, method = 'GET', body) {
  const r = await fetch('/api' + path, {method, credentials: 'same-origin',
    headers: body ? {'Content-Type': 'application/json'} : {}, body: body ? JSON.stringify(body) : undefined});
  const data = await r.json().catch(() => ({}));
  if (!r.ok) {
    const d = data.detail;
    const fallback = r.status >= 500 ? 'Something went wrong on the server. Please try again.' : 'Please check what you entered.';
    throw Object.assign(new Error(typeof d === 'string' ? d : fallback), {status: r.status});
  }
  return data;
}
function el(tag, cls, text) { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
function show(name) {
  Object.entries(VIEW).forEach(([k, id]) => $(id).classList.toggle('hidden', k !== name));
  $('main').classList.toggle('bleed', name === 'graph');
  $('navGraph').classList.toggle('on', name === 'graph' || name === 'learn'); $('navStats').classList.toggle('on', name === 'stats'); $('navData').classList.toggle('on', name === 'data');
  if (name !== 'learn') { topicId = null; clearTimeout(actTimer); clearTimeout(lessonTimer); }
  if (name !== 'graph') { clearTimeout(graphTimer); hideTip(); if (kg) kg.stop(); }
  if (name === 'auth') setStatus('login', []); if (name === 'stats') setStatus('numbers', []); if (name === 'data') setStatus('whoami --data', []);
  window.scrollTo(0, 0);
}
const SECTION = {login: 'Sign in', graph: 'Graph', numbers: 'Numbers', 'whoami --data': 'My data'};
function setStatus(cmd, chips) {
  $('cmd').textContent = SECTION[cmd] || cmd.replace(/^learn "(.*)"$/, '$1');
  $('chips').replaceChildren(...chips.map(([k, v, c]) => { const s = el('span', 'chip' + (c === 'ok' ? ' ok' : ''), k); s.append(el('b', null, String(v))); return s; }));
}

/* ---- maths ---- */
const MATH = {delimiters: [{left: '$$', right: '$$', display: true}, {left: '$', right: '$', display: false}], throwOnError: false, ignoredTags: ['script', 'style', 'textarea', 'input']};
function math(node) { if (node && window.renderMathInElement) { try { renderMathInElement(node, MATH); } catch { /* leave the text as written */ } } return node; }

/* ---- agents: names, colours, the flow diagram and the log ---- */
const AGENT = {scoper: ['scoper', 'c-orange'], linker: ['linker', 'c-blue'], outliner: ['outliner', 'c-orange'], decomposer: ['decomposer', 'c-orange'], planner: ['planner', 'c-orange'], quizzer: ['quizzer', 'c-orange'],
  teacher_foundations: ['teacher · basics', 'c-blue'], teacher_derivation: ['teacher · steps', 'c-blue'], teacher_practice: ['teacher · practice', 'c-blue'], typesetter: ['typesetter', 'c-blue'],
  reviewer: ['reviewer', 'c-purple'], fixer: ['fixer', 'c-purple'], deriver: ['deriver', 'c-green'], verifier: ['verifier', 'c-green'], critic: ['critic', 'c-purple'], grader: ['grader', 'c-purple'],
  teachback_grader: ['teach-back', 'c-purple'], mutator: ['mutator', 'c-dim'], judge: ['judge', 'c-dim']};
const OUTCOME = {done: 'ok', schema_fail: 'reply not usable', max_steps: 'ran out of steps', repeated_call: 'stalled', provider_error: 'model unavailable', error: 'stopped'};
function clock(t) { return new Date(t * 1000).toTimeString().slice(0, 8); }
function renderLog(box, log, withTopic) {
  if (!log.length) { box.replaceChildren(el('span', 'dim', 'no agent runs yet')); return; }
  const stick = box.scrollTop + box.clientHeight >= box.scrollHeight - 30;
  box.replaceChildren(...log.map(r => {
    const d = el('div'), a = AGENT[r.agent] || [r.agent, 'c-dim'], running = r.status == null;
    const what = withTopic ? r.topic : (r.step != null ? `step ${r.step}` : '') + (running ? ' running' : r.status === 'done' ? '' : ' · ' + (OUTCOME[r.status] || r.status));
    d.append(el('span', 'ts', clock(r.at)), el('span', 'ag ' + a[1], a[0]), el('span', 'what', (what || '').trim() || (running ? 'running' : 'ok')), el('span', 'dur', running ? '◐' : r.seconds + 's'));
    return d; }));
  if (stick) box.scrollTop = box.scrollHeight;
}
function agentBox(color, name, role, desc, state, extra) {
  const b = el('div', 'agent ' + color + (state && state[0] === 's-run' ? ' running' : '')), nm = el('div', 'nm');
  nm.append(el('span', null, name), el('small', null, role)); b.append(nm);
  if (desc) b.append(el('div', 'ds', desc));
  (extra || []).forEach(x => b.append(x));
  if (state) b.append(el('div', state[0], state[1]));
  return b;
}
function wire() { return el('div', 'wire'); }
function line(label, n, frac, color) {
  const l = el('div', 'ln ' + color), bar = el('div', 'bar'), i = el('i'); i.style.width = Math.round(100 * frac) + '%'; bar.append(i);
  l.append(el('span', null, label), bar, el('span', 'n', n)); return l;
}
function stateOf(a, waitText) {
  if (a && a.running) return ['s-run', 'running'];
  if (a && a.runs) return ['s-done', `done · ${a.seconds}s`];
  return ['s-wait', waitText || 'waiting'];
}
function renderFlow(box, A, L) {
  const g = A.agents, out = [];
  const lead = g.outliner ? ['outliner', g.outliner, 'drafted the derivation and questions'] : ['decomposer', g.decomposer, 'broke the claim into prerequisites'];
  out.push(agentBox('c-orange', lead[0], 'lead', lead[2], stateOf(lead[1])), wire());
  const trio = el('div', 'trio'), parts = L ? L.parts : {}, pend = L ? L.pending : [];
  [['foundations', 'basics'], ['derivation', 'steps'], ['practice', 'practice']].forEach(([p, n]) =>
    trio.append(agentBox('c-blue', n, '', '', pend.includes(p) ? ['s-run', 'writing'] : parts[p] ? ['s-done', 'ready'] : ['s-wait', 'waiting'])));
  out.push(trio, wire());
  const c = A.claims, runs = Math.max(1, ...['deriver', 'verifier', 'critic'].map(k => (g[k] || {}).runs || 0));
  const st = A.state === 'checked' ? ['s-done', `checked · ${c.checked} of ${c.total} passed`] :
    A.state === 'building' ? ['s-run', `checking · ${c.checked + c.failed} of ${c.total} settled`] : A.state === 'queued' ? ['s-wait', 'waiting for its turn'] :
    A.state === 'drafting' ? ['s-wait', 'waiting for the draft'] : ['s-wait', 'paused'];
  out.push(agentBox('c-green', 'check loop', `${c.checked}/${c.total} passed`, '', st, [
    line('deriver', (g.deriver || {}).runs || 0, ((g.deriver || {}).runs || 0) / runs, 'c-green'),
    line('verifier', (g.verifier || {}).runs || 0, ((g.verifier || {}).runs || 0) / runs, 'c-green'),
    line('critic', (g.critic || {}).runs || 0, ((g.critic || {}).runs || 0) / runs, 'c-purple')]), wire());
  const gr = (g.grader ? g.grader.runs : 0) + (g.teachback_grader ? g.teachback_grader.runs : 0);
  out.push(agentBox('c-purple', 'grader', 'on call', '', (g.grader && g.grader.running) ? ['s-run', 'reading your answer'] : ['s-wait', gr ? `${gr} answers judged` : 'silent until you answer']));
  box.replaceChildren(...out);
}

/* ---- session ---- */
function setUser(name) {
  loggedIn = !!name; $('who').textContent = name || '';
  ['logout', 'navGraph', 'navData'].forEach(i => $(i).classList.toggle('hidden', !name));
  if (!name) { G = null; knownMine = null; awaiting = false; shownId = null; if (kg) kg.setData({nodes: [], edges: [], areas: []}); }
}
async function boot() {
  // The free backend sleeps when idle and can take up to a minute to wake. Say so, and keep trying:
  // only a real 401 means "not signed in", anything else (a gateway error, a timeout) means "not up yet".
  const slow = setTimeout(() => { $('bootMsg').textContent = 'Waking the server. The free host sleeps when idle, so the first visit can take up to a minute.'; }, 2500);
  try {
    for (let attempt = 0; ; attempt++) {
      try { setUser((await api('/me')).username); await showGraph(); return; }
      catch (e) {
        if (e.status === 401 || attempt >= 14) { setUser(null); show('auth'); return; }
        await new Promise(r => setTimeout(r, 4000));
      }
    }
  } finally { clearTimeout(slow); $('boot').classList.add('hidden'); }
}
async function auth(kind) {
  $('authErr').textContent = '';
  try {
    setUser((await api('/' + kind, 'POST', {username: $('user').value.trim(), password: $('pass').value})).username);
    $('pass').value = ''; await showGraph();
  } catch (e) { $('authErr').textContent = e.message; }
}

/* ---- the knowledge graph ---- */
const EXAMPLES = ['Why does gradient descent work?', 'What is the Fourier transform?', 'How does attention in a transformer work?', 'What is a Markov chain?',
  'Why does backpropagation work?', 'What is an eigenvector?', 'Where does the normal distribution come from?', 'What is KL divergence?'];
function area(key) { return ((G && G.areas) || []).find(a => a.key === key) || {label: key, color: '#8e8a80'}; }
const STATE_TEXT = {ready: 'ready', building: 'writing the lesson', stalled: 'stopped', stub: 'not started'};

async function showGraph() {
  show('graph');
  if (!kg) initGraph();
  kg.start();
  await loadGraph();
}
function initGraph() {
  kg = new KnowledgeGraph($('kg'), {select: onSelect, hover: onHover, open: openNode});
  $('gExamples').replaceChildren(...EXAMPLES.slice(0, 6).map(t => { const b = el('button', null, t); b.onclick = () => { $('askText').value = t; $('askForm').requestSubmit(); }; return b; }));
}
async function loadGraph() {
  clearTimeout(graphTimer);
  if (!loggedIn || $('graphView').classList.contains('hidden')) return;
  let g;
  try { g = await api('/graph'); }
  catch (e) { if (e.status === 401) { setUser(null); show('auth'); } else graphTimer = setTimeout(loadGraph, 8000); return; }
  G = g; kg.setData(visible(g));
  const mine = new Set(g.nodes.filter(n => n.mine).map(n => n.id));
  if (awaiting && knownMine) {
    const fresh = [...mine].filter(id => !knownMine.has(id));
    if (fresh.length) { const id = fresh[fresh.length - 1], n = g.nodes.find(x => x.id === id); awaiting = false; kg.focus(id); kg.select(id); onSelect(n); }
  }
  if (!g.asks.some(a => a.state === 'scoping')) awaiting = false;
  knownMine = mine;
  renderAreas(visible(g)); renderList(g); renderAsks(g.asks); renderEmpty(g);
  if (!g.enabled) { $('askText').disabled = true; $('askGo').disabled = true; $('askErr').textContent = 'New lessons are turned off on this server. You can still open what is in your graph.'; }
  setStatus('graph', [['topics', mine.size], ['agents', g.working ? g.working + ' working' : 'idle', g.working ? 'ok' : ''], ['queued', g.queued]]);
  const live = g.asks.some(a => a.state === 'scoping') || g.nodes.some(n => n.mine && n.state === 'building') || g.working > 0;
  graphTimer = setTimeout(loadGraph, live ? 2500 : 15000);
}
let showGhosts = true;
try { showGhosts = localStorage.getItem('lp_ghosts') !== '0'; } catch { /* private mode: keep the default */ }
function visible(g) {
  if (showGhosts) return g;
  const keep = new Set(g.nodes.filter(n => n.mine).map(n => n.id));
  return {...g, nodes: g.nodes.filter(n => keep.has(n.id)), edges: g.edges.filter(e => keep.has(e.src) && keep.has(e.dst))};
}
function renderAreas(g) {
  const counts = {};
  g.nodes.forEach(n => counts[n.area] = (counts[n.area] || 0) + 1);
  const keys = g.areas.filter(a => counts[a.key]).map(a => a.key);
  if (activeArea && !keys.includes(activeArea)) { activeArea = null; kg.setFilter(null); }
  const rows = g.areas.filter(a => counts[a.key]).map(a => {
    const b = el('button', activeArea === a.key ? 'on' : ''); b.style.setProperty('--c', a.color);
    b.setAttribute('aria-pressed', activeArea === a.key ? 'true' : 'false');
    b.append(el('i'), el('span', null, a.label), el('em', null, String(counts[a.key])));
    b.onclick = () => { activeArea = activeArea === a.key ? null : a.key; kg.setFilter(activeArea); renderAreas(G); };
    return b; });
  $('gAreas').replaceChildren(...(rows.length ? rows : [el('p', 'areas-empty', 'Categories appear as you add topics.')]));
}
function renderList(g) {
  const mine = g.nodes.filter(n => n.mine).sort((a, b) => (b.added_at || '').localeCompare(a.added_at || ''));
  $('gCount').textContent = mine.length ? String(mine.length) : '';
  if (!mine.length) { $('gListBody').replaceChildren(el('p', 'none', 'No topics yet. Ask about something below and it appears here.')); return; }
  $('gListBody').replaceChildren(...mine.map(n => {
    const b = el('button', 'item' + (shownId === n.id ? ' sel' : '')), a = area(n.area);
    b.style.setProperty('--c', a.color);
    let text = STATE_TEXT[n.state] || n.state, cls = n.state === 'ready' ? 'ok' : n.state === 'building' ? 'live' : 'bad', prog = '';
    if (n.state === 'ready' && n.phase === 'done') text = 'finished';
    else if (n.state === 'ready' && n.done) { text = 'derived'; prog = `${n.done}/${n.steps}`; }
    else if (n.state === 'ready' && n.steps) { text = 'ready'; prog = `${n.checked}/${n.steps} checked`; }
    const cat = el('span', 'cat'), st = el('span', 'st'), word = el('span', cls, text);
    cat.append(el('i'), document.createTextNode(a.label));
    st.append(word); if (prog) st.append(el('em', null, prog));
    b.append(el('b', null, n.title), cat, st); b.title = n.title;
    b.onclick = () => { kg.select(n.id); kg.focus(n.id); onSelect(n); };
    return b; }));
}
function renderAsks(asks) {
  $('gAsks').replaceChildren(...asks.map(a => {
    const row = el('div', 'askchip'), what = el('span', null, a.text);
    row.style.setProperty('--c', a.state === 'scoping' ? 'var(--blue)' : a.state === 'refused' ? 'var(--orange)' : 'var(--red)');
    row.append(what);
    if (a.state === 'scoping') row.append(el('span', 's-run', 'reading your question'));
    else {
      row.append(el('span', 'why', a.note || (a.state === 'refused' ? 'That is outside AI and mathematics.' : 'That did not work.')));
      const x = el('button', null, 'dismiss'); x.onclick = async () => { await api(`/asks/${a.id}/dismiss`, 'POST').catch(() => {}); loadGraph(); }; row.append(x);
    }
    return row; }));
}
function renderEmpty(g) {
  const empty = !g.nodes.length && !g.asks.some(a => a.state === 'scoping');
  $('gEmpty').classList.toggle('hidden', !empty);
}
$('askForm').onsubmit = async e => {
  e.preventDefault();
  const text = $('askText').value.trim();
  if (text.length < 3) { $('askErr').textContent = 'Say what you want to understand, in a sentence.'; return; }
  $('askErr').textContent = ''; $('askGo').disabled = true;
  try { await api('/ask', 'POST', {text}); $('askText').value = ''; awaiting = true; await loadGraph(); }
  catch (err) { $('askErr').textContent = err.message; }
  finally { $('askGo').disabled = !(G && G.enabled !== false); }
};

/* hover and the detail card */
function hideTip() { $('gTip').classList.add('hidden'); }
function onHover(n, x, y) {
  const tip = $('gTip');
  if (!n) { hideTip(); return; }
  const a = area(n.area);
  tip.replaceChildren(el('b', null, n.title), Object.assign(el('em', null, `${a.label} · ${n.mine ? STATE_TEXT[n.state] : n.state === 'stub' ? 'not in your graph yet' : 'a lesson exists'}`), {}), el('small', null, n.summary || ''));
  tip.querySelector('em').style.setProperty('--c', a.color);
  tip.classList.remove('hidden');
  const w = tip.offsetWidth, h = tip.offsetHeight;
  tip.style.left = Math.min(x + 16, window.innerWidth - w - 10) + 'px'; tip.style.top = Math.min(y + 16, window.innerHeight - h - 10) + 'px';
}
async function onSelect(n) {
  const card = $('gCard');
  if (!n) { shownId = null; card.classList.add('hidden'); if (G) renderList(G); return; }
  shownId = n.id; if (G) renderList(G);
  card.classList.remove('hidden');
  renderCard(n, null);
  try { const c = await api(`/concepts/${n.id}`); if (shownId === n.id) renderCard({...n, state: c.state, mine: c.mine, topic_id: c.topic_id, summary: c.summary || n.summary}, c); }
  catch { /* the card already shows what the graph knows */ }
}
function renderCard(n, c) {
  const card = $('gCard'), a = area(n.area), kids = [];
  const close = el('button', 'x', '×'); close.setAttribute('aria-label', 'Close'); close.onclick = () => { kg.select(null); onSelect(null); };
  const pill = el('span', 'pill', a.label); pill.style.setProperty('--c', a.color);
  const st = el('span', 'pill', n.mine ? STATE_TEXT[n.state] || n.state : n.state === 'stub' ? 'not in your graph' : 'lesson exists'); st.style.setProperty('--c', n.state === 'stalled' ? 'var(--red)' : n.state === 'building' ? 'var(--blue)' : 'var(--dim)');
  kids.push(close, el('h2', null, n.title), el('div', null), el('p', 'sum', n.summary || ''));
  kids[2].append(pill, st);
  const acts = el('div', 'acts');
  if (n.topic_id && n.state !== 'stalled') { const b = el('button', 'primary', n.mine ? 'open lesson' : 'add to my graph and open'); b.onclick = () => openNode(n); acts.append(b); }
  else if (n.state === 'stalled') { const b = el('button', 'primary', 'resume writing'); b.onclick = async () => { try { await api(`/concepts/${n.id}/retry`, 'POST'); } catch (e) { $('askErr').textContent = e.message; } loadGraph(); }; acts.append(b); }
  else { const b = el('button', 'primary', 'learn this'); b.onclick = () => learnNode(n); acts.append(b); }
  if (n.mine) { const b = el('button', null, 'remove from my graph'); b.onclick = async () => { await api(`/concepts/${n.id}`, 'DELETE').catch(() => {}); kg.select(null); onSelect(null); loadGraph(); }; acts.append(b); }
  kids.push(acts);
  if (!n.topic_id && !n.mine) kids.push(el('p', 'sum', 'The first lesson on this takes about a minute to write. After that it is there for everyone.'));
  if (c) {
    const groups = [['needs first', c.prerequisites], ['leads to', c.leads_to], ['related', c.related]];
    groups.forEach(([title, items]) => {
      if (!items.length) return;
      const g = el('div', 'grp'); g.append(el('h4', null, title));
      items.forEach(it => {
        const b = el('button'), dot = el('i', it.mine ? '' : 'ghost'); dot.style.setProperty('--c', area(it.area).color);
        b.append(dot, el('span', null, it.title)); b.title = it.reason || ''; b.onclick = () => selectById(it); g.append(b);
      });
      kids.push(g);
    });
  }
  card.replaceChildren(...kids);
}
async function selectById(it) {
  const node = G && G.nodes.find(n => n.id === it.id);
  if (node) { kg.select(node.id); kg.focus(node.id); onSelect(node); return; }
  try { const c = await api(`/concepts/${it.id}`); onSelect({id: c.id, title: c.title, area: c.area, summary: c.summary, mine: c.mine, state: c.state, topic_id: c.topic_id, degree: 0}); } catch { /* gone */ }
}
async function learnNode(n) {
  $('askErr').textContent = '';
  try { await api(`/concepts/${n.id}/learn`, 'POST'); awaiting = true; kg.select(null); onSelect(null); await loadGraph(); }
  catch (e) { $('askErr').textContent = e.message; }
}
async function openNode(n) {
  if (!n.topic_id) { learnNode(n); return; }
  try { if (!n.mine) await api(`/concepts/${n.id}/learn`, 'POST'); }
  catch (e) { $('askErr').textContent = e.message; return; }
  openConcept(n.id, n.title, n.topic_id);
}
$('gFind').oninput = e => kg && kg.setQuery(e.target.value);
$('gGhosts').checked = showGhosts;
$('gGhosts').onchange = e => {
  showGhosts = e.target.checked;
  try { localStorage.setItem('lp_ghosts', showGhosts ? '1' : '0'); } catch { /* not remembered */ }
  if (G) { kg.setData(visible(G)); renderAreas(visible(G)); }
};
$('zIn').onclick = () => kg.zoomBy(1.3); $('zOut').onclick = () => kg.zoomBy(1 / 1.3); $('zFit').onclick = () => { kg.autoFit = true; kg.fit(); };
const narrow = q => window.matchMedia(q).matches;
let railOpen = true;
try { railOpen = localStorage.getItem('lp_rail') !== '0'; } catch { /* default */ }
function applyRail() { $('graphView').classList.toggle('rc', !railOpen); }
function toggleRail() {
  if (narrow('(max-width: 1100px)')) { $('gList').classList.toggle('show'); return; }
  railOpen = !railOpen; applyRail();
  try { localStorage.setItem('lp_rail', railOpen ? '1' : '0'); } catch { /* not remembered */ }
}
applyRail();
$('zList').onclick = toggleRail; $('gListX').onclick = () => { if (narrow('(max-width: 1100px)')) $('gList').classList.remove('show'); else toggleRail(); };
$('zFilter').onclick = () => $('gSearch').classList.toggle('show');

/* ---- a concept's lesson page ---- */
async function openConcept(id, title, tid) {
  conceptId = id;
  $('conn').replaceChildren(el('span', 'dim', 'loading'));
  openTopic(tid, title);
  try { renderConn(await api(`/concepts/${id}`)); } catch { $('conn').replaceChildren(); }
}
function renderConn(c) {
  const box = $('conn'), parts = [];
  [['needs first', c.prerequisites], ['leads to', c.leads_to], ['related', c.related]].forEach(([title, items]) => {
    if (!items.length) return;
    parts.push(el('h4', null, title));
    items.forEach(it => {
      const b = el('button'), dot = el('i', it.mine ? '' : 'ghost'); dot.style.setProperty('--c', area(it.area).color);
      b.append(dot, el('span', null, it.title)); b.title = it.reason || ''; b.onclick = () => visit(it); parts.push(b);
    });
  });
  box.replaceChildren(...(parts.length ? parts : [el('span', 'dim', 'Nothing connected yet. Connections appear as you add topics.')]));
}
async function visit(it) {
  if (it.topic_id) {
    try { if (!it.mine) await api(`/concepts/${it.id}/learn`, 'POST'); } catch (e) { return; }
    openConcept(it.id, it.title, it.topic_id);
  } else {
    await showGraph();
    learnNode({id: it.id});
  }
}

/* ---- work it out yourself ---- */
function addMsg(m) {
  const d = el('div', 'msg ' + m.role); d.append(el('small', null, m.role === 'tutor' ? (m.action || 'tutor') + ' ›' : 'you ›'), el('div', null, m.content));
  $('chat').append(math(d)); $('chat').scrollTop = $('chat').scrollHeight;
}
function render(v) {
  drawGraph(v.nodes);
  $('progress').style.width = (v.progress.total ? 100 * v.progress.done / v.progress.total : 0) + '%';
  (v.messages || []).forEach(addMsg);
  const learning = v.phase === 'learning';
  ['answer', 'send', 'hint', 'reveal'].forEach(i => $(i).disabled = !learning);
  renderQuiz(v);
  if (v.phase === 'done' && v.pre_score != null && v.post_score != null && !$('chat').dataset.scored) {
    $('chat').dataset.scored = 1;
    addMsg({role: 'tutor', action: 'result', content: `Quiz before: ${Math.round(v.pre_score * 100)}%. After: ${Math.round(v.post_score * 100)}%.`});
  }
}
function renderQuiz(v) {
  const box = $('quiz'); box.replaceChildren(); box.classList.toggle('hidden', !v.quiz);
  if (!v.quiz) return;
  box.append(el('p', 'dim', v.phase === 'pre_quiz' ? 'Three quick questions first, to measure what you learn. Guessing is fine, and you can skip them.' : 'The same three questions again.'));
  v.quiz.forEach((q, i) => {
    const d = el('div', 'q'); d.append(el('div', null, `${i + 1}. ${q.question}`));
    q.options.forEach((o, j) => { const l = el('label'), r = el('input'); r.type = 'radio'; r.name = 'q' + i; r.value = j; l.append(r, el('span', null, o)); d.append(l); });
    box.append(d);
  });
  const b = el('button', 'primary', 'submit'), skip = el('button', null, 'skip the quiz'), acts = el('div', 'row');
  acts.style.marginBottom = '14px'; acts.append(b, skip); box.append(acts);
  skip.onclick = () => act(() => api(`/topics/${topicId}/skip-quiz`, 'POST'));
  math(box);
  b.onclick = () => act(() => api(`/topics/${topicId}/quiz`, 'POST', {answers: v.quiz.map((_, i) => { const c = document.querySelector(`input[name=q${i}]:checked`); return c ? +c.value : -1; })}));
}
let lastNodes = null, picked = null;
const NODE_STATE = {given: 'given', mastered: 'you derived it', revealed: 'shown to you', current: 'current step', locked: 'not yet'};
function pickNode(n) {
  picked = n.id; document.querySelectorAll('.gn').forEach(g => g.classList.toggle('sel', +g.dataset.id === n.id));
  document.querySelectorAll('.edge').forEach(e => e.classList.toggle('lit', +e.dataset.child === n.id));
  const d = $('nodeDetail'), head = el('div'); d.className = '';
  head.append(el('span', 'tag', `step ${n.id}`), el('span', 'tag', NODE_STATE[n.state]),
    n.kind === 'claim' ? el('span', 'tag ' + (n.checked ? 'c-green' : ''), n.checked ? 'machine-checked' : 'not checked yet') : el('span', 'tag c-blue', n.kind));
  const uses = n.parents.length ? el('div', 'dim', 'uses ' + n.parents.map(p => 'step ' + p).join(' · ')) : '';
  d.replaceChildren(head, el('div', 'stmt', n.statement || (n.state === 'current' ? 'This is the step the tutor is asking you to work out.' : 'Hidden until you work it out, or ask the tutor to show it.')), uses);
  head.style.marginBottom = '8px'; math(d);
}
function drawGraph(nodes) {
  lastNodes = nodes;
  const box = $('graph'), avail = box.clientWidth;
  if (!avail) return;                                          // the tab is hidden; drawn when it opens
  const NS = 'http://www.w3.org/2000/svg', GX = 14, GY = 38, H = 82, by = {}, layer = {};
  nodes.forEach(n => by[n.id] = n);
  const depth = id => { if (layer[id] != null) return layer[id]; layer[id] = 0;          // longest path from a starting fact
    const ps = by[id].parents.filter(p => by[p]); layer[id] = ps.length ? 1 + Math.max(...ps.map(depth)) : 0; return layer[id]; };
  nodes.forEach(n => depth(n.id));
  const cols = Math.max(1, Math.min(4, Math.floor((avail + GX) / (190 + GX)))), W = Math.floor((avail - (cols - 1) * GX) / cols), rows = [];
  [...new Set(Object.values(layer))].sort((a, b) => a - b).forEach(l => {
    const row = nodes.filter(n => layer[n.id] === l); for (let i = 0; i < row.length; i += cols) rows.push(row.slice(i, i + cols)); });
  const pos = {}, height = rows.length * (H + GY) - GY;
  rows.forEach((row, r) => row.forEach((n, i) => { pos[n.id] = {x: (avail - row.length * (W + GX) + GX) / 2 + i * (W + GX), y: r * (H + GY)}; }));
  const svg = document.createElementNS(NS, 'svg'); svg.setAttribute('width', avail); svg.setAttribute('height', height);
  nodes.forEach(n => n.parents.forEach(pid => { if (!pos[pid]) return;
    const a = pos[pid], b = pos[n.id], e = document.createElementNS(NS, 'path'), x1 = a.x + W / 2, y1 = a.y + H, x2 = b.x + W / 2, y2 = b.y, m = Math.max(18, (y2 - y1) / 2);
    e.setAttribute('d', `M${x1},${y1} C${x1},${y1 + m} ${x2},${y2 - m} ${x2},${y2}`); e.setAttribute('class', 'edge'); e.dataset.child = n.id; svg.append(e); }));
  const kids = [svg];
  nodes.forEach(n => {
    const d = el('div', 'gn ' + n.state); d.dataset.id = n.id; d.style.left = pos[n.id].x + 'px'; d.style.top = pos[n.id].y + 'px'; d.style.width = W + 'px'; d.style.height = H + 'px';
    d.append(el('small', null, `${n.id} · ${n.kind === 'claim' ? NODE_STATE[n.state] : n.kind}`), el('div', 'tx', n.statement || (n.state === 'current' ? 'work this out' : 'hidden')));
    d.onclick = () => pickNode(n); kids.push(d); });
  box.style.height = height + 'px'; box.replaceChildren(...kids); math(box);
  const again = nodes.find(n => n.id === picked) || nodes.find(n => n.state === 'current'); if (again) pickNode(again);
}
window.addEventListener('resize', () => { clearTimeout(resizeTimer); resizeTimer = setTimeout(() => { if (lastNodes && topicId != null) drawGraph(lastNodes); }, 150); });
async function act(fn) {
  if (busy) return; busy = true; $('chatErr').textContent = '';
  try { render(await fn()); } catch (e) { $('chatErr').textContent = e.message; }
  busy = false; loadActivity();
}
function send(text) { if (!text) return; addMsg({role: 'learner', content: text}); $('answer').value = '';
  act(() => api(`/topics/${topicId}/message`, 'POST', {text})); }
async function toggleExplain() {
  const box = $('explain');
  if (!box.classList.contains('hidden')) { box.classList.add('hidden'); $('explainBtn').textContent = 'show every step'; return; }
  box.replaceChildren(el('div', 'dim', 'loading')); box.classList.remove('hidden'); $('explainBtn').textContent = 'hide the steps';
  try {
    const steps = await api(`/topics/${topicId}/explain`); box.replaceChildren();
    steps.forEach((s, i) => {
      const d = el('div', 'step'), tag = s.kind === 'claim' ? (s.checked ? 'machine-checked' : 'not checked yet') : `given · ${s.kind}`;
      d.append(el('small', s.kind === 'claim' && s.checked ? 's-done' : 'dim', `${i + 1}. [${s.id}] ${tag}`), el('div', null, s.statement));
      if (s.kind === 'claim') d.append(el('div', 'dim', s.why || (s.uses.length ? `Follows from ${s.uses.map(u => '[' + u + ']').join(', ')}.` : '')));
      box.append(d);
    });
    math(box);
  } catch (e) { box.replaceChildren(el('div', 'err', e.message)); }
}
async function startTutor(id) {
  await act(async () => { const v = await api(`/topics/${id}/start`, 'POST');
    const seen = new Set(v.messages.map(m => m.content)); v.history.filter(m => !seen.has(m.content)).forEach(addMsg); return v; });
}

/* ---- the lesson ---- */
function tab(name) {
  $('lessonTab').classList.toggle('hidden', name !== 'lesson'); $('workTab').classList.toggle('hidden', name !== 'work');
  $('tabLesson').classList.toggle('on', name === 'lesson'); $('tabWork').classList.toggle('on', name === 'work');
  $('tocBox').classList.toggle('hidden', name !== 'lesson');
  if (name === 'work' && lastNodes) drawGraph(lastNodes);
}
const SECTIONS = [['What it is', 'foundations'], ['Why it exists', 'foundations'], ['The building blocks', 'foundations'], ['What it rests on', 'foundations'], ['How the pieces connect', 'foundations'],
  ['Deriving it, step by step', 'derivation'], ['A picture to keep in your head', 'derivation'], ['Test yourself', 'practice'], ['Where it stops working', 'practice'], ['How it connects to other ideas', 'practice'], ['Teach it back', 'practice']];
function sec(n, ...kids) {
  const d = el('div', 'sec'), h = el('h2'); d.id = 'sec' + n; h.append(el('b', null, String(n).padStart(2, '0')), document.createTextNode(SECTIONS[n - 1][0]));
  d.append(h, ...kids.filter(Boolean)); return d;
}
function para(text, cls) { return text ? el('p', cls || null, text) : null; }
function tagged(cls, tag, text) { const p = el('p'); p.append(el('span', 'tag ' + cls, tag), document.createTextNode(text)); return p; }
function fold(label, ...kids) {
  const b = el('button', null, label), box = el('div', 'hidden'), w = el('div', 'fold'); box.append(...kids.filter(Boolean)); box.style.marginTop = '10px';
  b.onclick = () => box.classList.toggle('hidden'); w.append(b, box); return w;
}
const WAITING = {foundations: 'what it is, why it exists and what it is built from', derivation: 'the step-by-step derivation, the mental model and a worked example', practice: 'practice problems, limits, connections and the teach-back'};
function sig(L, id) { return id + ':' + (L.reviewing ? 'r' : '') + (L.parts.review ? L.parts.review.issues.filter(i => i.applied).length : '') + Object.keys(L.parts).sort().join(',') + ':' + L.pending.join(',') + ':' + L.failed.join(',') + ':' + L.steps.filter(s => s.checked).length; }
async function loadLesson() {
  clearTimeout(lessonTimer);
  if (topicId == null || $('learn').classList.contains('hidden')) return;
  const id = topicId; let L;
  try { L = await api(`/topics/${id}/lesson`); } catch (e) { $('lesson').replaceChildren(el('div', 'err', e.message)); return; }
  if (id !== topicId) return;
  lastLesson = L;
  if ($('lesson').dataset.sig !== sig(L, id) && !document.activeElement.matches('#lesson textarea')) renderLesson(L, id);
  renderToc(L);
  $('tutorWait').classList.toggle('hidden', L.tutor_ready);
  if (L.tutor_ready && tutorFor !== id) { tutorFor = id; startTutor(id); }
  if ((L.pending.length || L.reviewing || !L.tutor_ready) && ++lessonPolls < 200) lessonTimer = setTimeout(loadLesson, 4000);
}
function renderToc(L) {
  $('toc').replaceChildren(...SECTIONS.map(([title, part], i) => {
    const ready = !!L.parts[part], a = el('a', ready ? 'ready' : 'soon'); a.append(el('b', null, String(i + 1).padStart(2, '0')), el('span', null, title));
    if (ready) a.onclick = () => $('sec' + (i + 1)).scrollIntoView({behavior: 'smooth'});
    return a; }));
}
function renderLesson(L, id) {
  const box = $('lesson'), F = L.parts.foundations, D = L.parts.derivation, P = L.parts.practice, out = [];
  box.dataset.sig = sig(L, id);
  const wait = part => L.pending.includes(part) ? el('div', 'wait', `Writing ${WAITING[part]}.`) :
    (() => { const d = el('div', 'wait', `Could not write ${WAITING[part]}. `), b = el('button', null, 'try again');
             b.onclick = async () => { await api(`/topics/${id}/lesson/retry`, 'POST'); box.dataset.sig = ''; lessonPolls = 0; loadLesson(); }; d.append(b); return d; })();
  const R = L.parts.review;
  if (R || L.reviewing) {
    const b = el('div', 'review' + (R && R.issues.length ? ' flag' : ''));
    if (!R) b.append(el('div', 'dim', 'A second agent is checking this lesson for errors.'));
    else if (!R.issues.length) b.append(el('div', null, 'Checked by a second agent: no errors found. That is a review by another model, not a proof.'));
    else {
      const done = R.issues.filter(i => i.applied).length, n = R.issues.length;
      b.append(el('div', null, done === n ? `A second agent found ${n} ${n === 1 ? 'error' : 'errors'} in this lesson and corrected ${n === 1 ? 'it' : 'them'}. What was wrong is listed here.`
        : `A second agent found ${n} ${n === 1 ? 'error' : 'errors'} in this lesson and corrected ${done}. Read the uncorrected ones before relying on the sections they point to.`));
      if (done === n) b.classList.remove('flag');
      R.issues.forEach(i => { const c = el('div', 'card'), go = el('a', null, `section ${String(i.section).padStart(2, '0')}`);
        go.onclick = () => { const t = $('sec' + i.section); if (t) t.scrollIntoView({behavior: 'smooth'}); };
        const h = el('p', 'note'); h.append(go, document.createTextNode('   '), el('span', 'tag ' + (i.applied ? 'c-green' : 'c-orange'), i.applied ? 'corrected in the lesson' : 'not corrected'));
        c.append(h, el('div', 'stmt', i.quote), tagged('c-orange', i.applied ? 'was wrong' : 'problem', i.problem), tagged('c-green', i.applied ? 'now says' : 'should be', i.fix)); b.append(c); });
    }
    out.push(b);
  }
  if (F) {
    out.push(sec(1, para(F.what_it_is), el('h4', null, 'What it covers, and what it does not'), para(F.scope)));
    out.push(sec(2, para(F.why_it_exists), el('h4', null, 'Without it'), para(F.without_it)));
    out.push(sec(3, para('Most basic first. Each one only uses the ones before it.', 'note'), ...F.building_blocks.map(b => {
      const c = el('div', 'card'); c.append(el('h4', null, b.name), para(b.plain), b.example ? el('p', 'eg', b.example) : '');
      if (b.needs && b.needs.length) c.append(para('builds on: ' + b.needs.join(' · '), 'note'));
      return c; })));
    const KIND = {fact: 'c-green', assumption: 'c-orange', convention: 'c-blue'};
    out.push(sec(4, para('fact: can be established · assumption: taken on trust so the method works · convention: a choice that could have gone another way', 'note'),
      ...F.principles.map(pr => { const c = el('div', 'card'); c.append(tagged(KIND[pr.kind] || '', pr.kind, pr.statement), el('h4', null, 'Why'), para(pr.why), el('h4', null, 'When it fails'), para(pr.when_it_fails)); return c; })));
    out.push(sec(5, para(F.how_they_connect)));
  } else out.push(wait('foundations'));
  if (D) {
    const by = {}; D.steps.forEach(x => by[x.id] = x);
    out.push(sec(6, ...L.steps.map((st, i) => {
      const x = by[st.id] || {}, c = el('div', 'card'), h = el('h4', null, `Step ${i + 1}  `);
      h.append(el('span', 'tag ' + (st.kind !== 'claim' ? 'c-blue' : st.checked ? 'c-green' : ''), st.kind === 'claim' ? (st.checked ? 'machine-checked' : 'not checked yet') : 'starting point'));
      c.append(h, el('div', 'stmt', st.statement), para(x.explain), x.why || st.why ? el('h4', null, 'Why it follows') : '', para(x.why || st.why));
      if (x.assumption) c.append(tagged('c-orange', 'assumption', x.assumption));
      return c; })));
    out.push(sec(7, para(D.mental_model), el('h4', null, 'Worked example, start to finish'), para(D.worked_example)));
  } else out.push(wait('derivation'));
  if (P) {
    out.push(sec(8, para('Try each one before opening the hint or the answer.', 'note'), ...P.problems.map((q, i) => {
      const c = el('div', 'card'); c.append(el('h4', null, `Problem ${i + 1}`), para(q.question), fold('hint', para(q.hint)), fold('answer', el('div', 'stmt', q.answer), para(q.why))); return c; })));
    out.push(sec(9, ...P.limitations.map(l => { const c = el('div', 'card'); c.append(para(l.limit), tagged('c-green', 'instead', l.instead)); return c; })));
    out.push(sec(10, ...P.related.map(r => tagged('c-blue', r.concept, r.relation))));
    const ta = el('textarea'), go = el('button', 'primary', 'check my explanation'), res = el('div'); ta.placeholder = 'Explain it from scratch, in your own words, without looking above.'; res.style.marginTop = '14px';
    go.onclick = async () => {
      if (ta.value.trim().length < 20) { res.replaceChildren(el('div', 'err', 'Write at least a few sentences.')); return; }
      go.disabled = true; res.replaceChildren(el('div', 'wait', 'Reading your explanation.'));
      try {
        const g = await api(`/topics/${id}/teach-back`, 'POST', {text: ta.value});
        res.replaceChildren(para(g.feedback), g.revisit ? tagged('c-orange', 'go back to', g.revisit) : '',
          ...g.key_points.map((k, i) => tagged(g.covered.includes(i) ? 'c-green' : 'c-orange', g.covered.includes(i) ? 'covered' : 'missing', k))); math(res);
      } catch (e) { res.replaceChildren(el('div', 'err', e.message)); }
      go.disabled = false; loadActivity();
    };
    out.push(sec(11, para(P.teach_back), ta, go, res));
  } else out.push(wait('practice'));
  box.replaceChildren(...out); math(box);
}
async function loadActivity() {
  clearTimeout(actTimer);
  if (topicId == null || $('learn').classList.contains('hidden')) return;
  const id = topicId;
  try {
    const A = await api(`/topics/${id}/activity`); if (id !== topicId) return;
    renderFlow($('flow'), A, lastLesson); renderLog($('log'), A.log, false);
    const live = ['drafting', 'building', 'planning', 'queued'].includes(A.state) || A.writing.length, working = Object.values(A.agents).filter(a => a.running).length;
    setStatus(`learn "${$('topicTitle').textContent.slice(0, 60)}"`, [['agents', working ? working + ' working' : 'idle', working ? 'ok' : ''],
      ['lesson', (lastLesson ? ['foundations', 'derivation', 'practice'].filter(p => lastLesson.parts[p]).length : 0) + '/3'], ['checked', `${A.claims.checked}/${A.claims.total}`]]);
    if (live && lastLesson && !lastLesson.pending.length) loadLesson();          // picks up newly checked steps
    actTimer = setTimeout(loadActivity, live ? 5000 : 30000);
  } catch { /* decoration; the lesson does not depend on it */ }
}
async function openTopic(id, title) {
  $('explain').classList.add('hidden'); $('explainBtn').textContent = 'show every step';
  show('learn'); topicId = id; lastLesson = null; lastNodes = null; picked = null; tutorFor = null; lessonPolls = 0;
  $('graph').replaceChildren(); $('nodeDetail').className = 'dim'; $('nodeDetail').textContent = 'Click a box to read it in full.';
  $('lesson').replaceChildren(el('div', 'wait', 'Opening the lesson.')); $('lesson').dataset.sig = ''; $('toc').replaceChildren(); $('flow').replaceChildren(); $('log').replaceChildren();
  tab('lesson'); $('topicTitle').textContent = title; $('chat').replaceChildren(); delete $('chat').dataset.scored; $('quiz').classList.add('hidden');
  ['answer', 'send', 'hint', 'reveal'].forEach(i => $(i).disabled = true);
  loadLesson().then(loadActivity);
}

async function showStats() {
  const s = await api('/stats'); show('stats');
  const table = rows => { const t = el('table'); rows.forEach(([k, v]) => { const r = el('tr'); r.append(el('td', null, k), el('td', null, v)); t.append(r); }); return t; };
  const m = Object.entries(s.eval.metrics);
  $('evalBox').replaceChildren(m.length ? table(m.map(([k, v]) => [k, `${v.mean}  (${v.topics} topics)`])) : el('div', 'dim', 'No finished eval run yet.'));
  const t = s.tutoring, pct = x => x == null ? 'n/a' : Math.round(x * 100) + '%';
  $('kgBox').replaceChildren(table([['concepts', s.knowledge.concepts], ['with a lesson', s.knowledge.lessons], ['connections', s.knowledge.connections]]));
  $('tutorBox').replaceChildren(table([['sessions started', t.sessions], ['sessions finished', t.finished], ['average quiz before', pct(t.avg_pre_quiz)], ['average quiz after', pct(t.avg_post_quiz)], ['answers graded', t.answers_graded], ['answer leaks blocked', t.leaks_blocked]]));
  $('failBox').replaceChildren(s.failures.length ? table(s.failures.map(f => [f.category, f.n])) : el('div', 'dim', 'none recorded'));
}
$('explainBtn').onclick = toggleExplain; $('tabLesson').onclick = () => tab('lesson'); $('tabWork').onclick = () => tab('work');
$('back').onclick = () => showGraph();
$('login').onclick = () => auth('login'); $('signup').onclick = () => auth('signup');
$('pass').onkeydown = e => { if (e.key === 'Enter') auth('login'); };
$('logout').onclick = async () => { await api('/logout', 'POST').catch(() => {}); setUser(null); show('auth'); };
$('send').onclick = () => send($('answer').value.trim());
$('answer').onkeydown = e => { if (e.key === 'Enter') send($('answer').value.trim()); };
$('hint').onclick = () => send('hint'); $('reveal').onclick = () => send('show me');
$('navGraph').onclick = () => showGraph(); $('navStats').onclick = () => showStats().catch(() => show('auth'));
$('navData').onclick = async () => { $('dataBox').textContent = JSON.stringify(await api('/me/data'), null, 2); show('data'); };
$('deleteMe').onclick = async () => { if (confirm('Delete your account and everything stored about you? This cannot be undone.')) { await api('/me', 'DELETE'); setUser(null); show('auth'); } };
boot();
