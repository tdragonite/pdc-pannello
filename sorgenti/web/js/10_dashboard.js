// ---------- disegno ----------
function set(id, t) {
  const e = document.getElementById(id); if (!e) return;
  if (e.textContent !== t) {
    if (e.dataset.v) { e.classList.remove('flash'); void e.offsetWidth; e.classList.add('flash'); }
    e.textContent = t; e.dataset.v = '1';
  }
}
function badge(id, t, cls, tip) { const e = document.getElementById(id); if (e) {
  e.textContent = t || ''; e.className = `badge ${cls || ''}`;
  if (tip) e.title = tip; else e.removeAttribute('title');
  } }
function html(id, h) { const e = document.getElementById(id); if (e && e.dataset.h !== h) { e.innerHTML = h; e.dataset.h = h; } }

function spark(pts, w = 120, h = 40) {
  if (!pts || pts.length < 2) return '';
  const xs = pts.map(p => p[0]), ys = pts.map(p => p[1]);
  const x0 = Math.min(...xs), x1 = Math.max(...xs), y0 = Math.min(...ys), y1 = Math.max(...ys), dy = (y1 - y0) || 1;
  const P = pts.map(p => `${(((p[0] - x0) / ((x1 - x0) || 1)) * w).toFixed(1)},${(h - 4 - ((p[1] - y0) / dy) * (h - 8)).toFixed(1)}`);
  return `<svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="none"><path d="M${P[0]} L${P.slice(1).join(' L')} L${w},${h} L0,${h}Z" fill="currentColor" fill-opacity=".14"/>
    <path d="M${P[0]} L${P.slice(1).join(' L')}" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke"/></svg>`;
}

function periodo(d) {
  if (S.range === 'custom') return `${dm(d.da)} → ${dm(d.a)}`;
  return S.range === '6h' ? 'ultime 6 ore' : 'ultime 24 ore';
}

const DISEGNI = {analisi: d => disegnaAnalisi(d), efficienza: d => disegnaEfficienza(d), impostazioni: d => disegnaImpostazioni(d), dispositivi: d => disegnaDispositivi(d)};
function disegna() {
  const d = S.dati; if (!d || S.dpag !== S.pagina) return;
  statoDati(); avvisi();
  (DISEGNI[S.pagina] || disegnaDashboard)(d);
}
function disegnaDashboard(d) {
  cardRiscaldamento(d.riscaldamento);
  cardAcqua(d.acs);
  cardEsterna(d);
  cardEnergia(d);
  cardCasa(d);
  timeline(d.modi, d.da, d.a);
  sistema(d);
  prestazioni(d);
  curva(d.curva);
}

