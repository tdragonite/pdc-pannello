// ---------- grafici (Analisi) ----------
const COLS = {casa: COL.casa, acs: COL.acs, sbr: COL.sbr, fin: '#6cbf6c', est: '#2f9e74', en: '#c99321', amb: '#ad7cc4', ritorno: '#d9a0d9', umid: '#5fb0bd'};
// i target sono un riferimento, non una misura: tratteggiati in crema, uguali in tutti i grafici
const coloreLinea = l => l.tratti ? 'var(--txt)' : COLS[l.col];
const tz = () => -new Date().getTimezoneOffset() * 60;

function scalaNice(lo, hi, nmax = 4) {
  if (!isFinite(lo) || !isFinite(hi)) return {lo: 0, hi: 1, tick: [0, 1]};
  if (hi - lo < 1e-9) { lo -= 1; hi += 1; }
  const pad = (hi - lo) * 0.08; lo -= pad; hi += pad;
  const grezzo = (hi - lo) / nmax, mag = 10**Math.floor(Math.log10(grezzo));
  const passo = [1, 2, 2.5, 5, 10].map(f => f * mag).find(s => s >= grezzo) || 10 * mag;
  const tick = []; for (let v = Math.ceil(lo / passo) * passo; v <= hi + 1e-9; v += passo) tick.push(+v.toFixed(6));
  return {lo, hi, tick, passo};
}
function tickTempo(da, a, max) {
  const passi = [600, 1800, 3600, 7200, 10800, 21600, 43200, 86400, 172800, 604800];
  const step = passi.find(s => (a - da) / s <= max) || 604800, off = tz(), out = [];
  for (let t = Math.ceil((da + off) / step) * step - off; t <= a; t += step) out.push(t);
  return {step, tick: out};
}
function etTempo(t, step) {
  if (step >= 86400) return giornoMese(t);
  const h = hhmm(t);
  return h === '00:00' ? giornoMese(t) : h;
}
function percorso(punti, X, Y, buco) {
  let s = '', prec = null;
  for (const [t, v] of punti) {
    s += `${(prec === null || t - prec > buco ? 'M' : 'L') + X(t).toFixed(1)} ${Y(v).toFixed(1)} `;
    prec = t;
  }
  return s;
}
// rettangolo dal tempo t0 al t1 dentro l'area [da, a] del grafico
function rettTempo([t0, t1], da, a, X, {y, h, extra, min = 1}) {
  const x0 = X(Math.max(t0, da)), x1 = X(Math.min(t1, a));
  return `<rect x="${x0.toFixed(1)}" y="${y}" width="${Math.max(min, x1 - x0).toFixed(1)}" height="${h}" ${extra}/>`;
}
const lineaVerticale = (x, y0, h, cls = 'bordo-vuoto fin') => `<line x1="${x.toFixed(1)}" x2="${x.toFixed(1)}" y1="${y0}" y2="${y0 + h}" class="${cls}"/>`;
function fasce(modi, da, a, X, y0, h) {
  return (modi || []).filter(s => s[2] === 'casa' || s[2] === 'acs').map(s => rettTempo(s, da, a, X, {y: y0, h, extra: `fill="${COLS[s[2]]}" opacity=".10"`})).join('');
}
function fasceRichiesta(r, da, a, X, y0, h, op = .13) {
  const iv = [];     // intervalli di richiesta; i campioni consecutivi si fondono in un blocco solo
  r.forEach(([t0, v], i) => {
    if (v < 0.5) return;
    const t1 = i + 1 < r.length ? Math.min(r[i + 1][0], t0 + 900) : t0 + 300, ult = iv[iv.length - 1];
    if (ult && t0 <= ult[1] + 1) ult[1] = Math.max(ult[1], t1); else iv.push([t0, t1]);
  });
  const extra = `fill="${COLS.casa}" opacity="${op}"${op > .5 ? ' rx="2"' : ''}`;
  return iv.map(x => rettTempo(x, da, a, X, {y: y0, h, extra, min: 1.5})).join('');
}

