// impronta di questa versione dello script: la prende dall'indirizzo con cui e' stato caricato (app.js?v=...)
window.BUILD = (() => { try { return new URL(document.currentScript.src).searchParams.get('v') || ''; } catch { return ''; } })();
(() => {
'use strict';

// i pallini che battono vanno all'unisono: ognuno partirebbe da quando viene ridisegnato
document.addEventListener('animationstart', e => {
  if (e.animationName === 'batte') e.target.getAnimations({subtree: true}).forEach(x => { x.startTime = 0; });
});

// ---------- utilità ----------
const $ = (s, r = document) => r.querySelector(s);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const ls = {
  get(k, d) { try { const v = localStorage.getItem(`pdc.${k}`); return v === null ? d : JSON.parse(v); } catch { return d; } },
  set(k, v) { try { localStorage.setItem(`pdc.${k}`, JSON.stringify(v)); } catch { /* memoria del browser negata */ } },
};
const num = (v, d = 1) => (v == null || isNaN(v)) ? '—' : Number(v).toLocaleString('it-IT', {minimumFractionDigits: d, maximumFractionDigits: d});
const gr = v => v == null ? '—' : `${num(v)}°`;
const hhmm = t => new Date(t * 1000).toLocaleTimeString('it-IT', {hour: '2-digit', minute: '2-digit'});
// ogni frase mostrata finisce col punto, anche se arriva senza (dal server o da un servizio)
const punto = s => /[.!?…:](<\/[^>]+>|\s)*$/.test(s) ? s : `${s}.`;
// riquadro di ogni problema o avvertenza con un testo: titolo colorato e motivo sotto ('testo' è HTML già protetto)
const boxAvviso = (titolo, testo, livello = 'warn') => `<div class="avviso ${livello}"><b>${titolo}</b><span>${punto(testo)}</span></div>`;
// scritta sotto i valori di una card, nel box colorato dei badge
const avviso = (t, col) => `<span class="ora-n"><span class="badge on" style="--acc:var(--${col})">${t}</span></span>`;
const dm = t => new Date(t * 1000).toLocaleString('it-IT', {day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit'});
const data = (t, o) => new Date(t * 1000).toLocaleDateString('it-IT', o);
const giornoMese = t => data(t, {day: '2-digit', month: '2-digit'});
const stessoGiorno = (a, b) => new Date(a * 1000).toDateString() === new Date(b * 1000).toDateString();
const inOre = h => h == null ? '—' : num(h, 1).replace(/,0$/, '');
const durata = (m, ore = 'h') => m < 90 ? `${m} min` : `${inOre(m / 60)} ${ore}`;

const PAGINE = {dashboard: 'Dashboard', analisi: 'Analisi', efficienza: 'Efficienza', dispositivi: 'Dispositivi', impostazioni: 'Impostazioni'};
// pagine fuori dalla barra del telefono: raggiungibili da un link (Changelog)
const TITOLI = {changelog: 'Changelog', ...PAGINE};
const icona = disegno => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">${disegno}</svg>`;
const ICONE = {
  dashboard: icona('<rect x="3" y="3" width="7.5" height="9" rx="2"/><rect x="13.5" y="3" width="7.5" height="5.5" rx="2"/><rect x="13.5" y="12" width="7.5" height="9" rx="2"/><rect x="3" y="15.5" width="7.5" height="5.5" rx="2"/>'),
  analisi: icona('<path d="M3 3v18h18"/><path d="M7 15l4-5 3 3 5-7"/>'),
  efficienza: icona('<path d="M13 2L4 14h7l-1 8 9-12h-7l1-8z"/>'),
  dispositivi: icona('<rect x="5" y="5" width="14" height="14" rx="3"/><rect x="9.5" y="9.5" width="5" height="5" rx="1"/><path d="M9 2v3M15 2v3M9 19v3M15 19v3M2 9h3M2 15h3M19 9h3M19 15h3"/>'),
  impostazioni: icona('<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/>'),
  changelog: icona('<path d="M8 6h12M8 12h12M8 18h12"/><circle cx="4" cy="6" r="1"/><circle cx="4" cy="12" r="1"/><circle cx="4" cy="18" r="1"/>'),
  esci: icona('<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><path d="M16 17l5-5-5-5"/><path d="M21 12H9"/>'),
};
const COL = {casa: '#e4643f', acs: '#4791cc', sbr: '#ecd58a', riposo: '#524940', nodati: 'url(#tratti)'};
const NOMI_BREVI = {casa: 'Risc.', acs: 'Acqua', sbr: 'Sbrin.', riposo: 'Standby', nodati: 'Nessun dato'};
const NOMI = {casa: 'Riscaldamento casa', acs: 'Acqua calda', sbr: 'Sbrinamento', riposo: 'Standby', nodati: 'Nessun dato'};
const PC = matchMedia('(min-width:761px)');      // nomi interi su computer, corti sul telefono
const nomeIntero = k => k === 'casa' ? 'Riscaldamento' : NOMI[k];
const nomeModo = k => PC.matches ? nomeIntero(k) : NOMI_BREVI[k];
// disegno della finestrella (icona nei grafici e nei riquadri)
const FIN_PATH = 'M-3.2 -4.7H3.2V4.7H-3.2zM-3.2 -4.7L-7.2 -5.8V5.8L-3.2 4.7M-7.2 0H-3.2M3.2 -4.7L7.2 -5.8V5.8L3.2 4.7M7.2 0H3.2';

const leggiHash = () => location.hash.replace('#/', '').split('/');     // «#/impostazioni/avvisi» -> ['impostazioni', 'avvisi']
const S = {
  pagina: (leggiHash()[0] in TITOLI) ? leggiHash()[0] : 'dashboard',
  sub: leggiHash()[1] || '',
  range: ls.get('range', '24h'), rangeEff: ls.get('rangeEff', '7g'), custom: ls.get('custom', null),
  dati: null, sse: false, off: 0, solo: false, log: false, fetchedAt: 0, gW: 0, tel: false,
  fine: null, grafici: null, zoom: null, ripeti: null, mod: null, occ: {},   // grafici, spostamento e comandi
  confronto: false, comeAperti: new Set(), dpag: null, fsvAperti: new Set(), clPlugin: '', opt: {}, meteoAperto: false, finScegli: 0, finSel: null,
  fuori: false, sporco: false, ricarica: false,
  fsvMod: null, fsvVal: '', fsvErr: '', fsvOcc: false, reg: null, regMod: null, regVal: '', regErr: '', regOcc: false,
  boostMod: false, boostVal: '', boostErr: '', boostOcc: false,
};
const ora = () => Math.floor(Date.now() / 1000) + S.off;

// ---------- struttura ----------
function costruisci() {
  $('#app').innerHTML = `
  <div class="shell">
    <nav class="nav">
      <div class="brand"><img src="${document.querySelector('link[rel=apple-touch-icon]').href}" alt=""><span>Pompa di calore</span></div>
      ${Object.keys(PAGINE).map(p => `<a href="#/${p}" data-p="${p}">${ICONE[p]}<span>${PAGINE[p]}</span></a>`).join('')}
      <div class="sp"></div>
      <a href="#/changelog" data-p="changelog" class="mini">${ICONE.changelog}<span>Changelog</span></a>
      <form method="post" action="/logout"><button class="esci" type="submit">${ICONE.esci}<span>Esci</span></button></form>
    </nav>
    <main>
      <header class="top">
        <h1 id="titolo"></h1>
        <div class="stato"><span class="dot" id="dot"></span><span id="agg"></span></div>
        <div class="chips" id="chips"></div>
      </header>
      <div class="custom" id="custom" hidden>
        <label>Da<input type="datetime-local" id="c-da"></label>
        <label>A<input type="datetime-local" id="c-a"></label>
        <button id="c-ok" type="button">Applica</button>
      </div>
      <div class="custom" id="indietro" hidden><span id="i-t"></span><button id="c-adesso" type="button">↺ Adesso</button></div>
      <div id="avvisi"></div>
      <section id="pagina"></section>
    </main>
  </div>`;
  $('#chips').addEventListener('click', e => {
    const menu = e.target.closest('[popovertarget]');
    if (menu) {   // il menu sta nel livello sopra la pagina: va messo sotto il suo tasto
      const q = menu.getBoundingClientRect();
      Object.assign($('#esporta').style, {top: `${q.bottom + 6}px`, right: `${document.documentElement.clientWidth - q.right}px`});
      return;
    }
    const {conf, r} = e.target.dataset;
    if (conf) { S.confronto = !S.confronto; ricarica(); }   // non si ricorda: a ogni apertura e' spento
    else if (r) scegliPeriodo(r);
  });
  $('#c-adesso').addEventListener('click', () => { S.fine = null; S.zoom = null; ricarica(); });
  $('#c-ok').addEventListener('click', () => {
    const da = leggiData('#c-da'), a = leggiData('#c-a');
    if (!isFinite(da) || !isFinite(a) || a <= da) { alert('Controlla le date: "A" deve venire dopo "Da".'); return; }
    S.custom = {da: Math.floor(da), a: Math.floor(a)}; S.zoom = null; S.fine = null; ls.set('custom', S.custom); carica();
  });
}

function ricarica() { chips(); carica(); }
function scegliPeriodo(r) {
  if (S.pagina === 'efficienza') { S.rangeEff = r; ls.set('rangeEff', r); ricarica(); return; }
  S.range = r; S.zoom = null; S.fine = null; ls.set('range', r); ricordaFinestra(); chips();
  if (r === 'custom') apriCustom(); else { $('#custom').hidden = true; carica(); }
}

function loc(t) { const d = new Date(t * 1000); d.setMinutes(d.getMinutes() - d.getTimezoneOffset()); return d.toISOString().slice(0, 16); }
const leggiData = sel => new Date($(sel).value).getTime() / 1000;
function apriCustom() {
  const c = S.custom || {da: ora() - 86400, a: ora()};
  $('#c-da').value = loc(c.da); $('#c-a').value = loc(c.a); $('#custom').hidden = false;
  S.custom = c; ls.set('custom', c); carica();
}
const conPeriodo = () => S.pagina === 'dashboard' || S.pagina === 'analisi';
const RANGE_EFF = {'1g': 1, '3g': 3, '7g': 7, '28g': 28};
const PERIODI = {efficienza: Object.entries(RANGE_EFF).map(([r, g]) => [r, g === 1 ? '1 giorno' : `${g} giorni`]),
  altre: [['6h', '6h'], ['24h', '24h'], ['custom', 'Personalizzato']]};
function chips() {
  const el = $('#chips');
  el.hidden = !(conPeriodo() || S.pagina === 'efficienza');
  const eff = S.pagina === 'efficienza';
  const lista = eff ? PERIODI.efficienza : PERIODI.altre;
  const sel = eff ? S.rangeEff : S.range;
  const ind = $('#indietro'), dietro = !!S.fine && S.pagina === 'analisi';   // finestra spostata indietro: riga con l'intervallo e il tasto per tornare in diretta
  ind.hidden = !dietro;
  if (dietro) $('#i-t').innerHTML = `Stai guardando <b>${dm(S.fine - (S.range === '6h' ? 6 : 24) * 3600)} → ${dm(S.fine)}</b>`;
  const confronta = `<button data-conf="1" class="conf-btn ${S.confronto ? 'on' : ''}" aria-pressed="${!!S.confronto}"
    title="Confronta con un periodo della stessa durata subito prima">Confronta</button>`;
  el.innerHTML = lista.map(([r, t]) => `<button data-r="${r}" class="${sel === r ? 'on' : ''}">${t}</button>`).join('') + (eff ? confronta + menuEsporta(RANGE_EFF[S.rangeEff] || 7) : '');
}

function mostraPagina() {
  $('#titolo').textContent = TITOLI[S.pagina];
  document.querySelectorAll('.nav a').forEach(a => a.classList.toggle('on', a.dataset.p === S.pagina));
  S.fine = null; chips(); S.dati = null; S.dpag = null; S.zoom = null;
  const stato = document.querySelector('.stato');
  if (stato) stato.hidden = S.pagina === 'changelog';
  $('#custom').hidden = !(conPeriodo() && S.range === 'custom');
  S.sporco = false; S.mod = {};
  $('#pagina').innerHTML = (VUOTE[S.pagina] || VUOTE.efficienza)();
  if (S.pagina === 'impostazioni') vistaImp();
  if (S.pagina === 'changelog') { clDati = null; vistaChangelog(); }
}

// cosa si vede di ogni pagina prima che arrivino i dati
const inAttesa = (id, testo = 'Carico…') => `<div id="${id}"><div class="card vuoto">${testo}</div></div>`;
const VUOTE = {
  dashboard: () => scheletro(),
  analisi: () => scheletroAnalisi(),
  impostazioni: () => `<div id="imp-tabs"></div>${inAttesa('imp')}<div id="reg" hidden></div>`,
  dispositivi: () => inAttesa('dsp'),
  changelog: () => $('#pagina').innerHTML,
  efficienza: () => inAttesa('eff', 'Calcolo in corso…'),
};

function scheletro() {
  const sc = (id, cls, acc, et, extra, fine = '') => `
  <article class="card acc" style="--acc:var(--${acc})">
    <div class="ch ch-st"><span class="et" id="${id}-et">${et}</span><span class="badge" id="${id}-b"></span></div>
    <div class="val"><div class="n"><span id="${id}-t">—</span><i>${cls}</i></div><div class="spark" id="${id}-sp"></div></div>
    <div class="sub">${extra}</div><div class="nota" id="${id}-n"></div>${fine}
  </article>`;
  return `
  <div class="cards">
    ${sc('r', '°C', 'casa', 'Riscaldamento', '<span>Target <b id="r-tg">—</b></span><span>Ritorno <b id="r-rt">—</b></span><span>ΔT <b id="r-dt">—</b></span>')}
    ${sc('a', '°C', 'acs', 'Acqua calda', '<span>Target <b id="a-tg">—</b></span><span>Modo <b id="a-md">—</b></span>')}
    ${sc('e', '°C', 'est', 'Esterna',
      '<span>Min <b id="e-mn">—</b></span><span>Max <b id="e-mx">—</b></span>',
      '<button type="button" class="mt-bl" id="e-mt" data-meteo hidden aria-label="Dettaglio meteo"></button>')}
    ${sc('w', 'kWh', 'en', 'Energia', '<span id="w-per">Periodo</span><span>Ora <b id="w-pw">—</b></span><span id="w-eur-s" hidden>Costo <b id="w-eur">—</b></span>')}
    ${sc('c', '°C', 'amb', 'Casa · Smarther', '<span>Umidità <b id="c-um">—</b></span><span>Target <b id="c-tg">—</b></span>')}
  </div>
  <article class="card">
    <div class="ch"><h2>Modo di funzionamento</h2><div class="riep" id="tl-riep"></div></div>
    <div class="tlw" id="tlw"><div id="tl"></div><div class="tip" id="tip" hidden></div></div>
    <div class="assi" id="assi"></div>
  </article>
  <div class="grid2">
    <div class="colonna">
      <article class="card"><div class="ch"><h2>Stato del sistema</h2><span id="cmd-lock"></span></div><div class="righe" id="sistema"></div></article>
      <article class="card"><div class="ch"><h2>Compressore e circuito</h2><span class="et" id="prest-et"></span></div><div class="tiles" id="prest"></div>`
      + `<div class="nota-sez" id="prest-rit"></div></article>
    </div>
    <article class="card curva"><div class="ch"><h2>Curva climatica</h2><span class="et" id="curva-zona">Zona 1</span></div><div id="curva"></div></article>
  </div>`;
}

// ---------- aiutanti usati da più pagine ----------
// riga con la barretta di stato a sinistra: prima = colonna dell'ora, az = controlli a destra
const voce = ({cl, titolo, sotto, stato, prima = '', az, attr = ''}) => `<div class="voce ${cl}" ${attr}><i></i>${prima}<div>`
  + `<b>${titolo}</b>${sotto == null ? '' : `<small>${sotto}</small>`}${stato ? `<em>${stato}</em>` : ''}</div>${az == null ? '' : `<div class="az">${az}</div>`}</div>`;
// righe raggruppate per giorno (l'anno solo se non è quello in corso)
function perGiorno(lista, rigaDi, giornoDi) {
  const giorni = new Map(), anno = new Date(ora() * 1000).getFullYear();
  const nome = v => data(v.ts, {weekday: 'long', day: 'numeric', month: 'long', year: new Date(v.ts * 1000).getFullYear() === anno ? undefined : 'numeric'});
  for (const v of lista) { const g = (giornoDi || nome)(v); giorni.set(g, (giorni.get(g) || '') + rigaDi(v)); }
  return [...giorni].map(([g, voci]) => `${g ? `<h3 class="et reg-g">${g}</h3>` : ''}${voci}`).join('');
}
// ---------- Dispositivi ----------
// etichette al cursore, tutte uguali: il «quando», poi le voci [testo, colore del quadratino]
function etichettaHtml([quando, ...voci]) {
  return `<b>${quando}</b>` + voci.map(([t, c]) => `<span>${c ? `<i style="color:${c}">■</i> ` : ''}${t}</span>`).join('');
}
function etichettaSvg(txt, [quando, ...voci]) {
  const pezzo = (testo, attributi) => {
    const ts = document.createElementNS('http://www.w3.org/2000/svg', 'tspan');
    for (const [k, v] of Object.entries(attributi)) ts.setAttribute(k, v);
    ts.textContent = testo; txt.appendChild(ts);
  };
  txt.textContent = '';
  pezzo(quando, {class: 'q'});
  for (const [t, c] of voci) {
    if (c) pezzo('■', {dx: 9, style: `fill:${c}`});
    pezzo(t, {dx: c ? 4 : 9});
  }
}
const dataLunga = t => new Date(t * 1000).toLocaleString('it-IT', {day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit'});
const MESI_IT = ['gennaio', 'febbraio', 'marzo', 'aprile', 'maggio', 'giugno', 'luglio', 'agosto', 'settembre', 'ottobre', 'novembre', 'dicembre'];
// ---------- Efficienza ----------
const euro = v => v == null ? '—' : v.toLocaleString('it-IT', {style: 'currency', currency: 'EUR'});
async function copiaTesto(t) {
  try { if (navigator.clipboard && window.isSecureContext) { await navigator.clipboard.writeText(t); return true; } } catch { /* si prova l'altro metodo */ }
  try {
    const a = document.createElement('textarea'); a.value = t; a.setAttribute('readonly', '');
    a.style.cssText = 'position:fixed;top:0;left:0;opacity:0;font-size:16px'; document.body.appendChild(a);
    a.select(); a.setSelectionRange(0, t.length); const ok = document.execCommand('copy'); a.remove(); return ok;
  } catch { return false; }
}
document.addEventListener('click', async e => {
  const b = e.target.closest && e.target.closest('.copia'); if (!b) return;
  const ok = await copiaTesto(b.dataset.copia); toast(ok ? 'Copiato' : 'Non riesco a copiare', !ok);
});
const idCampo = c => `f-${c.chiave.replace(/\./g, '_')}`;
function toast(t, cattivo) {
  let el = $('#toast'); if (!el) { el = document.createElement('div'); el.id = 'toast'; document.body.appendChild(el); }
  el.textContent = punto(t); el.className = `on${cattivo ? ' bad' : ''}`; clearTimeout(toast.t); toast.t = setTimeout(() => el.className = '', cattivo ? 12000 : 4200);
}
function loginProxyScaduto(r) {   // login del reverse proxy scaduto: la richiesta finisce sulle sue pagine /auth -> ricarico
  if (!r.redirected || !new URL(r.url).pathname.startsWith('/auth')) return false;
  location.reload(); return true;
}
async function leggiJson(url) {         // GET con sessione; se e' scaduta torna al login e ridà null
  const r = await fetch(url, {credentials: 'same-origin', cache: 'no-store'});
  if (loginProxyScaduto(r)) return null;
  if (r.status === 401) { location.href = '/login'; return null; }
  return r;
}
async function inviaPost(url, corpo) {
  const r = await fetch(url, {method: 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/json', 'X-Pdc': '1'}, body: JSON.stringify(corpo)});
  if (loginProxyScaduto(r)) return {};
  if (r.status === 401) { location.href = '/login'; return {}; }
  return r.json();
}