// stato -> [scritta del badge, classe, spiegazione al passaggio]
const STATI_RISC = {
  attivo: ['In funzione', 'acceso', 'Il compressore è in funzione per i termosifoni/pavimento'],
  riposo: ['Standby', 'riposo', 'Pompa accesa ma compressore fermo: la casa non chiede calore'],
  spento: ['Spento', 'spento', 'La pompa di calore è spenta'],
  sbrinamento: ['Sbrinamento', 'warn', "Sta sciogliendo il ghiaccio dall'unità esterna"],
};
const STATI_ACS = {
  attivo: ['In riscaldamento', 'acceso', 'Il compressore sta scaldando il bollitore'],
  standby: ['Standby', 'riposo', 'Acqua calda attiva ma non sta scaldando: è già alla temperatura impostata'],
  spento: ['Spento', 'spento', 'La produzione di acqua calda è spenta'],
};
function cardRiscaldamento(r) {
  set('r-t', num(r.temp)); set('r-tg', gr(r.target)); set('r-rt', gr(r.ritorno)); set('r-dt', gr(r.delta));
  badge('r-b', ...(STATI_RISC[r.stato] || []));
  html('r-sp', spark(r.spark));
}
function cardAcqua(a) {
  set('a-t', num(a.temp)); set('a-tg', gr(a.target)); set('a-md', a.modo || '—');
  badge('a-b', ...(STATI_ACS[a.stato] || []));
  html('a-sp', spark(a.spark));
}
// sotto la temperatura esterna: l'avviso, quando c'è, prende il posto dell'umidità
function notaEsterna(e, adesso) {
  if (e.ts && adesso - e.ts > 7200) return avviso(`Dato delle ${hhmm(e.ts)} (PdC ferma)`, 'warn');
  if (e.umidita == null) return '';
  return `<span class="um-n" title="Umidità dell'aria esterna (stazione meteo vicina)">Umidità <b>${num(e.umidita, 0)}%</b></span>`;
}
function cardEsterna({esterna: e, ora: adesso, meteo}) {
  set('e-t', num(e.temp)); set('e-mn', gr(e.min)); set('e-mx', gr(e.max)); html('e-sp', spark(e.spark)); meteoRiga(meteo);
  badge('e-b', 'Temperatura', 'tema', "Temperatura dell'aria esterna");
  html('e-n', notaEsterna(e, adesso));
}
function cardEnergia(d) {
  const w = d.energia;
  set('w-t', num(w.kwh, w.kwh != null && w.kwh < 10 ? 2 : 1)); set('w-per', periodo(d)); set('w-pw', w.potenza_w == null ? '—' : `${num(w.potenza_w, 0)} W`);
  costo(w);
  badge('w-b', 'Consumo', 'tema', 'Energia elettrica consumata dalla pompa nel periodo scelto');
  html('w-sp', spark(w.spark));
}
function costo(w) {
  const eu = document.getElementById('w-eur-s'); if (!eu) return;
  eu.hidden = !(w.prezzo_kwh > 0 && w.kwh != null);
  set('w-eur', w.kwh != null ? euro(w.kwh * w.prezzo_kwh) : '—');
  const d = w.dettaglio;
  eu.title = d ? `Riscaldamento ${euro(d.casa)} · Acqua calda ${euro(d.acs)} · Sbrinamento ${euro(d.sbr)} · Standby ${euro(d.riposo)}` : '';
}
function notaCasa(c, adesso) {
  if (c.temp == null) return avviso('Smarther non collegato', 'bad');
  if (c.ts && adesso - c.ts > 900) return avviso(`Ultimo dato delle ${hhmm(c.ts)}`, 'warn');
  if (c.vent) return ventBox(c.vent);
  return c.riparte ? `<span class="ora-n"><i class="ck"></i><span class="badge on">Riparte intorno alle ${hhmm(c.riparte)}</span></span>` : '';
}
function badgeCasa(c) {
  if (c.temp == null) return ['', 'riposo'];
  return c.richiesta ? ['Richiesta calore', 'caldo', 'Lo Smarther sta chiedendo di scaldare la casa']
    : ['Nessuna richiesta', 'riposo', 'Lo Smarther non chiede calore: casa a temperatura o fuori fascia oraria'];
}
function cardCasa(d) {
  const c = d.casa, soglie = c.soglie_umidita, um = $('#c-um');
  set('c-t', num(c.temp)); set('c-um', c.umidita == null ? '—' : `${num(c.umidita, 0)}%`); set('c-tg', gr(c.target));
  if (um) um.className = c.umidita == null ? '' : c.umidita > soglie[1] ? 'um-rosso' : c.umidita > soglie[0] ? 'um-giallo' : '';
  logoTitolo(d);
  badge('c-b', ...badgeCasa(c));
  html('c-sp', spark(c.spark));
  html('c-n', notaCasa(c, d.ora));
}

function timeline(m, da, a) {
  const W = 1000, H = 46, span = Math.max(1, a - da);
  const rects = [...m.segmenti].sort((x, y) => (x[2] === 'sbr') - (y[2] === 'sbr')).map(([s0, s1, mo]) =>   // sbrinamenti disegnati per ultimi: uno breve non viene coperto
    `<rect x="${((s0 - da) / span * W).toFixed(2)}" width="${Math.max(1.5, (s1 - s0) / span * W).toFixed(2)}" height="${H}" fill="${COL[mo]}"/>`).join('');
  html('tl', `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none"><defs><pattern id="tratti" width="12" height="12" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">`
    + `<rect width="12" height="12" fill="#211d19"/><rect width="5" height="12" fill="#3a332b"/></pattern></defs>${rects}</svg>`);
  const f = span > 36 * 3600 ? dm : hhmm;
  html('assi', [0, 1, 2, 3, 4, 5].map(i => `<span>${f(da + span * i / 5)}</span>`).join(''));
  const mi = m.minuti;
  // legenda e totali in una riga sola; «Sbrinamento» e «Nessun dato» solo se compaiono nella barra
  const pres = new Set(m.segmenti.map(s => s[2]));
  const chiavi = ['casa', 'acs', 'sbr', 'riposo', 'nodati'].filter(k => k === 'riposo' || (k === 'nodati' ? pres.has(k) : mi[k]));
  const nome = chiavi.length < 4 ? nomeIntero : nomeModo;   // fino a tre voci i nomi interi stanno su una fila anche su iPhone
  html('tl-riep', chiavi.map(k => `<span><i style="background:${k === 'nodati' ? '#26211d' : COL[k]}"></i>${nome(k)}${k === 'nodati' ? '' : ` <b>${durata(mi[k] || 0)}</b>`}</span>`).join(''));
  const w = $('#tlw');
  w._m = {m, da, span};
}

