const $ = s => document.querySelector(s);
const thread = $('#thread'), input = $('#in'), sendBtn = $('#send');
const params = new URLSearchParams(location.search);
const state = {
  sid: params.get('s') || localStorage.getItem('augury_sid') || '',
  region: localStorage.getItem('augury_region') || 'Australia',
  image: null,       // {b64, ext, url}
  busy: false
};
$('#region').value = state.region;

const EXAMPLES = [
  'What does capeweed indicate?',
  'I have thistles in my paddock',
  'How does this work?'
];

function el(tag, cls, text){
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
}
// Photos finish loading after the text lands; without this the transcript can
// sit above the newest turn with the footer covering it.
thread.addEventListener('load', () => scrollDown(false), true);

function scrollDown(force){
  const near = thread.scrollHeight - thread.scrollTop - thread.clientHeight < 140;
  if (force || near) thread.scrollTop = thread.scrollHeight;
}
function factsBlock(facts){
  const d = el('details');
  const keys = Object.keys(facts || {});
  d.appendChild(el('summary', '', 'See the data row (' + keys.length +
    (keys.length === 1 ? ' indicator)' : ' indicators)')));
  const t = el('table');
  for (const k of keys){
    const tr = el('tr');
    tr.appendChild(el('td', 'k', k));
    tr.appendChild(el('td', '', String(facts[k])));
    t.appendChild(tr);
  }
  d.appendChild(t);
  return d;
}
function cap(s){ return s ? s.charAt(0).toUpperCase() + s.slice(1) : s; }

// A candidate list is a question for the current turn. Once the user has replied,
// leaving the chips live invites a second, contradictory species choice.
function retireChips(){
  thread.querySelectorAll('.chips').forEach(c => c.remove());
}

function chips(list, onPick){
  const row = el('div', 'chips');
  for (const c of list){
    const latin = cap(c.canonical);
    const common = c.common ? cap(c.common) : '';
    const b = el('button', 'chip', (common &&
      common.toLowerCase() !== String(c.canonical).toLowerCase())
      ? common + ' — ' + latin : latin);
    b.onclick = () => onPick(c);
    row.appendChild(b);
  }
  return row;
}

// The same candidate list, with a reference photo under each species. The
// wrapper keeps the "chips" class so retirement and session cleanup still work.
function candidateCards(list, onPick){
  const grid = el('div', 'chips candidates');
  grid.setAttribute('role', 'group');
  grid.setAttribute('aria-label', 'Possible matches');
  for (const c of list) grid.appendChild(candidateCard(c, onPick));
  return grid;
}

function candidateCard(c, onPick){
  const latin = cap(c.canonical);
  const common = c.common ? cap(c.common) : '';
  const distinct = !!(common && latin &&
    common.toLowerCase() !== String(c.canonical).toLowerCase());
  const name = distinct ? common : latin;

  const card = el('div', 'candidate');
  const button = el('button', 'candidate-pick');
  button.type = 'button';

  const label = el('span', 'candidate-label');
  label.appendChild(el('span', 'candidate-name', name));
  if (distinct) label.appendChild(el('span', 'candidate-latin', latin));
  button.appendChild(label);

  const example = c.example || {};
  if (example.src){
    const thumb = el('span', 'candidate-thumb');
    const im = el('img');
    im.alt = 'Example photo of ' + name + (distinct ? ' — ' + latin : '');
    im.loading = 'lazy';
    im.decoding = 'async';
    // A missing gallery photo should leave a text card, not a broken icon.
    im.addEventListener('error', () => thumb.remove());
    im.src = example.src;
    thumb.appendChild(im);
    button.appendChild(thumb);
  }
  button.onclick = () => onPick(c);
  card.appendChild(button);

  // The credit sits below the button so its link does not compete with the pick.
  if (example.credit){
    const credit = example.href
      ? el('a', 'candidate-credit', example.credit)
      : el('span', 'candidate-credit', example.credit);
    if (example.href){
      credit.href = example.href;
      credit.target = '_blank';
      credit.rel = 'noopener noreferrer';
    }
    card.appendChild(credit);
  }
  return card;
}