// finestre aperte: fascia dietro le linee (come le altre fasce) e iconcina in alto per toccarla; indice = posizione in d.finestre
function fasceFinestre(fin, da, a, X, y0, h) {
  return fin.filter(f => f.a > da && f.da < a).map(f => {      // confermata: piena; da confermare: tenue con i bordi tratteggiati
    const ok = f.stato === 'si';
    const bordi = ok ? '' : [f.da, f.a].filter(t => t > da + 1 && t < a - 1).map(t => lineaVerticale(X(t), y0, h)).join('');
    return rettTempo([f.da, f.a], da, a, X, {y: y0, h, extra: `fill="${COLS.fin}" opacity="${ok ? .2 : .08}"`, min: 2}) + bordi;
  }).join('');
}
// scelta a mano di una finestra: due clic sul grafico della temperatura ambiente (S.finScegli: 0 spento, 1 aspetta l'inizio, 2 aspetta la fine)
function finSelSvg(sel, da, a, X, y0, h) {
  if (!sel) return '';
  return rettTempo(sel, da, a, X, {y: y0, h, extra: `fill="${COLS.fin}" opacity=".12"`, min: 2}) + sel.filter(t => t > da && t < a).map(t => lineaVerticale(X(t), y0, h)).join('');
}
function finSelAgg() {      // aggiorna la fascia senza ridisegnare il grafico
  const svg = document.querySelector('#grafici svg[data-id="casa"]'), d = S.dati; if (!svg || !d) return;
  const L = +svg.dataset.l, pw = +svg.dataset.pw, g = svg.querySelector('.fin-sel'); if (!g) return;
  g.innerHTML = finSelSvg(S.finSel, d.da, d.a, t => L + (t - d.da) / (d.a - d.da) * pw, +svg.dataset.t0, +svg.dataset.ph);
}
const FIN_AIUTO = {
  inizio: 'Clicca sul grafico Temperatura ambiente l’inizio della finestra.',
  fine: 'Ora clicca la fine della finestra.',
  fatto: 'Fatto: correggi con i campi se serve e premi «Segnala finestra». Un nuovo clic sul grafico ricomincia.',
};
function finHint() {
  const h = $('#fin-hint'); if (!h) return;
  h.textContent = !S.finScegli ? '' : S.finScegli === 2 ? FIN_AIUTO.fine : S.finSel ? FIN_AIUTO.fatto : FIN_AIUTO.inizio;
}
function finScegliChiudi() { S.finScegli = 0; S.finSel = null; document.body.classList.remove('fin-scegli'); finSelAgg(); finHint(); }
function iconeFinestre(fin, da, a, X, xmin, xmax, y) {
  if (S.tel || a - da > 7 * 86400) return '';      // su telefono solo le fasce (si guarda e basta); su periodi lunghi le icone si accavallano: restano le fasce
  return fin.map((f, i) => {
    if (f.a <= da || f.da >= a) return '';
    const x = Math.min(Math.max(X((Math.max(f.da, da) + Math.min(f.a, a)) / 2), xmin), xmax), ok = f.stato === 'si';
    return `<g data-fin="${i}" role="button" tabindex="0" aria-label="${ok ? 'Finestra aperta' : 'Possibile finestra aperta'}" transform="translate(${x.toFixed(1)} ${y})">`
      + `<circle r="13" fill="transparent"/><circle r="12" fill="${ok ? COLS.fin : 'var(--card)'}" stroke="${COLS.fin}" stroke-width="1.2"/>`
      + `<g transform="scale(1.2)" fill="none" stroke="${ok ? '#12100e' : COLS.fin}" stroke-width="1.15" stroke-linecap="round" stroke-linejoin="round"><path d="${FIN_PATH}"/></g></g>`;
  }).join('');
}

function scheletroAnalisi() {
  S.finScegli = 0; S.finSel = null; document.body.classList.remove('fin-scegli');   // la barra nasce chiusa
  return `<div class="card"><div class="ch"><h2>Modo di funzionamento</h2><div class="riep" id="tl-riep"></div></div>
    <div class="tlw" id="tlw"><div id="tl"></div><div class="tip" id="tip" hidden></div></div><div class="assi" id="assi"></div></div>
    <div class="custom" id="fin-man" hidden>
      <label>Da<input type="datetime-local" id="fin-da"></label>
      <label>A<input type="datetime-local" id="fin-a"></label>
      <button id="fin-ok" type="button">Segnala finestra</button>
      <span class="mut" id="fin-hint"></span>
    </div>
    <div id="grafici"></div>
    <ul class="nota-cv zone">${['casa', 'acs', 'nodati'].map(k => `<li><i class="zn ${k}"></i>${nomeModo(k)}</li>`).join('')}<li><i class="zn fin"></i>Finestra aperta</li>
      <li><button type="button" class="come-b" data-come="graf" aria-expanded="false">Come si usa</button></li></ul>
    <p class="come-t graf" id="come-graf" hidden><span>Tocca o passa il mouse su un grafico per leggere i valori: i grafici vanno insieme.</span>`
      + `<span class="pc">Pizzica sul trackpad per ingrandire il tempo, scorri di lato con due dita per spostarti, doppio clic per tornare indietro.</span>`
      + `<span class="tt">Pizzica con due dita per ingrandire il tempo, trascina con un dito per spostarti, doppio tocco per tornare indietro.</span>`
      + `<span>Finestra aperta: piena = confermata da te; tenue e tratteggiata = da confermare (da computer, toccando l’iconcina).</span></p>`;
}