// «puoi chiudere» dopo una finestra aperta
const VENT_COL = {corso: 'on', chiudi: 'acceso'};      // colori dei badge esistenti: tinta come la ripartenza = in corso, verde pieno = puoi chiudere
function ventBox(v) {
  const ic = `<svg viewBox="-8 -6.5 16 13" width="16" height="13" fill="none" stroke="#fff" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">`
    + `<path d="${FIN_PATH}"/></svg>`;
  const t = v.s === 'chiudi' ? 'Puoi chiudere' : 'Finestre aperte';      // senza la percentuale: c'e' gia' sopra, nella card
  const tip = v.s === 'chiudi' ? `L'umidità in casa (−${v.calo} punti da quando hai aperto) ormai scende molto più piano di prima: `
    + `stare aperti serve a poco.` : `Umidità in casa ${num(v.um, 0)}%, −${v.calo} punti da quando hai aperto: sta ancora scendendo.`;
  return `<span class="ora-n" title="${tip}">${ic}<span class="badge ${VENT_COL[v.s]}">${t}</span></span>`;
}

// centra il tooltip su x senza farlo uscire da un riquadro largo «larg» (serve la larghezza vera, quindi va reso visibile prima)
function centraTip(tip, x, larg) { const mezzo = tip.offsetWidth / 2 + 2; tip.style.left = `${Math.max(mezzo, Math.min(larg - mezzo, x))}px`; }
// l'etichetta della barra dei modi non copre la legenda: va nel vuoto tra titolo e legenda, se non ci sta sotto la barra
function piazzaTipModi(tip, w, x) {
  const r = w.getBoundingClientRect(), testa = w.closest('.card').querySelector('.ch');
  const titolo = testa.querySelector('h2').getBoundingClientRect(), leg = testa.querySelector('.riep').getBoundingClientRect();
  const da = titolo.right - r.left + 8, a = (leg.top < titolo.bottom ? leg.left : r.right) - r.left - 8;
  const sopra = tip.offsetWidth <= a - da, mezzo = tip.offsetWidth / 2;
  tip.style.top = sopra ? `${titolo.top + titolo.height / 2 - r.top + tip.offsetHeight / 2}px` : `${r.height + 2}px`;
  tip.style.transform = sopra ? '' : 'translate(-50%,0)';
  if (sopra) tip.style.left = `${Math.max(da + mezzo, Math.min(a - mezzo, x))}px`;
  else centraTip(tip, x, r.width);
}
function tooltipTimeline(e) {
  const w = $('#tlw'); if (!w || !w._m) return;
  const {m, da, span} = w._m, r = w.getBoundingClientRect();
  const f = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width)), t = da + f * span;
  const i = m.segmenti.findIndex(x => t >= x[0] && t <= x[1]); if (i < 0) return;
  const s = m.segmenti[i], re = (m.reali || [])[i] || [s[0], s[1]], tip = $('#tip');   // orario e durata veri: il primo e l'ultimo tratto possono iniziare prima / finire dopo la finestra
  const g = (m.gruppi || [])[i];   // riscaldamento ripreso dopo l'acqua calda (compressore mai fermo): le info sono quelle totali, col primo tratto
  if (s[2] === 'nodati') { tip.hidden = true; return; }
  const [dalle, alle, minuti] = g || [re[0], re[1], Math.round((re[1] - re[0]) / 60)];
  tip.innerHTML = etichettaHtml([`${hhmm(dalle)}–${hhmm(alle)}`, [durata(minuti), s[2] === 'riposo' ? 'var(--mut)' : COL[s[2]]]]);
  tip.hidden = false;
  piazzaTipModi(tip, w, f * r.width);
}