function addMessage(m){
  const wrap = el('div', 'msg ' + (m.role === 'user' ? 'user' : 'assistant'));
  if (m.role !== 'user') wrap.appendChild(el('div', 'who', 'AUGURY'));
  if (m.image){
    const im = el('img', 'thumb'); im.src = m.image; im.alt = 'Photo sent';
    // A photo can age out of the session store; say so instead of a broken icon.
    im.onerror = () => im.replaceWith(el('div', 'fine', 'Photo no longer available'));
    wrap.appendChild(im);
  }
  if (m.text){ wrap.appendChild(el('div', 'bubble', m.text)); }
  if (m.facts && Object.keys(m.facts).length) wrap.appendChild(factsBlock(m.facts));
  if (m.candidates && m.candidates.length){
    const onPick = c => send({text: (c.common || c.canonical), species: c.canonical});
    const hasExamples = m.candidates.some(c => c.example && c.example.src);
    wrap.appendChild(hasExamples
      ? candidateCards(m.candidates, onPick)
      : chips(m.candidates, onPick));
  }
  thread.appendChild(wrap);
  scrollDown(false);
  return wrap;
}

function addDraft(){
  const wrap = el('div', 'msg assistant');
  // Screen readers announce additions to the live region; the draft is unverified.
  wrap.setAttribute('aria-hidden', 'true');
  wrap.appendChild(el('div', 'who', 'AUGURY'));
  const b = el('div', 'bubble draft', 'Reading…');
  wrap.appendChild(b);
  thread.appendChild(wrap);
  scrollDown(true);
  return {wrap, b};
}

function showIntro(){
  if (thread.querySelector('.msg') || thread.querySelector('.intro')) return;
  const wrap = el('div', 'intro');
  wrap.innerHTML = `
    <div class="intro-copy">
      <p class="eyebrow"><span class="rule" aria-hidden="true"></span>A reader for what grows</p>
      <h1>Read the soil.<br><em>Name the weed.</em></h1>
      <p class="intro-lede">Send a photo of what's growing, or type a plant name. AUGURY reads the soil indicators the plant points to — moisture, pH, fertility, structure, salinity — and sticks to what the database row says.</p>
      <div class="intro-questions"></div>
    </div>
    <div class="intro-art" aria-hidden="true">
      <svg viewBox="0 0 360 360" role="presentation">
        <defs>
          <radialGradient id="auguryIntroGlow" cx="50%" cy="46%" r="56%">
            <stop offset="0%" stop-color="#b3894f" stop-opacity=".16"/>
            <stop offset="100%" stop-color="#b3894f" stop-opacity="0"/>
          </radialGradient>
        </defs>
        <circle cx="180" cy="180" r="174" fill="url(#auguryIntroGlow)"/>
        <g class="intro-ticks">
          <circle cx="180" cy="180" r="150" fill="none" stroke="currentColor" stroke-opacity=".3" stroke-width="1"/>
          <circle cx="180" cy="180" r="144" fill="none" stroke="currentColor" stroke-opacity=".3" stroke-width="4" stroke-dasharray="1 8"/>
        </g>
        <circle cx="180" cy="180" r="118" fill="none" stroke="currentColor" stroke-opacity=".16" stroke-width="1"/>
        <circle cx="180" cy="180" r="110" fill="none" stroke="currentColor" stroke-opacity=".14" stroke-width="1" stroke-dasharray="2 7"/>
        <g fill="#b3894f" opacity=".85">
          <path d="M180 18l4 7-4 7-4-7z"/><path d="M180 328l4 7-4 7-4-7z"/>
          <path d="M18 180l7-4 7 4-7 4z"/><path d="M328 180l7-4 7 4-7 4z"/>
        </g>
        <g fill="currentColor" font-family="'Instrument Sans',sans-serif" font-size="9" letter-spacing="2.4" text-anchor="middle" opacity=".55">
          <text x="180" y="62">MOISTURE</text>
          <text x="180" y="302">STRUCTURE</text>
          <text x="308" y="184" transform="rotate(90 308 184)">FERTILITY</text>
          <text x="52" y="184" transform="rotate(-90 52 184)">SALINITY</text>
        </g>
        <g transform="translate(180 192)" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round">
          <path d="M0 56V-26" stroke-width="1.6"/>
          <path d="M0 34c-13 0-24-8-31-24 13-2 25 4 31 24Z" stroke-width="1.6" fill="currentColor" fill-opacity=".06"/>
          <path d="M0 34c13 0 24-8 31-24-13-2-25 4-31 24Z" stroke-width="1.6" fill="currentColor" fill-opacity=".06"/>
          <path d="M0 8c-10 0-19-7-24-19 10-1 20 4 24 19Z" stroke-width="1.4"/>
          <path d="M0 8c10 0 19-7 24-19-10-1-20 4-24 19Z" stroke-width="1.4"/>
          <path d="M0 56c-8 6-18 8-27 4M0 56c8 6 18 8 27 4" stroke-width="1.4" opacity=".7"/>
          <circle cx="0" cy="-30" r="2.2" fill="#b3894f" stroke="none"/>
        </g>
      </svg>
    </div>`;
  wrap.querySelector('.intro-questions').appendChild(chips(EXAMPLES.map(t => ({canonical: t, common: t})), c => {
    input.value = c.canonical; resize(); input.focus();
    send({text: c.canonical});
  }));
  thread.appendChild(wrap);
}