// zoom sul tempo (due dita): finestra [da, a] dentro i dati gia' scaricati; ogni linea tiene un punto in piu' per lato
function vistaZoom(o) {
  const z = S.zoom;
  if (!z || z.da < o.da - 1 || z.a > o.a + 1 || z.a - z.da >= (o.a - o.da) * 0.98) { S.zoom = null; return o; }
  const m = Math.max((o.passo || 60) * 4, 1000);
  return {...o, pieno: o, da: z.da, a: z.a, grafici: o.grafici.map(g => ({...g, linee: g.linee.map(l => ({...l, punti: l.punti.filter(p => p[0] >= z.da - m && p[0] <= z.a + m)}))}))};
}
function disegnaAnalisi(p) {
  if (gesto) return;   // durante il pizzico non si ricostruisce niente (vedi zoomaGesto)
  const d = vistaZoom(p.pieno || p); S.dati = d;
  timeline(d.modi, d.da, d.a);
  const box = $('#grafici');
  const firma = `${d.da}:${d.a}:${d.ora}:${box.clientWidth}:${S.zoom ? 'z' : ''}`;
  if (box.dataset.f === firma) return;
  box.dataset.f = firma;
  const y0 = window.scrollY;
  const W = Math.max(280, box.clientWidth || 600), H = 168, tel = W < 480, Ws = tel ? W - 11 : W - 32;   // telefono: il grafico esce dal padding della card
  S.tel = tel;
  box.innerHTML = d.grafici.filter(g => g.linee.length).map(g => `
    <article class="card gr" data-g="${g.id}">
      <div class="ch"><h2>${g.titolo}</h2><div class="legg" data-l="${g.id}"></div>${
        g.id === 'casa' && !tel ? '<button type="button" class="sec piccolo" id="fin-add" title="Segna a mano una finestra aperta">Segnala finestra</button>' : ''}</div>
      <div class="grw${tel ? ' tel' : ''}">${graficoLineare(g, d, Ws, H)}</div>
    </article>`).join('') || '<div class="card vuoto">Nessun dato in questo periodo.</div>';
  S.grafici = d.grafici; S.gW = Ws;
  d.grafici.forEach(g => legenda(g, null));
  if (window.scrollY !== y0) window.scrollTo(0, y0);
}

// linea a gradini: ogni valore dura fino a meta' strada dal punto successivo; dove c'e' un buco i pezzi si staccano
function segmentiGradini(punti, buco, mezzo) {
  const segs = []; let cur = null, prec = null;
  for (let i = 0; i < punti.length; i++) {
    const [t, v] = punti[i];
    if (prec === null || t - prec > buco) { cur = []; segs.push(cur); cur.push([t - mezzo, v]); }
    else cur.push([(t + prec) / 2, v]);
    const succ = punti[i + 1];
    if (!succ || succ[0] - t > buco) cur.push([t + mezzo, v]);
    prec = t;
  }
  return segs;
}
function percorsoGradini(punti, X, Y, buco, mezzo, area, base) {
  let s = '';
  segmentiGradini(punti, buco, mezzo).forEach(seg => {
    let ultY = null, x0 = null, x1 = null, p = '';
    seg.forEach(([t, v], i) => {
      const x = X(t).toFixed(1), y = Y(v).toFixed(1);
      p += (i === 0 ? `M${x} ${y} ` : `L${x} ${ultY} L${x} ${y} `);
      if (i === 0) x0 = x; ultY = y; x1 = x;
    });
    if (seg.length === 1) p += `L${x0} ${ultY} `;
    s += area ? `${p}L${x1} ${base} L${x0} ${base} Z ` : p;
  });
  return s;
}

let cvTesto = null;
function largTesto(t) {   // larghezza vera di un testo dei grafici (11 px, stesso font della pagina) misurata dal browser
  try {
    if (!cvTesto) { cvTesto = document.createElement('canvas').getContext('2d'); cvTesto.font = `11px ${getComputedStyle(document.body).fontFamily}`; }
    return cvTesto.measureText(t).width;
  } catch { return t.length * 6.5; }
}
// colonna dei numeri dell'asse verticale, larga quanto serve. Telefono: stima (2 cifre ≈ 21 px); PC: misura vera col font della pagina,
// cosi' la prima cifra cade sulla prima lettera del titolo
// asse Y dei grafici di Efficienza: larghezza della colonna dei numeri e righe orizzontali con i valori (solo da zero in su)
const larghezzaNumeriY = (sc, tel) => colonnaNumeri(sc.tick.filter(v => v >= 0).map(v => num(v, decimali(sc))), tel);
const grigliaY = (tick, Y, L, W, R, dec = 0) => tick.map(v => `<line x1="${L}" x2="${W - R}" y1="${Y(v).toFixed(1)}" y2="${Y(v).toFixed(1)}" class="gl"/>`
  + `<text x="${L - 4}" y="${(Y(v) + 4).toFixed(1)}" text-anchor="end">${num(v, dec)}</text>`).join('');