function riga(k, v) { return `<div class="riga"><span>${k}</span><b>${v}</b></div>`; }
const tile = (et, val, dopo = '', cl = '', clVal = '') => `<div class="tile${cl && ` ${cl}`}"><small>${et}</small><b${clVal ? ` class="${clVal}"` : ''}>${val}</b>${dopo}</div>`;
function tileHtml(et, val, sub, cf) { return tile(et, val, (sub ? `<small>${sub}</small>` : '') + (cf || '')); }
const pallino = (cls, t) => `<span class="pill ${cls}">${t}</span>`;
// fila che scorre di lato: sfumatura e freccetta dove c'è altro da vedere
const scorrevole = html => `<div class="scorri-w"><div class="scorri">${html}</div></div>`;
function segnaScorri(el) {
  if (!el) return;
  el.parentElement.classList.toggle('sx', el.scrollLeft > 1);
  el.parentElement.classList.toggle('dx', el.scrollLeft + el.clientWidth < el.scrollWidth - 1);
}
document.addEventListener('scroll', e => { const t = e.target; if (t.classList && t.classList.contains('scorri')) segnaScorri(t); }, true);
window.addEventListener('resize', () => document.querySelectorAll('.scorri').forEach(segnaScorri));
// voci: [[sotto-pagina, nome]]; la prima è la predefinita (sotto-pagina vuota)
const subTabs = (base, voci, cur, cls = '') => `<nav class="sub-tabs${cls && ` ${cls}`}" aria-label="Sezioni">${
  voci.map(([k, t]) => `<a href="#/${base}${k ? `/${k}` : ''}" class="${k === cur ? 'on' : ''}">${t}</a>`).join('')}</nav>`;
// lucchetto delle modifiche: resta aperto 30 s dall'ULTIMA azione (ogni azione lo riarma)
function lucchetto(allaScadenza) {
  let fino = 0, timer;
  const l = {
    aperto: () => Date.now() < fino,
    arma() { clearTimeout(timer); fino = Date.now() + 30000; timer = setTimeout(() => { fino = 0; allaScadenza(); }, 30200); },
    alterna() { if (l.aperto()) { clearTimeout(timer); fino = 0; } else l.arma(); return l.aperto(); },
  };
  return l;
}
// pannellino sospeso: largo al massimo «largo», centrato sotto r; l'altezza la decide «alto»
function posaPannello(p, r, largo, alto) {
  const w = Math.min(largo, window.innerWidth - 20); p.style.width = `${w}px`;
  p.style.left = `${Math.max(10, Math.min(window.innerWidth - w - 10, r.left + r.width / 2 - w / 2))}px`;
  p.style.top = `${alto(p.offsetHeight)}px`;
}
const online = b => pallino(b == null ? 'no' : b ? 'si' : 'off', b == null ? '—' : b ? 'Online' : 'Offline');
const sino = b => pallino(b ? 'si' : 'off', b ? 'Acceso' : 'Spento');
// ---- comandi: accendi/spegni (sbloccabili per 30 secondi) ----
const lockCmd = lucchetto(() => ridisegnaComandi());
function statoCmd(cosa, s) {
  const reale = cosa === 'riscaldamento' ? s.riscaldamento_acceso : cosa === 'acqua' ? s.pdc_accesa
    : (s.smarther_modo ? !(['off', 'hg'].includes(s.smarther_modo) || s.smarther_modo_casa === 'hg') : null);
  const o = S.opt[cosa];
  if (o) { if (reale === o.v || Date.now() > o.fino) delete S.opt[cosa]; else return o.v; }
  return reale;
}
function interruttore(cosa, nome, acceso, libero) {
  const muto = cosa !== 'smarther' && !S.dati.fonte.comanda;   // lo Smarther si comanda sempre; la pompa solo se la fonte dei dati sa scrivere
  const titolo = muto ? `title="Con ${esc(S.dati.fonte.nome)} la pompa non si comanda"` : '';
  return `<label class="sw ${libero && !muto ? '' : 'bloccato'}" ${titolo}>`
    + `<input type="checkbox" data-cmd="${cosa}" aria-label="${nome}" ${acceso ? 'checked' : ''} ${libero && !muto ? '' : 'disabled'}><span></span></label>`;
}
function rigaCmd(cosa, nome, s) {
  const v = statoCmd(cosa, s);
  if (v == null) return riga(nome, '<span class="mut">—</span>');
  const occupato = !!S.occ[cosa];
  const modo = s.smarther_modo_casa === 'hg' ? 'hg' : s.smarther_modo;
  const nota = cosa === 'smarther' && modo ? ` <small class="mut">· ${esc(S.dati.fonte.modi_smarther[modo] || modo)}</small>` : '';
  return `<div class="riga"><span>${nome}${nota}</span><b class="cmd">${occupato ? pallino('warn', 'Attendi…') : sino(v)}${interruttore(cosa, nome, v, lockCmd.aperto() && !occupato)}</b></div>`;
}
function ridisegnaComandi() { if (S.dati && S.pagina === 'dashboard' && S.dati.sistema) sistema(S.dati); }
document.addEventListener('click', e => {
  if (!(e.target.closest && e.target.closest('#b-lock'))) return;
  lockCmd.alterna();
  ridisegnaComandi();
});
document.addEventListener('change', async e => {
  const i = e.target.closest && e.target.closest('input[data-cmd]'); if (!i) return;
  const cosa = i.dataset.cmd, acceso = i.checked, nome = S.dati.fonte.comandi[cosa];
  if (!acceso && !window.confirm(`Spegnere: ${nome}?`)) { i.checked = true; lockCmd.arma(); ridisegnaComandi(); return; }
  lockCmd.arma();
  S.occ[cosa] = true; S.opt[cosa] = {v: acceso, fino: Date.now() + 120000};
  ridisegnaComandi();  // badge giallo "Attendi…" finche' il comando non e' finito
  try {
    const r = await inviaPost('/api/controlli', {cosa, acceso});
    if (r.ok) toast(`${nome}: comando inviato`);
    else { delete S.opt[cosa]; toast(r.errore || 'Comando non riuscito', true); }
  } catch { delete S.opt[cosa]; toast('Comando non riuscito: il pannello non risponde', true); }
  delete S.occ[cosa];
  lockCmd.arma(); ridisegnaComandi();
});