function setBusy(on){
  state.busy = on;
  sendBtn.disabled = on;
  $('#pickCam').disabled = on;
  $('#pickLib').disabled = on;
}

async function send(payload){
  if (state.busy) return;
  const text = (payload.text || '').trim();
  const image = payload.image || state.image;
  if (!text && !image) return;

  const intro = thread.querySelector('.intro');
  if (intro) intro.remove();
  retireChips();
  clearAttach(false);
  setBusy(true);
  const sentBubble = addMessage({role:'user', text: text, image: image ? image.url : null});
  const sentUrl = image ? image.url : null;
  input.value = ''; resize();

  const body = {session: state.sid, text: text, region: state.region};
  if (image) body.image_b64 = image.b64;
  if (payload.species) body.species = payload.species;
  const pairs = [];

  try {
    const res = await fetch('/api/chat/stream', {
      method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)
    });
    if (!res.ok || !res.body) throw new Error('stream unavailable');

    const reader = res.body.getReader(), dec = new TextDecoder();
    let buf = '', draft = null;
    while (true){
      const {value, done} = await reader.read();
      if (done) break;
      buf += dec.decode(value, {stream:true});
      let i;
      while ((i = buf.indexOf('\n\n')) >= 0){
        const chunk = buf.slice(0, i); buf = buf.slice(i + 2);
        let ev = 'message', data = '';
        for (const line of chunk.split('\n')){
          if (line.startsWith('event:')) ev = line.slice(6).trim();
          else if (line.startsWith('data:')) data += line.slice(5).trim();
        }
        if (!data) continue;
        let obj; try { obj = JSON.parse(data); } catch (e) { continue; }

        if (ev === 'draft'){
          if (!draft) draft = addDraft();
          draft.b.textContent = obj.text || 'Reading…';
          scrollDown(false);
        } else if (ev === 'final'){
          if (draft){ draft.wrap.remove(); draft = null; }
          state.sid = obj.session || state.sid;
          localStorage.setItem('augury_sid', state.sid);
          if (sentUrl && obj.user && obj.user.image &&
              (obj.user.text || '') === text){
            const im = sentBubble.querySelector('img.thumb');
            if (im) im.src = obj.user.image;
            if (sentUrl.startsWith('blob:')) URL.revokeObjectURL(sentUrl);
          }
          addMessage(obj.message);
        } else if (ev === 'error'){
          if (draft){ draft.wrap.remove(); draft = null; }
          addMessage({role:'assistant', text: obj.message || 'Something went wrong.',
                      kind:'error'});
        }
      }
    }
  } catch (err){
    // Streaming is the fast path; the blocking endpoint is the safety net.
    try {
      const res = await fetch('/api/chat', {
        method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)
      });
      const obj = await res.json();
      state.sid = obj.session || state.sid;
      localStorage.setItem('augury_sid', state.sid);
      if (sentUrl && obj.user && obj.user.image && (obj.user.text || '') === text){
        const im = sentBubble.querySelector('img.thumb');
        if (im) im.src = obj.user.image;
        if (sentUrl.startsWith('blob:')) URL.revokeObjectURL(sentUrl);
      }
      addMessage(obj.message || {role:'assistant', text:'No answer came back.',
                                 kind:'error'});
    } catch (err2){
      addMessage({role:'assistant', kind:'error',
                  text:'I could not reach the reading service. Is the AUGURY server running?'});
    }
  } finally {
    setBusy(false);
    input.focus();
  }
}