function colonnaNumeri(et, tel) {
  return tel ? Math.ceil(Math.max(...et.map(t => t.length)) * 6.5) + 8 : Math.ceil(Math.max(...et.map(largTesto))) + 4;
}
const decimali = sc => (Math.round(sc.passo * 100) % 10 ? 2 : sc.passo % 1 ? 1 : 0);   // passi 0,25 e 2,5: senza, i numeri dell'asse escono arrotondati
// minimo e massimo dei valori di un asse (0 = sinistra, 1 = destra)
function estremi(g, asse) {
  let lo = Infinity, hi = -Infinity;
  g.linee.filter(l => (l.asse || 0) === asse).forEach(l => l.punti.forEach(p => { if (p[1] < lo) lo = p[1]; if (p[1] > hi) hi = p[1]; }));
  return [lo, hi];
}
// scale dei due assi e linee delle soglie di umidità (queste solo se i dati ci si avvicinano)
function scaleGrafico(g, d) {
  let [lo, hi] = estremi(g, 0);
  if (g.id === 'circuito' || g.id === 'pot') lo = Math.min(lo, 0);
  const soglie = g.id === 'umid' ? (d.soglie_umidita || []).filter(v => hi > v - 10 && v > 0) : [];
  soglie.forEach(v => { if (v > hi) hi = v; });
  if (!g.linee.some(l => l.asse === 1)) return {sc: scalaNice(lo, hi, 4), sc1: null, soglie};
  const [lo1, hi1] = estremi(g, 1);
  return {sc: scalaNice(lo, hi, 4), sc1: scalaNice(Math.min(0, lo1), hi1, 4), soglie};
}
// periodi senza dati: dove le linee di questo grafico si interrompono E la pompa risulta senza dati (così i grafici che hanno dati solo
// quando il compressore lavora, come il gas, non segnano come «nessun dato» le pause normali)
function periodiVuoti(g, d, buco, mz) {
  const ts = [...new Set(g.linee.flatMap(l => l.punti.map(p => p[0])))].sort((a, b) => a - b), buchi = [];
  if (!ts.length || ts[0] - d.da > buco) buchi.push([d.da, ts.length ? ts[0] - mz : d.a]);
  for (let k = 1; k < ts.length; k++) if (ts[k] - ts[k - 1] > buco) buchi.push([ts[k - 1] + mz, ts[k] - mz]);
  if (ts.length && d.a - ts[ts.length - 1] > buco) buchi.push([ts[ts.length - 1] + mz, d.a]);
  const senzaDati = ((d.modi || {}).segmenti || []).filter(m => m[2] === 'nodati');
  return buchi.flatMap(([a, b]) => senzaDati.filter(([s0, s1]) => Math.min(b, s1) > Math.max(a, s0))
    .map(([s0, s1]) => [Math.max(a, s0 - buco), Math.min(b, s1 + buco)]).filter(([x0, x1]) => x1 > x0));
}
// i periodi vuoti: righe oblique sottili, bordi = buco della linea
function disegnaVuoti(vuoti, id, da, a, X, T, ph) {
  const motivo = `<defs><pattern id="tr-${id}" width="8" height="8" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">`
    + `<line x1="0" y1="0" x2="0" y2="8" stroke="#958a7d" stroke-opacity=".22" stroke-width="1"/></pattern></defs>`;
  return motivo + vuoti.map(v => {
    const bordi = v.filter(u => u > da + 1 && u < a - 1).map(u => lineaVerticale(X(u), T, ph, 'bordo-vuoto')).join('');
    return rettTempo(v, da, a, X, {y: T, h: ph, extra: 'fill="rgba(135,147,168,.05)"'}) + rettTempo(v, da, a, X, {y: T, h: ph, extra: `fill="url(#tr-${id})"`}) + bordi;
  }).join('');
}
// fasce colorate dietro le linee
function sfondoGrafico(g, d, X, T, ph) {
  if (g.id !== 'casa') return fasce(d.modi.segmenti, d.da, d.a, X, T, ph);
  const richiesta = d.richiesta || [];
  return fasceRichiesta(richiesta, d.da, d.a, X, T, ph)
    + `${fasceFinestre(d.finestre || [], d.da, d.a, X, T, ph)}<g class="fin-sel">${finSelSvg(S.finSel, d.da, d.a, X, T, ph)}</g>`
    + fasceRichiesta(richiesta, d.da, d.a, X, T + ph - 7, 7, .9);   // striscia piena in basso: quando lo Smarther chiede caldo
}
// i punti in cui la linea si scosta da quella di riferimento (oltre 1), a tratti continui
function doveDiversa(punti, rif) {
  const m = new Map(rif), corse = [[]];
  punti.forEach(p => { if (!(Math.abs(p[1] - m.get(p[0])) <= 1)) corse.at(-1).push(p); else if (corse.at(-1).length) corse.push([]); });
  return corse.filter(c => c.length);
}
function disegnaLinea(l, g, X, Y, buco, mezzo) {
  const col = coloreLinea(l);
  const stile = `fill="none" stroke="${col}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"${l.tratti ? ' stroke-dasharray="5 4" opacity=".75"' : ''}`;
  // `tratti` col nome di un'altra linea: target disegnato solo dove il valore vero se ne scosta
  const rif = g.linee.find(x => x.id === l.tratti), corse = rif ? doveDiversa(l.punti, rif.punti) : [l.punti];
  if (g.gradini) {
    const area = l.area ? `<path d="${percorsoGradini(l.punti, X, Y, buco, mezzo, true, Y(0).toFixed(1))}" fill="${col}" opacity=".22" stroke="none"/>` : '';
    return `${area}<path d="${corse.map(c => percorsoGradini(c, X, Y, buco, mezzo, false)).join('')}" ${stile}/>`;
  }
  const solo = l.punti.length === 1 ? `<circle cx="${X(l.punti[0][0]).toFixed(1)}" cy="${Y(l.punti[0][1]).toFixed(1)}" r="3" fill="${col}"/>` : '';
  return `<path d="${corse.map(c => percorso(c, X, Y, buco)).join('')}" ${stile}/>${solo}`;
}
// linea verticale, puntini ed etichetta che seguono il dito, piu' l'area che cattura i tocchi
function cursoreGrafico(g, L, pw, T, ph) {
  const punti = g.linee.map((l, i) => `<circle class="cur-d" data-i="${i}" data-a="${l.asse || 0}" r="4.5" `
    + `cx="0" cy="0" fill="${coloreLinea(l)}" stroke="var(--card)" stroke-width="2" visibility="hidden"/>`).join('');
  return `${punti}<line class="cur" x1="0" x2="0" y1="${T}" y2="${T + ph}" visibility="hidden"/>
    <g class="cur-t" visibility="hidden"><rect class="cur-bg" rx="6" height="19"/><text class="cur-tx"></text></g>
    <rect class="cattura" x="${L}" y="${T}" width="${pw}" height="${ph}" fill="transparent"/>`;
}
function graficoLineare(g, d, W, H) {
  const tel = W < 480, T = 8, B = 22, ph = H - T - B;
  const {sc, sc1, soglie} = scaleGrafico(g, d);
  // colonna dei numeri larga quanto serve: la prima cifra cade sulla prima lettera del titolo
  const larg = s => colonnaNumeri(s.tick.map(v => num(v, decimali(s))), tel);
  const L = larg(sc), R = sc1 ? larg(sc1) : tel ? 7 : 8, pw = W - L - R;
  const X = t => L + (t - d.da) / (d.a - d.da) * pw;
  const scalaY = s => v => T + ph - (v - s.lo) / (s.hi - s.lo) * ph;
  const Y = scalaY(sc), Y1 = sc1 && scalaY(sc1);
  const tt = tickTempo(d.da, d.a, tel ? 4 : 7), buco = g.id === 'pot' ? 3600 : Math.max(d.passo * 4, 1000);
  const mezzo = Math.max(d.passo, 120) / 2, mz = g.gradini ? mezzo : 0;
  const vuoti = periodiVuoti(g, d, buco, mz);
  (S.vuoti = S.vuoti || {})[g.id] = vuoti;
  const dati1 = sc1 ? ` data-lo1="${sc1.lo}" data-hi1="${sc1.hi}"` : '';
  const orizzontale = (v, col) => `<line x1="${L}" x2="${W - R}" y1="${Y(v).toFixed(1)}" y2="${Y(v).toFixed(1)}" stroke="${col}" stroke-width="1.2" stroke-dasharray="2 4" opacity=".8"/>`;
  const asseDestro = () => {
    const col = COLS[(g.linee.find(l => l.asse === 1) || {}).col];
    return sc1.tick.map(v => `<text x="${W - R + 4}" y="${(Y1(v) + 4).toFixed(1)}" text-anchor="start" fill="${col}">${num(v, decimali(sc1))}</text>`).join('');
  };
  return [
    `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" data-l="${L}" data-pw="${pw}" data-id="${g.id}" `
      + `data-t0="${T}" data-ph="${ph}" data-lo="${sc.lo}" data-hi="${sc.hi}"${dati1} data-buco="${buco}" data-mezzo="${mz}">`,
    disegnaVuoti(vuoti, g.id, d.da, d.a, X, T, ph),
    sfondoGrafico(g, d, X, T, ph),
    grigliaY(sc.tick, Y, L, W, R, decimali(sc)),
    sc1 ? asseDestro() : '',
    ...tt.tick.map(t => `<line x1="${X(t).toFixed(1)}" x2="${X(t).toFixed(1)}" y1="${T}" y2="${T + ph}" class="gv"/>`
      + `<text x="${X(t).toFixed(1)}" y="${H - 6}" text-anchor="${X(t) > W - 17 ? 'end' : 'middle'}">${etTempo(t, tt.step)}</text>`),
    ...soglie.map((v, i) => (v >= sc.lo && v <= sc.hi ? orizzontale(v, i ? 'var(--bad)' : 'var(--warn)') : '')),
    ...g.linee.map(l => disegnaLinea(l, g, X, l.asse === 1 ? Y1 : Y, buco, mezzo)),
    cursoreGrafico(g, L, pw, T, ph),
    g.id === 'casa' ? iconeFinestre(d.finestre || [], d.da, d.a, X, L + 13, W - R - 13, T + ph - 24) : '',
    '</svg>',
  ].join('');
}