function sistema(d) {
  const s = d.sistema, sbl = lockCmd.aperto();
  html('cmd-lock', `<button type="button" class="sec piccolo ${sbl ? 'sbloccato' : ''}" id="b-lock">${sbl ? 'Comandi sbloccati · Blocca' : 'Sblocca comandi'}</button>`);
  html('sistema', [
    ...Object.entries(S.dati.fonte.comandi).map(([k, n]) => rigaCmd(k, n, s)),
    riga('Modo acqua calda', esc(d.acs.modo || '—')),
    riga('Valvola deviatrice', s.valvola === 'room' ? 'Verso il riscaldamento' : s.valvola ? 'Verso il bollitore' : '—'),
    riga('Sbrinamento', s.sbrinamento ? pallino('warn', 'In corso') : 'No'),
    riga(`Collegamento ${esc(S.dati.fonte.nome)}`, online(s.salute === 'online' ? true : s.salute ? false : null)),
    riga('Collegamento Smarther', online(s.smarther === 'si' ? true : s.smarther ? false : null)),
  ].join(''));
}

// [frase accanto al bollino, avviso sotto i riquadri]
function notaRefresh(f) {
  if (!f || !f.attivo) return ['', ''];
  if (f.stato === 'permesso') return ['', boxAvviso('Refresh fermo', esc(f.messaggio || 'manca il permesso di comando'))];
  if (f.stato === 'errore') return ['', boxAvviso('Refresh in pausa', esc(f.messaggio || 'errore'))];
  return [f.stato === 'attivo' ? `Refresh ogni <b>${f.ogni} s</b>` : 'Refresh pronto', ''];
}
function etaDato(minuti, attivo) {
  if (minuti == null || (!attivo && minuti <= 20)) return '';
  if (minuti < 2) return 'dato aggiornato';
  return `dato di ${minuti < 90 ? `${minuti} min` : `${Math.round(minuti / 60)} ore`} fa`;
}
// riga sopra i riquadri: bollino e frase; lascia aperto .fermo-w
const testata = ([stato, cls], frase, sotto = '') => `<div class="fermo-w"><div class="fermo-t"><span class="badge ${cls}">${stato}</span>${frase ? `<span class="fermo-q">${frase}</span>` : ''}</div>${sotto}</div>`;
// compressore fermo: invece di una fila di zeri, una riga sull'ultimo ciclo
function ultimoCiclo(u, adesso) {
  const fermo = (frase, sotto) => testata(STATI_RISC.riposo, frase, sotto);
  if (!u) return fermo('Nessun ciclo negli ultimi 3 giorni');
  const usi = (u.modo || 'casa').split('+'), testo = (et, v) => tile(et, v, '', '', 't-txt');
  const per = usi.map((x, k) => (k ? nomeIntero(x).toLowerCase() : nomeIntero(x))).join(' + ');
  const giorno = stessoGiorno(u.inizio, adesso) ? '' : ` il ${giornoMese(u.inizio)}`;
  const tessere = testo('Per', per) + testo('Durata', durata(Math.max(1, Math.round((u.fine - u.inizio) / 60))).replace(/ (.+)/, ' <i>$1</i>'))
    + (u.kwh != null ? testo('Energia', `${num(u.kwh, 1)} <i>kWh</i>`) : '');
  return fermo(`Ultimo ciclo${giorno} dalle <b>${hhmm(u.inizio)}</b> alle <b>${hhmm(u.fine)}</b>`, `<div class="fermo-g${usi.length > 1 ? ' due' : ''}">${tessere}</div>`);
}
function prestazioni(d) {
  const p = d.prestazioni, vecchio = !d.prestazioni_ts || d.ora - d.prestazioni_ts > 900;
  const attivo = (p.freq_compressore || 0) > 0;
  const rt = document.getElementById('prest-rit'), eta = document.getElementById('prest-et');
  const m = d.prestazioni_ts ? Math.round((d.ora - d.prestazioni_ts) / 60) : null;
  if (eta) {
    eta.textContent = etaDato(m, attivo);
    eta.className = `et${m != null && m > 20 ? ' vecchio-et' : ''}`;
  }
  if (!attivo) {
    html('prest', ultimoCiclo(d.ultimo_ciclo, d.ora));
    if (rt) rt.textContent = '';
    return;
  }
  const [frase, nota] = notaRefresh(d.refresh);
  if (rt) rt.innerHTML = nota;
  const t = (et, v, u, dec = 0) => tile(et, `${v == null ? '—' : num(v, dec)} <i>${u}</i>`, '', vecchio ? 'vecchio' : '');
  html('prest', testata(STATI_RISC.attivo, frase) + t('Compressore', p.freq_compressore, 'Hz') + t('Pompa', p.vel_pompa, '%') + t('Portata', p.portata, 'L/min', 1) +
    (p.scarico == null ? '' : t('Gas di scarico', p.scarico, '°C')) + tile('Potenza', `${d.energia.potenza_w == null ? '—' : num(d.energia.potenza_w, 0)} <i>W</i>`));
}