function clearAttach(revoke){
  // A sent bubble keeps its blob URL until the server's durable one lands; revoking
  // here made the just-sent photo show as a broken image.
  if (revoke !== false && state.image && state.image.url.startsWith('blob:'))
    URL.revokeObjectURL(state.image.url);
  state.image = null;
  $('#attach').innerHTML = '';
}

function setImage(file){
  const rd = new FileReader();
  rd.onload = () => {
    clearAttach();
    state.image = {b64: rd.result, url: URL.createObjectURL(file)};
    const box = $('#attach');
    const im = el('img'); im.src = state.image.url; im.alt = 'Attached photo';
    const x = el('button', 'x', '×');
    x.onclick = clearAttach;
    x.setAttribute('aria-label', 'Remove photo');
    box.appendChild(im); box.appendChild(x);
    input.focus();
  };
  rd.readAsDataURL(file);
}

$('#cam').onchange = ev => { const f = ev.target.files && ev.target.files[0]; if (f) setImage(f); ev.target.value = ''; };
$('#lib').onchange = ev => { const f = ev.target.files && ev.target.files[0]; if (f) setImage(f); ev.target.value = ''; };
$('#pickCam').onclick = () => $('#cam').click();
$('#pickLib').onclick = () => $('#lib').click();
sendBtn.onclick = () => send({text: input.value});

function resize(){
  input.style.height = 'auto';
  input.style.height = Math.min(input.scrollHeight, 120) + 'px';
}
input.addEventListener('input', resize);
input.addEventListener('keydown', ev => {
  const fine = window.matchMedia('(pointer:fine)').matches;
  if (ev.key === 'Enter' && !ev.shiftKey && fine){
    ev.preventDefault();
    send({text: input.value});
  }
});

$('#region').onchange = ev => {
  state.region = ev.target.value;
  localStorage.setItem('augury_region', state.region);
};

$('#new').onclick = () => {
  state.sid = '';
  localStorage.removeItem('augury_sid');
  thread.innerHTML = '';
  clearAttach();
  showIntro();
  input.focus();
};

async function restore(){
  showIntro();
  if (!state.sid) return;
  try {
    const res = await fetch('/api/session/' + encodeURIComponent(state.sid));
    if (!res.ok) return;
    const obj = await res.json();
    if (!obj.session){ return; }
    state.region = obj.region || state.region;
    $('#region').value = state.region;
    if (obj.messages && obj.messages.length){
      thread.innerHTML = '';
      for (const m of obj.messages) addMessage(m);
      // Photos load after the text, so a scroll now lands short of the bottom.
      // Candidate photos sit in fixed-aspect boxes (no layout shift) and are
      // lazy, so waiting on one off screen could hang the restore.
      await Promise.all([...thread.querySelectorAll('img.thumb')].map(im => im.complete
        ? Promise.resolve()
        : new Promise(done => { im.onload = done; im.onerror = done; })));
      const msgs = [...thread.querySelectorAll('.msg')];
      msgs.slice(0, -1).forEach(m => m.querySelectorAll('.chips').forEach(c => c.remove()));
      scrollDown(true);
    }
  } catch (e) { /* offline start is still a usable page */ }
}

restore();
input.focus();