// posizione del primo punto con tempo >= t (i punti sono in ordine di tempo; con l'elenco vuoto torna 0)
function primoDa(punti, t) {
  let lo = 0, hi = punti.length - 1;
  while (lo < hi) { const m = (lo + hi) >> 1; if (punti[m][0] < t) lo = m + 1; else hi = m; }
  return lo;
}
// l'indice del punto piu' vicino a t (la lista non e' vuota)
function piuVicino(punti, t) {
  const lo = primoDa(punti, t);
  return lo > 0 && Math.abs(punti[lo - 1][0] - t) < Math.abs(punti[lo][0] - t) ? lo - 1 : lo;
}
function valoreA(punti, t, tol) {
  if (!punti.length) return null;
  const best = punti[piuVicino(punti, t)];
  return Math.abs(best[0] - t) <= tol ? best[1] : null;
}
// legenda della richiesta di calore: lo Smarther chiede caldo si/no (all'ora scelta, o adesso)
function richiestaLegenda(r, t) {
  if (!r.length) return '';
  let v = null;
  if (t == null) v = r[r.length - 1][1];
  else for (let i = r.length - 1; i >= 0; i--) if (r[i][0] <= t) { v = t - r[i][0] <= 1200 ? r[i][1] : null; break; }
  return `<span><i style="background:${COLS.casa}"></i>Richiesta caldo <b>${v == null ? '—' : v >= 0.5 ? 'sì' : 'no'}</b></span>`;
}
function legenda(g, t) {
  const el = document.querySelector(`[data-l="${g.id}"].legg`); if (!el) return;
  const d = S.dati, tol = Math.max(d.passo * 3, 900);
  el.innerHTML = g.linee.map(l => {
    const v = !l.punti.length ? null : t == null ? l.punti[l.punti.length - 1][1] : valoreA(l.punti, t, tol);
    const u = l.u != null ? l.u : g.unita;
    return `<span><i style="background:${coloreLinea(l)};${l.tratti ? 'opacity:.7' : ''}">`
      + `</i>${l.nome} <b>${v == null ? '—' : num(v, u === 'W' || u === 'Hz' || u === '%' ? 0 : 1)}${u ? ` ${u}` : ''}</b></span>`;
  }).join('') + (g.id === 'casa' ? richiestaLegenda(d.richiesta || [], t) : '');
}
// valore sulla linea al tempo t (interpolato fra i due punti vicini; null se lì c'e' un buco)
function valoreInterp(punti, t, buco) {
  const hi = punti.length - 1;
  if (hi < 0 || t < punti[0][0] - buco / 2 || t > punti[hi][0] + buco / 2) return null;
  const lo = primoDa(punti, t);
  const b = punti[lo], a = lo > 0 ? punti[lo - 1] : null;
  if (!a || b[0] === t) return Math.abs(b[0] - t) <= buco / 2 ? b[1] : null;
  if (b[0] - a[0] > buco) return Math.abs(t - a[0]) <= Math.abs(b[0] - t) && t - a[0] <= buco / 2 ? a[1] : (b[0] - t <= buco / 2 ? b[1] : null);
  return a[1] + (b[1] - a[1]) * (t - a[0]) / (b[0] - a[0]);
}
// valore di una linea a gradini al tempo t: quello del punto piu' vicino, se non c'e' un buco
function valoreGradino(punti, t, buco, mezzo) {
  if (!punti.length) return null;
  const i = piuVicino(punti, t);
  const dist = Math.abs(punti[i][0] - t);
  if (dist <= mezzo) return punti[i][1];
  const vic = punti[i + (t > punti[i][0] ? 1 : -1)];
  return vic && Math.abs(vic[0] - punti[i][0]) <= buco ? punti[i][1] : null;
}
// etichetta del cursore (riquadro + testo): centrata su x, senza uscire dall'area del grafico
function piazzaEtichetta(tx, x, L, pw, T) {
  const txt = tx.querySelector('.cur-tx'), bg = tx.querySelector('.cur-bg');
  const w = txt.getComputedTextLength() + 16, bx = Math.max(L, Math.min(L + pw - w, x - w / 2));
  bg.setAttribute('x', bx.toFixed(1)); bg.setAttribute('y', T + 3); bg.setAttribute('width', w.toFixed(1));
  txt.setAttribute('x', (bx + 8).toFixed(1)); txt.setAttribute('y', T + 16);
}
const scritto = (el, attributi) => Object.entries(attributi).forEach(([k, v]) => el.setAttribute(k, v));
// puntini del cursore sulle linee di un grafico
function puntiniCursore(svg, g, t, x) {
  const T = +svg.dataset.t0, ph = +svg.dataset.ph, buco = +svg.dataset.buco, mezzo = +svg.dataset.mezzo;
  svg.querySelectorAll('.cur-d').forEach(pu => {
    const pt = g.linee[+pu.dataset.i].punti, v = mezzo ? valoreGradino(pt, t, buco, mezzo) : valoreInterp(pt, t, buco);
    if (v == null) { pu.setAttribute('visibility', 'hidden'); return; }
    const destro = pu.dataset.a === '1', lo = +svg.dataset[destro ? 'lo1' : 'lo'], hi = +svg.dataset[destro ? 'hi1' : 'hi'];
    scritto(pu, {cx: x.toFixed(1), cy: (T + ph - (v - lo) / (hi - lo) * ph).toFixed(1), visibility: 'visible'});
  });
}
// testo dell'etichetta: l'ora e, sulle righe oblique, «nessun dato» con la durata del buco
function testoCursore(txt, t, vuoto) {
  const pezzo = (testo, cl) => {
    const ts = document.createElementNS('http://www.w3.org/2000/svg', 'tspan');
    if (cl) ts.setAttribute('class', cl);
    ts.textContent = testo; txt.appendChild(ts);
  };
  txt.textContent = '';
  pezzo(dm(t));
  if (!vuoto) return;
  const secondi = vuoto[1] - vuoto[0];
  pezzo(` · nessun dato${secondi >= 120 ? ` · ${durata(Math.round(secondi / 60))}` : ''}`, 'nd');
}
function cursoreSvg(svg, t, d) {
  const L = +svg.dataset.l, pw = +svg.dataset.pw, T = +svg.dataset.t0, x = L + (t - d.da) / (d.a - d.da) * pw;
  const linea = svg.querySelector('.cur'), etichetta = svg.querySelector('.cur-t');
  scritto(linea, {x1: x, x2: x, y1: T + 22, visibility: 'visible'});
  const g = (S.grafici || []).find(gr_ => gr_.id === svg.dataset.id);
  if (g) puntiniCursore(svg, g, t, x);
  testoCursore(etichetta.querySelector('.cur-tx'), t, ((S.vuoti || {})[svg.dataset.id] || []).find(v => t >= v[0] && t < v[1]));
  etichetta.setAttribute('visibility', 'visible');
  piazzaEtichetta(etichetta, x, L, pw, T);
}
function cursore(t) {
  const d = S.dati; if (!d || S.dpag !== 'analisi') return;
  document.querySelectorAll('#grafici svg').forEach(svg => cursoreSvg(svg, t, d));
  (S.grafici || []).forEach(g => legenda(g, t));
}
function togliCursore() {
  togliCursoreEf();
  document.querySelectorAll('#grafici .cur, #grafici .cur-t, #grafici .cur-d').forEach(e => e.setAttribute('visibility', 'hidden'));
  (S.grafici || []).forEach(g => legenda(g, null));
}
function muoviCursore(e) {
  const ef = e.target.closest && e.target.closest('#eff svg[data-ef]'); if (ef) { cursoreEf(ef, e); return true; }
  const svg = e.target.closest && e.target.closest('#grafici svg'); const d = S.dati;
  if (!svg || !d || S.dpag !== 'analisi') return false;
  cursore(d.da + unita(frazSvg(svg, e.clientX)) * (d.a - d.da)); return true;
}