function nice(a, b, step) { const o = []; for (let v = Math.ceil(a / step) * step; v <= b + 1e-9; v += step) o.push(v); return o; }
function grigliaCurva({X, Y, x0, x1, y0, y1, W, H, L, R, T, B}) {
  const linea = (xa, xb, ya, yb) => `<line x1="${xa}" x2="${xb}" y1="${ya}" y2="${yb}" stroke="rgba(255,255,255,.06)"/>`;
  const ascisse = nice(x0, x1, 5).map(v => `${linea(X(v), X(v), T, H - B)}<text class="ass" x="${X(v)}" y="${H - B + 16}" text-anchor="${X(v) > W - 12 ? 'end' : 'middle'}">${v}°</text>`);   // l'ultimo numero finisce sul bordo, non sporge
  const ordinate = nice(y0, y1, 10).map(v => `${linea(L, W - R, Y(v), Y(v))}<text class="ass" x="${L - 8}" y="${Y(v) + 4}" text-anchor="end">${v}°</text>`);
  return ascisse.join('') + ordinate.join('');
}
function segnoAdesso({esterna, mandata}, {X, Y, x0, x1, W, H, T, B}) {
  if (esterna == null || mandata == null) return '';
  const x = X(Math.max(x0, Math.min(x1, esterna))), y = Y(mandata), aDestra = x > W - 70;
  return `<line x1="${x}" x2="${x}" y1="${T}" y2="${H - B}" stroke="#fff" stroke-opacity=".35" stroke-dasharray="3 4"/>
    <circle cx="${x}" cy="${y}" r="6" fill="#12100e" stroke="#fff" stroke-width="2"/>
    <text x="${x}" y="${T + 11}" text-anchor="${aDestra ? 'end' : 'start'}" dx="${aDestra ? -6 : 6}" fill="#fff">Ora</text>`;
}
// le tre schede sotto il grafico: i due estremi della curva e il punto di adesso
function schedeCurva(c) {
  const gradi = (v, d) => `${num(v, d)}°C`;
  const scheda = (cls, et, grande, testo) => `<div class="bx tn c-${cls}"><small class="eti">${et}</small><p><b>${grande}</b><span>${testo}</span></p></div>`;
  const estremo = (cls, et, p) => scheda(cls, et, gradi(p.mandata, 0), `mandata a <strong>${gradi(p.esterna, 0)}</strong> esterni`);
  const adesso = c.ora.esterna == null ? '' : scheda('casa', 'Adesso', gradi(c.ora.mandata),
    `${c.ora.vera ? 'obiettivo della pompa con' : 'mandata prevista a'} <strong>${gradi(c.ora.esterna)}</strong> esterni`);
  return `<div class="box2">${estremo('acs', 'Freddo', c.basso)}${estremo('est', 'Mite', c.alto)}${adesso}</div>`;
}
function nomeZona(c) {
  const zn = $('#curva-zona'); if (!zn) return;
  zn.textContent = c.zona === 2 ? 'Zona 2' : 'Zona 1 · pavimento';
  zn.title = c.zona_fonte ? `Zona dedotta da: ${c.zona_fonte}` : '';
}
function curva(c) {
  if (!c) { html('curva', '<div class="vuoto">Le impostazioni della curva non sono ancora state lette dalla PdC.</div>'); return; }
  nomeZona(c);
  const W = Math.min(480, $('#curva').clientWidth || 480), H = Math.round(W * .625), L = 46, R = 0, T = 16, B = 44;   // R = 0: la fine del grafico sta sul bordo dei riquadri sotto (l'ultimo numero dell'asse finisce sul bordo)
  const A = c.basso, Z = c.alto;
  const xs = [A.esterna - 3, Z.esterna + 3, ...c.punti.map(p => p[0])];
  const ys = [Z.mandata - 4, A.mandata + 6, ...c.punti.map(p => p[1])];
  const x0 = Math.floor(Math.min(...xs) / 5) * 5, x1 = Math.ceil(Math.max(...xs) / 5) * 5;
  const y0 = Math.floor(Math.min(...ys) / 10) * 10, y1 = Math.ceil(Math.max(...ys) / 10) * 10;
  const X = v => L + (v - x0) / (x1 - x0) * (W - L - R), Y = v => T + (1 - (v - y0) / (y1 - y0)) * (H - T - B);
  const scala = {X, Y, x0, x1, y0, y1, W, H, L, R, T, B};
  const punti = c.punti.map((p, i) => `<circle data-pc="${i}" cx="${X(p[0]).toFixed(1)}" cy="${Y(p[1]).toFixed(1)}" r="2.6" fill="${COL.casa}" fill-opacity=".38"/>`).join('');
  const piatto = (da, a, p, col) => `<path d="M${X(da)},${Y(p.mandata)} L${X(a)},${Y(p.mandata)}" stroke="${col}" stroke-opacity=".5" stroke-width="2.4" stroke-dasharray="5 5" fill="none"/>`;
  const estremo = (p, col) => `<circle cx="${X(p.esterna)}" cy="${Y(p.mandata)}" r="6" fill="${col}" stroke="#12100e" stroke-width="2"/>`
    + `<text x="${X(p.esterna)}" y="${Y(p.mandata) - 12}" text-anchor="middle" fill="#efe8df" class="cv-lab">${num(p.mandata, 0)}°C</text>`;
  html('curva', `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Curva climatica">${grigliaCurva(scala)}${punti}
    ${piatto(x0, A.esterna, A, COL.acs)}
    ${piatto(Z.esterna, x1, Z, COLS.est)}
    <path d="M${X(A.esterna)},${Y(A.mandata)} L${X(Z.esterna)},${Y(Z.mandata)}" stroke="url(#gc)" stroke-width="3.2" fill="none" stroke-linecap="round"/>
    <defs><linearGradient id="gc" x1="0" x2="1"><stop offset="0" stop-color="${COL.acs}"/><stop offset="1" stop-color="${COLS.est}"/></linearGradient></defs>
    ${segnoAdesso(c.ora, scala)}${estremo(A, COL.acs)}${estremo(Z, COLS.est)}
    <text x="${(L + W - R) / 2}" y="${H - 6}" text-anchor="middle">Temperatura esterna (°C)</text>
    <text transform="translate(10.5 ${(T + H - B) / 2}) rotate(-90)" text-anchor="middle">Mandata (°C)</text>
</svg><div class="tip" id="tipc" hidden></div>
    ${schedeCurva(c)}
    <ul class="nota-cv zone">
      <li><i class="lg"></i>Curva impostata</li>
      <li><i class="pt"></i>Mandata misurata</li>
    </ul>`);
  const cw = $('#curva'); if (cw) cw._cv = {W, X, Y, pts: c.punti, lungo: !!c.lungo, sel: null};
}