// ---------- spostarsi indietro nel tempo col mouse (6h / 24h): si trascina un grafico, al rilascio si caricano le ore di quel periodo ----------
let sposta = null;
function spostaGiu(e) {
  if (e.pointerType !== 'mouse' || e.button !== 0 || S.pagina !== 'analisi' || !S.dati || S.range === 'custom' || S.zoom || S.finScegli) return;
  const el = sulGrafico(e); if (!el) return;
  const svg = document.querySelector('#grafici svg'), pw = el.id === 'tlw' || !svg ? el.getBoundingClientRect().width : +svg.dataset.pw;
  sposta = {x0: e.clientX, dx: 0, on: false, sec: (S.dati.a - S.dati.da) / Math.max(1, pw)};
}
function spostaMuovi(e) {
  if (!sposta) return false;
  if (!(e.buttons & 1)) { spostaSu(); return false; }   // tasto rilasciato fuori dalla finestra: si chiude qui
  const dx = e.clientX - sposta.x0;
  if (!sposta.on && Math.abs(dx) < 6) return false;
  if (!sposta.on) { sposta.on = true; togliCursore(); const t = $('#tip'); if (t) t.hidden = true; }
  sposta.dx = dx; document.querySelectorAll('#grafici svg, #tlw').forEach(x => { x.style.transform = `translateX(${dx}px)`; x.style.opacity = '.55'; });
  return true;
}
function spostaSu() {
  if (!sposta) return;
  const s = sposta; sposta = null;
  document.querySelectorAll('#grafici svg, #tlw').forEach(x => { x.style.transform = x.style.opacity = ''; });
  if (!s.on) return;
  // trascinare verso destra = andare indietro nel tempo
  const adesso = ora(), fine = Math.min(adesso, Math.round((S.fine || adesso) - s.dx * s.sec));
  S.fine = fine > adesso - 60 ? null : fine; S.zoom = null;
  chips(); carica();
}