// Tooltip dei puntini della curva: ora (o giorno e ora se il periodo supera le 24 ore) e valori del puntino più vicino
function sceltaCurva(m, c) {
  if (m.sel && m.sel !== c) { m.sel.setAttribute('r', '2.6'); m.sel.setAttribute('fill-opacity', '.38'); }
  m.sel = c;
  if (c) { c.setAttribute('r', '4.2'); c.setAttribute('fill-opacity', '1'); }
}
function togliTipCurva() {
  const w = $('#curva'), t = $('#tipc'); if (t) t.hidden = true;
  if (w && w._cv) sceltaCurva(w._cv, null);
}
function tooltipCurva(e) {
  const w = $('#curva'), svg = w && w.querySelector('svg'), tip = $('#tipc'); if (!w || !w._cv || !svg || !tip) return;
  const m = w._cv, r = svg.getBoundingClientRect(), k = r.width / m.W;
  let best = -1, bd = 18 * 18;   // raggio di 18 px: comodo anche col dito
  m.pts.forEach((p, i) => { const dx = r.left + m.X(p[0]) * k - e.clientX, dy = r.top + m.Y(p[1]) * k - e.clientY, d = dx * dx + dy * dy; if (d < bd) { bd = d; best = i; } });
  if (best < 0) { togliTipCurva(); return; }
  const p = m.pts[best];
  sceltaCurva(m, svg.querySelector(`[data-pc="${best}"]`));
  const quando = m.lungo ? `${giornoMese(p[2])} ${hhmm(p[2])}` : hhmm(p[2]);
  tip.innerHTML = etichettaHtml([quando, [`fuori ${num(p[0])} °C`], [`mandata ${num(p[1])} °C`]]);
  tip.hidden = false;
  const wr = w.getBoundingClientRect(), x = r.left + m.X(p[0]) * k - wr.left, y = r.top + m.Y(p[1]) * k - wr.top;
  centraTip(tip, x, wr.width);
  tip.style.top = `${y < 56 ? y + 14 : y - 8}px`;           // vicino al bordo alto compare sotto il puntino
  tip.style.transform = y < 56 ? 'translate(-50%,0)' : '';
}