// ---------- zoom con due dita sui grafici di Analisi (telefono); doppio tocco = vista intera ----------
const dita = new Map();
let pizzico = null, tocco = null, mossoPizzico = false, trascina = null;
const unita = x => Math.max(0, Math.min(1, x));
// frazione (0…1 dentro l'area disegnata) di una posizione orizzontale su un grafico
const frazSvg = (svg, x) => (x - svg.getBoundingClientRect().left - +svg.dataset.l) / +svg.dataset.pw;
function fraz(el, x) {
  const svg = document.querySelector('#grafici svg');
  if (el.id === 'tlw' || !svg) { const r = el.getBoundingClientRect(); return (x - r.left) / r.width; }
  return frazSvg(svg, x);
}
function zoomaGiu(e) {
  if (e.pointerType !== 'touch' || S.pagina !== 'analisi' || !S.dati) return;
  const el = sulGrafico(e); if (!el) return;
  if (!dita.size) { mossoPizzico = false; trascina = null; tocco = tocco && Date.now() - tocco.t < 320 ? tocco : null; }
  dita.set(e.pointerId, {x: e.clientX, y: e.clientY, x0: e.clientX, y0: e.clientY, el});
  if (dita.size === 2 && !pizzico) {
    const [a, b] = [...dita.values()], v = S.dati;
    pizzico = {el, dist0: Math.max(30, Math.abs(a.x - b.x)), span0: v.a - v.da, tc: v.da + unita(fraz(el, (a.x + b.x) / 2)) * (v.a - v.da)};
    try { dita.forEach((_, id) => el.setPointerCapture(id)); } catch { /* dito gia' alzato */ }
    togliCursore();
  }
}
// finestra di tempo [da, a] larga `span`, con l'istante `tc` sotto la frazione `f` del grafico (comune a dita, trackpad e rotella)
function calcolaZoom(span, tc, f) {
  const o = S.dati.pieno || S.dati, pieno = o.a - o.da, minimo = Math.max(900, (o.passo || 60) * 8);
  span = Math.min(pieno, Math.max(minimo, span));
  const da = Math.min(o.a - span, Math.max(o.da, tc - f * span));
  return {span, zoom: span >= pieno * 0.98 ? null : {da: Math.round(da), a: Math.round(da + span)}};
}
let daRidisegnare = 0;
const ridisegnaPresto = () => { daRidisegnare = daRidisegnare || requestAnimationFrame(() => { daRidisegnare = 0; disegna(); }); };
function impostaZoom(span, tc, f) {
  S.zoom = calcolaZoom(span, tc, f).zoom;
  ridisegnaPresto();
}
// con lo zoom attivo, un dito che scorre in orizzontale sposta la finestra di tempo
function trascinaZoom(e, p) {
  if (!trascina) {
    if (Math.abs(p.x - p.x0) < 8 || Math.abs(p.x - p.x0) < Math.abs(p.y - p.y0)) return false;
    trascina = {da: S.zoom.da, span: S.zoom.a - S.zoom.da, x0: p.x0};
    try { p.el.setPointerCapture(e.pointerId); } catch { /* dito gia' alzato */ }
    togliCursore(); tocco = null;
  }
  const o = S.dati.pieno || S.dati;
  const da = Math.min(o.a - trascina.span, Math.max(o.da, trascina.da + (fraz(p.el, trascina.x0) - fraz(p.el, p.x)) * trascina.span));
  S.zoom = {da: Math.round(da), a: Math.round(da + trascina.span)};
  ridisegnaPresto();
  return true;
}
function zoomaMuovi(e) {
  const p = dita.get(e.pointerId); if (!p) return false;
  p.x = e.clientX; p.y = e.clientY;
  if (!pizzico && dita.size === 1 && S.zoom && !mossoPizzico) return trascinaZoom(e, p);
  if (!pizzico || dita.size < 2) return false;
  const [a, b] = [...dita.values()], dist = Math.max(30, Math.abs(a.x - b.x));
  impostaZoom(pizzico.span0 * pizzico.dist0 / dist, pizzico.tc, unita(fraz(pizzico.el, (a.x + b.x) / 2)));
  mossoPizzico = true;
  return true;
}
// Mac: pizzico sul trackpad = rotella con Ctrl (Chrome) o gesture* (Safari); due dita in orizzontale = sposta; doppio clic = vista intera
function sulGrafico(e) { return S.pagina === 'analisi' && S.dati && e.target.closest && e.target.closest('#grafici, #tlw'); }
function zoomaRuota(e) {
  const el = sulGrafico(e); if (!el) return;
  const v = S.dati, span = v.a - v.da;
  if (e.ctrlKey) { e.preventDefault(); const f = unita(fraz(el, e.clientX)); impostaZoom(span * Math.exp(e.deltaY * 0.015), v.da + f * span, f); }
  else if (S.zoom && Math.abs(e.deltaX) > Math.abs(e.deltaY)) { e.preventDefault(); impostaZoom(span, v.da + e.deltaX / (el.clientWidth || 600) * span, 0); }
}
// Safari (pizzico sul trackpad): gli eventi gesture* vanno all'elemento sotto le dita, e disegna() ricostruisce i grafici: se lo facessimo a ogni passo
// quell'elemento sparirebbe e Safari smetterebbe di mandare il gesto (ogni pizzico = un solo scatto minuscolo). Quindi durante il gesto si stira solo
// l'immagine (anteprima CSS) e il vero ridisegno si fa alla fine (gestureend).
let gesto = null;
const anteprimaZoom = s => document.querySelectorAll('#grafici .grw, #tl').forEach(x => {
  x.style.transformOrigin = gesto ? `${gesto.f * 100}% 50%` : '';
  x.style.transform = s == null ? '' : `scaleX(${s})`;
  });
function zoomaGesto(e) {
  const el = sulGrafico(e) || (gesto && e.type !== 'gesturestart' ? gesto.el : null); if (!el || dita.size) return;   // con le dita sullo schermo comanda il pizzico del telefono
  e.preventDefault();
  if (e.type === 'gesturestart') {
    const v = S.dati, f = unita(fraz(el, e.clientX));
    gesto = {span: v.a - v.da, tc: v.da + f * (v.a - v.da), f, el, fin: null};
    document.body.classList.add('gesto'); togliCursore();
  } else if (gesto && e.type === 'gesturechange') {
    gesto.fin = calcolaZoom(gesto.span / Math.max(0.1, e.scale), gesto.tc, gesto.f);
    anteprimaZoom(gesto.span / gesto.fin.span);
  } else if (gesto && e.type === 'gestureend') {
    const g = gesto; gesto = null;
    if (g.fin) { S.zoom = g.fin.zoom; ridisegnaPresto(); }
    requestAnimationFrame(() => { anteprimaZoom(null); document.body.classList.remove('gesto'); });   // dopo il ridisegno (stesso frame, callback successiva)
  }
}
function zoomaSu(e) {
  const p = dita.get(e.pointerId); if (!p) return;
  dita.delete(e.pointerId);
  if (dita.size < 2) pizzico = null;
  if (dita.size) return;
  trascina = null;
  const fermo = Math.hypot(e.clientX - p.x0, e.clientY - p.y0) < 12;
  if (mossoPizzico || !fermo || e.type === 'pointercancel') { tocco = null; return; }
  const ora_ = Date.now();
  if (tocco && ora_ - tocco.t < 320 && Math.hypot(e.clientX - tocco.x, e.clientY - tocco.y) < 40) {
    tocco = null;
    if (S.zoom) { S.zoom = null; disegna(); togliCursore(); }
  } else tocco = {t: ora_, x: e.clientX, y: e.clientY};
}