// i titoli brevi degli avvisi arrivano dal server
function avvisi() {
  html('avvisi', (S.dati.eventi || []).map(e => {
    const t = S.dati.fonte.avvisi[e.codice];   // senza titolo noto, il testo intero fa da titolo
    return `<div class="av2 ${e.livello === 'errore' ? '' : 'warn'}"><i>!</i><div class="t"><b>${esc(t || e.testo)}</b>${t ? `<small>${esc(e.testo)}</small>` : ''}</div>`
      + `<small class="o">dalle ${hhmm(e.ts)}</small></div>`;
  }).join(''));
}

function statoDati() {
  const d = S.dati; if (!d) return;
  const et = ora() - (d.ultimo_ok || 0);
  let cls = 'ok', t = d.ultimo_ok ? `Aggiornato ${hhmm(d.ultimo_ok)}` : 'In attesa dei primi dati';
  if ((d.eventi || []).some(e => e.livello === 'errore')) cls = 'bad';
  else if (!d.ultimo_ok || et > Math.max(240, d.intervallo * 3) || !S.sse) cls = 'warn';
  if (!S.sse) t += ' · tempo reale non collegato';
  if (d.demo) t = `DEMO · ${t}`;
  $('#dot').className = `dot ${cls}`; $('#agg').textContent = t;
}

