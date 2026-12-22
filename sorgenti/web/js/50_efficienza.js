// Cursore dei grafici di Efficienza: come in Analisi (linea, puntini sulle linee, etichetta in alto, valori nella legenda)
const EF = {};
const curEf = (T, ph, cols = []) => {
  const punti = cols.map(c => `<circle class="cur-d" r="4.5" fill="${c}" stroke="var(--card)" stroke-width="2" visibility="hidden"/>`).join('');
  return `${punti}<line class="cur" x1="0" x2="0" y1="${T}" y2="${T + ph}" visibility="hidden"/><g class="cur-t" visibility="hidden"><rect class="cur-bg" rx="7" height="21"/>`
    + `<text class="cur-tx"></text></g>`;
};
const vEf = (v, u, n = 1) => ` <b>${v == null ? '—' : num(v, n) + (u ? ` ${u}` : '')}</b>`;
// segnaposto (solo con Confronta, dove la legenda e' lunga): a riposo occupa lo stesso spazio di quella coi valori, cosi' non va a capo solo al cursore
const vuotoEf = (u, n = 1) => (!tipici(EF.d) ? '' : ` <b style="visibility:hidden">${n > 1 ? '0,00' : '00,0'}${u ? ` ${u}` : ''}</b>`);
const colore = c => `style="background:${c}"`;
// voce della legenda: a riposo il segnaposto, col cursore il valore
const voceLeg = (attivo, stile, nome, valore = '', fermo = '') => `<span><i ${stile}></i>${nome}${attivo ? valore : fermo}</span>`;
const vCop = (attivo, stile, nome, v) => voceLeg(attivo, stile, nome, vEf(v, '', 2), vuotoEf('', 2));
const vociModo = (attivo, casa, acs) => vCop(attivo, colore('var(--casa)'), nomeModo('casa'), casa) + vCop(attivo, colore('var(--acs)'), nomeModo('acs'), acs);
const tipicoDi = i => (i != null && tipici(EF.d) ? tipici(EF.d)[EF.d.giorni[i].giorno] : null);
const LEGENDE = {
  // i valori dei 4 segmenti li dice l'etichetta sul grafico: cosi' la legenda sta su una riga anche su iPhone
  en(i) {
    const on = i != null, t = tipicoDi(i);
    const parti = [['var(--casa)', nomeModo('casa')], ['var(--acs)', nomeModo('acs')], ['var(--sbr)', nomeModo('sbr')], [COL.riposo, nomeModo('riposo')]];
    const tipico = tipici(EF.d) ? `${voceLeg(on, 'class="tp"', 'Tipico', vEf(t && t.el, 'kWh'), vuotoEf('kWh'))}<span><i class="an"></i>Sopra il normale</span>` : '';
    return parti.map(([c, nome]) => voceLeg(on, colore(c), nome)).join('') + tipico;
  },
  bin(i) {
    const b = i != null ? EF.bin.bins[i] : null;
    const di = m => (b == null ? null : (EF.d.bins[m].find(x => x.da === b) || {}).cop);
    return vociModo(i != null, di('casa'), di('acs'));
  },
};
const legEf = (k, i) => LEGENDE[k](i);
function cursoreEf(svg, e) {
  const k = svg.dataset.ef, c = EF[k]; if (!c || !c.xs.length) return;
  const r = svg.getBoundingClientRect(), x0 = (e.clientX - r.left) * (+svg.getAttribute('width') / r.width);
  let i = 0; c.xs.forEach((x, j) => { if (Math.abs(x - x0) < Math.abs(c.xs[i] - x0)) i = j; });
  const x = c.xs[i], ln = svg.querySelector('.cur'), tx = svg.querySelector('.cur-t');
  const ys = c.dots ? c.dots(i) : [];
  svg.querySelectorAll('.cur-d').forEach((p, j) => {
    if (ys[j] == null) p.setAttribute('visibility', 'hidden');
    else scritto(p, {cx: x.toFixed(1), cy: ys[j].toFixed(1), visibility: 'visible'});
  });
  const et = c.seg ? c.seg(i, (e.clientY - r.top) * (+svg.getAttribute('height') / r.height)) : c.lab[i];
  tx.setAttribute('visibility', et == null ? 'hidden' : 'visible');
  const y1 = et == null ? c.T : c.T + 24;
  scritto(ln, {x1: x, x2: x, y1, ...(c.cima && {y2: Math.max(y1, c.cima(i))}), visibility: 'visible'});
  if (et != null) { etichettaSvg(tx.querySelector('.cur-tx'), et); piazzaEtichetta(tx, x, c.L, c.pw, c.T); }
  // i numeri sopra le colonne che finirebbero sotto l'etichetta, e quello della colonna indicata, si nascondono
  const q = et != null && tx.querySelector('.cur-bg').getBBox();
  svg.querySelectorAll('.vt[data-i]').forEach(t => {
    const b = t.getBBox(), coperto = q && b.x < q.x + q.width && b.x + b.width > q.x && b.y < q.y + q.height && b.y + b.height > q.y;
    t.setAttribute('visibility', +t.dataset.i === i || coperto ? 'hidden' : 'visible');
  });
  const lg = document.getElementById(`lg-${k}`); if (lg) lg.innerHTML = legEf(k, i);
}
function togliCursoreEf() {
  document.querySelectorAll('#eff .cur, #eff .cur-t, #eff .cur-d').forEach(e => e.setAttribute('visibility', 'hidden'));
  document.querySelectorAll('#eff .vt[data-i]').forEach(t => t.setAttribute('visibility', 'visible'));
  if (EF.d) Object.keys(LEGENDE).forEach(k => { const lg = document.getElementById(`lg-${k}`); if (lg) lg.innerHTML = legEf(k, null); });
}
const orario = g => g.giorno.includes(' ');   // con un giorno solo le righe sono le ore: «aaaa-mm-gg hh»
const giornoBreve = g => { if (orario(g)) return String(+g.giorno.slice(11)); const [, m, d] = g.giorno.split('-'); return `${d}/${m}`; };
const oraPiena = h => `${String(h).padStart(2, '0')}:00`;
const quando = g => (orario(g) ? `${oraPiena(+giornoBreve(g))}–${oraPiena(+giornoBreve(g) + 1)}` : giornoBreve(g));

// confronto con il periodo di pari durata subito prima: differenza in % (null se il dato prima e' troppo piccolo)
function diffPerc(ora_, prima, minimo = 0.5) {
  if (ora_ == null || prima == null || Math.abs(prima) < minimo) return null;
  return (ora_ - prima) / prima * 100;
}
function rigaConf(d, ora_, prima, fmt, meglio, minimo) {
  // meglio: 'su' (piu' alto e' meglio, es. COP), 'giu' (piu' basso e' meglio, es. consumo), '' (neutro)
  if (!S.confronto || !d.prec || !d.prec.completo) return '';
  const p = diffPerc(ora_, prima, minimo);
  const segno = p == null ? '' : (p > 0.5 ? '▲' : p < -0.5 ? '▼' : '=');
  const buono = p == null || Math.abs(p) <= 0.5 || !meglio ? '' : ((p > 0) === (meglio === 'su') ? 'buono' : 'cattivo');
  return `<div class="conf-r"><span>Prima <b>${fmt(prima)}</b></span><span class="conf-d ${buono}">${p == null ? '—' : `${segno} ${num(Math.abs(p), 0)}%`}</span></div>`;
}
const totEl = x => x.el_casa + x.el_acs + x.el_sbr + x.el_riposo;
// le quattro voci di costo; «sbr» a null non si mostra
const vociCosto = (casa, acs, sbr, riposo) => [['Riscaldamento', casa], ['Acqua calda', acs], ['Sbrinamento', sbr], ['Standby', riposo]]
  .filter(([, v]) => v !== null).map(([n, v]) => `<span class="nw">${n} <b>${euro(v)}</b></span>`).join('');
const notaTip = d => tipici(d) ? '' : ' Il consumo «tipico» nei grafici comparirà quando ci saranno almeno 3 giorni con lo stesso freddo.';
// avviso di Confronta: sta in cima alla pagina, sotto «Aggiornato», cosi' si vede appena premi il tasto
function avvisoConf(d) {
  if (!S.confronto || !d.prec || d.prec.completo) return '';
  return boxAvviso('Confronto non ancora disponibile', `Il pannello non ha ancora dati per tutto il periodo di confronto (${esc(dataLunga(d.prec.da))} – ${esc(dataLunga(d.prec.a))}): `
    + `il confronto comparirà quando ci saranno.${notaTip(d)}`);
}
function notaConf(d) {
  if (!S.confronto || !d.prec || !d.prec.completo) return '';
  const da = dataLunga(d.prec.da), a = dataLunga(d.prec.a), tip = notaTip(d);
  const buco = d.prec.nodati_min;
  return `<p class="nota f conf-nota">Confronto con il periodo di pari durata subito prima: dal ${esc(da)} al ${esc(a)}.${buco > 120 ? ` In quel periodo mancano circa ${durata(buco)} di dati: `
    + `il confronto è meno preciso.` : ''}${tip}</p>`;
}
// riquadri a gruppi (Cicli e bollitore): nome del gruppo a fianco, riquadri dello stesso colore
const gruppoTile = (cl, tit, righe) => `<div class="cg ${cl}"><h3 class="eti"><i></i>${tit}</h3><div class="tiles">${righe}</div></div>`;
function cardBollitore(d) {
  const b = d.bollitore, confronta = S.confronto && d.prec && d.prec.completo, pb = confronta ? d.prec.bollitore : null;
  // riga «Prima …» sotto il riquadro, solo con Confronta
  const prima = (v, scrivi) => (!confronta || pb === undefined ? '' : `<small class="conf-t">${v == null ? 'Prima: dati insufficienti' : `Prima ${scrivi(v)}`}</small>`);
  const vecchio = (gruppo, campo) => (pb && pb[gruppo] ? pb[gruppo][campo] : null);
  const gradiOra = v => `${num(v, 2)} °C/h`;
  const {perdita: notte, salita: sa, giorno} = b || {};
  const perdita = (tit, x, chiave, dettaglio, manca) => (x
    ? tileHtml(tit, gradiOra(x.gradi_ora), `${num(x.watt, 0)} W · ${dettaglio(x)}`, prima(vecchio(chiave, 'gradi_ora'), gradiOra))
    : tileHtml(tit, '—', manca));
  const perdite = gruppoTile('c-acs', 'Perdita', perdita('Di notte', notte, 'perdita', x => `${x.notti} notti`, 'servono 2 notti')
    + perdita('Di giorno', giorno, 'giorno', x => `${inOre(x.ore)} h`, 'servono 2 ore calme'));
  const ricarica = gruppoTile('c-acs', 'Ricarica', sa
    ? tileHtml('Salita di 10 °C', durata(sa.min_per_10), `${num(sa.gradi_ora, 1)} °C/h · ${sa.cicli} cicli`, prima(vecchio('salita', 'min_per_10'), durata))
      + tileHtml('Ciclo tipico', `+${num(sa.gradi, 1)} °C`, `in ${durata(sa.minuti)}`, prima(vecchio('salita', 'gradi'), v => `+${num(v, 1)} °C`))
    : tileHtml('Salita di 10 °C', '—', 'servono 2 cicli') + tileHtml('Ciclo tipico', '—', 'servono 2 cicli'));
  return `<article class="card"><h2>Salute del bollitore</h2><div id="boll">${perdite}${ricarica}</div>
    <ul class="nota-cv"><li><i class="in"></i><span>Stime dalla sonda dell'acqua calda, non diagnosi. `
      + `<button type="button" class="come-b" data-come="boll" aria-expanded="false">Come leggerli</button></span></li></ul>
    <p class="come-t" id="come-boll" hidden>${COME_BOLLITORE}</p></article>`;
}
const COME_BOLLITORE = 'I conti partono dalla capienza del bollitore scritta in Impostazioni. La <b>perdita</b> dice quanto si raffredda l\'acqua del bollitore quando la pompa non la scalda: di notte si guarda il tratto più lungo tra le 23 e le 6, '
  + 'di giorno (6–23) solo i tratti tranquilli di almeno un’ora, senza docce o rubinetti aperti, quindi ce ne sono meno e il valore è meno preciso. '
  + 'Il confronto tra i due mostra quanto pesano i consumi e il ricircolo. Se col tempo aumenta, può esserci un problema di isolamento o di ricircolo. '
  + 'Il <b>tempo per salire di 10 °C</b> dice quanto ci mette la pompa a scaldare l\'acqua di 10 gradi: se si allunga, la pompa rende meno oppure c\'è più acqua da scaldare.';
// Costo del mese in corso (non dipende dal periodo scelto): stima a fine mese e confronto col mese scorso
function meseCosto(m) {
  if (!m) return '';
  const voce = (nome, v) => (v != null ? voceEf(nome, euro(v)) : '');
  const det = m.dettaglio;
  const apri = det ? '<span class="come-b" data-come="eurm" role="button" tabindex="0" aria-expanded="false">Dettaglio</span>' : '';
  const testo = det ? `<p class="come-t" id="come-eurm" hidden>${vociCosto(det.casa, det.acs, det.sbr, det.riposo)}</p>` : '';
  return schedaEf('en', `Costo di ${MESI_IT[m.mese - 1]}`, euro(m.euro), '', voce('Stima a fine mese', m.stima_euro) + voce(MESI_IT[m.mese_scorso - 1], m.scorso_euro),
    `<div class="nota">${apri}</div>${testo}`);
}
const ICONA_SCARICA = '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 4v11M7 11l5 5 5-5M5 20h14"/></svg>';
const copApprossimato = (d, ...dt) => dt.some(x => x != null && x < d.cop_dt_min);   // stessa soglia del server
// una scheda in cima alla pagina: titolo, numero grande, dettaglio sotto, confronto
const schedaEf = (acc, titolo, numero, unita, sotto, resto, colonne = '') => `<article class="card acc" style="--acc:var(--${acc})"><div class="ch"><span class="et">${titolo}</span></div>
      <div class="val"><div class="n"><span>${numero}</span>${unita ? `<i>${unita}</i>` : ''}</div></div>
      <div class="sub${colonne}">${sotto}</div>${resto}</article>`;
const voceEf = (nome, v) => `<span>${nome} <b>${v}</b></span>`;
const vociCasaAcs = (casa, acs) => voceEf(nomeIntero('casa'), casa) + voceEf(nomeIntero('acs'), acs);
function schedaCop(d, pt) {
  const t = d.tot, cop = v => (v == null ? '—' : num(v, 2));
  const circa = (v, ...dt) => (cop(v) === '—' || !copApprossimato(d, ...dt) ? cop(v) : `~${cop(v)}`);   // «~» se il salto termico e' piccolo: COP approssimato
  return schedaEf('est', 'COP medio', circa(t.cop, t.dt_casa, t.dt_acs), '', vociCasaAcs(circa(t.cop_casa, t.dt_casa), circa(t.cop_acs, t.dt_acs)), rigaConf(d, t.cop, pt.cop, cop, 'su', 0.1));
}
function schedaEnergia(d, pt) {
  const t = d.tot, prezzo = d.prezzo_kwh;
  // nomi brevi: in mezza scheda quelli interi vanno a capo a meta' voce
  const parti = voceEf(NOMI_BREVI.casa, num(t.el_casa)) + voceEf(NOMI_BREVI.acs, num(t.el_acs)) + (t.el_sbr > 0 ? voceEf(NOMI_BREVI.sbr, num(t.el_sbr)) : '') + voceEf('Standby', num(t.el_riposo));
  let costo = '', dettaglio = '';
  if (prezzo > 0) {
    costo = `<span><span class="come-b" data-come="eur" role="button" tabindex="0" aria-expanded="false">Costo stimato</span> <b>${euro(totEl(t) * prezzo)}</b></span>`;
    dettaglio = `<p class="come-t" id="come-eur" hidden>${vociCosto(t.el_casa * prezzo, t.el_acs * prezzo, t.el_sbr > 0 ? t.el_sbr * prezzo : null, t.el_riposo * prezzo)}</p>`;
  }
  return schedaEf('en', 'Energia elettrica', num(totEl(t)), 'kWh', parti + costo, dettaglio + rigaConf(d, totEl(t), totEl(pt), v => `${num(v)} kWh`, 'giu', 1), ' due');
}
function schedaCalore(d, pt) {
  const t = d.tot, tot = t.calore_casa + t.calore_acs, nota = {stimato: ' (stima)', 'in parte': ' (in parte stimato)'}[d.calore] || '';
  return schedaEf('casa', `Calore<span class="lungo"> prodotto</span>${nota}`, num(tot), 'kWh', vociCasaAcs(num(t.calore_casa), num(t.calore_acs)), rigaConf(d, tot, pt.calore_casa + pt.calore_acs, v => `${num(v)} kWh`, '', 1));
}
function schedaOre(d, pt) {
  const t = d.tot, tot = t.ore_casa + t.ore_acs;
  return schedaEf('acs', 'Ore di funzionamento', inOre(tot), 'h', vociCasaAcs(inOre(t.ore_casa), inOre(t.ore_acs)), rigaConf(d, tot, pt.ore_casa + pt.ore_acs, v => `${inOre(v)} h`, '', 0.5));
}
function avvisoDati(d) {
  const cov = d.copertura, bassa = [cov.casa, cov.acs].some(v => v != null && v < 80);
  const nodati = d.giorni.reduce((a, g) => a + g.nodati_min, 0), buchi = nodati > 120;
  if (!bassa && !buchi) return '';
  const parziale = bassa ? `Per il calcolo del COP ho potenza e portata solo per il ${Math.min(cov.casa ?? 100, cov.acs ?? 100)}% del tempo di funzionamento` : '';
  const mancano = !buchi ? '' : bassa ? ` (mancano circa ${durata(nodati)} di dati nel periodo)` : ` Mancano circa ${durata(nodati)} di dati nel periodo`;
  return boxAvviso('Dati incompleti', `${parziale}${mancano}. I valori sono più bassi o meno precisi del reale.`);
}
const CALORE_FRASE = {misurato: 'Il calore è quello misurato dalla pompa.', 'in parte': 'Il calore è misurato dalla pompa; dove il dato manca è stimato.'};
function comeSiCalcola(d) {
  const contatore = d.energia_contatore != null ? ` Contatore della PdC nel periodo: ${num(d.energia_contatore, 1)} kWh.` : '';
  return `<ul class="nota-cv alto"><li><i class="in"></i><span>${CALORE_FRASE[d.calore] || 'Il calore è una stima, non una misura.'} `
    + `<button type="button" class="come-b" data-come="calc" aria-expanded="false">Come si calcola</button></span></li></ul>
  <p class="come-t alto" id="come-calc" hidden>${d.calore === 'stimato' ? 'Il calore si stima così:' : 'Dove non è misurato, il calore si stima così:'} `
    + `portata dell'acqua × differenza di temperatura tra mandata e ritorno × ${num(d.kw_per_lmin_k, 4)} (il risultato è in kW, con la portata in L/min e la temperatura in °C). `
    + `Il COP è il calore prodotto diviso l'energia elettrica assorbita, e si calcola solo quando la pompa lavora (riscaldamento e acqua calda): lo standby non conta. `
    + `Il totale dell'energia elettrica, invece, comprende anche lo standby.${contatore}</p>`;
}
const cardGrafico = (k, titolo, dopo = '') => `<article class="card"><div class="ch"><h2>${titolo}</h2><div class="legg" id="lg-${k}">${legEf(k, null)}</div></div>`
  + `<div id="g-${k}"></div>${dopo}</article>`;
const nota = (icona, testo) => `<li><i class="${icona}"></i>${testo}</li>`;
// il tasto accanto ai periodi col menu dei due file (un popover del browser: si chiude toccando fuori)
function menuEsporta(giorni) {
  const link = (query, nome, sotto) => `<a href="/api/esporta.csv?${query}" download>${ICONA_SCARICA}<span><b>${nome}</b><small>${sotto}</small></span></a>`;
  return `<button type="button" popovertarget="esporta" title="Esporta per Excel" aria-label="Esporta per Excel">${ICONA_SCARICA}</button><div id="esporta" class="exp" popover>`
    + link(`tipo=giorni&giorni=${giorni}`, 'Riepilogo per giorno', giorni === 1 ? 'oggi, una riga' : `${giorni} giorni, una riga al giorno`)
    + `${link('tipo=misure&giorni=7', 'Dati grezzi', 'ultimi 7 giorni, ogni misura')}</div>`;
}
function paginaEfficienza(d) {
  const pt = d.prec ? d.prec.tot : {};
  const ore = d.giorni.length > 0 && orario(d.giorni[0]), bollitore = cardBollitore(d);
  const barre = cardGrafico('en', `Energia e COP ${ore ? 'ora per ora' : 'al giorno'}`,
    `<ul class="nota-cv">${nota('in', ore ? "Sopra la barra il COP, nelle ore con almeno mezz'ora di lavoro." : 'Sopra la barra il COP del giorno.')}</ul>`);
  const curva = cardGrafico('bin', 'COP in base alla temperatura esterna', `
      <ul class="nota-cv">${nota('in', "Un punto = fascia di 2 °C, se la PdC ha lavorato almeno mezz'ora.")}</ul>`);
  const cicli = `<article class="card"><h2>Cicli di funzionamento</h2><div id="cicli">${cicliHtml(d)}</div>
        <ul class="nota-cv">${nota('in', 'Ciclo = lavoro senza pause. Tanti brevi: la PdC parte e si ferma troppo.')}</ul></article>`;
  return `
  ${avvisoConf(d)}${avvisoDati(d)}
  <div class="cards c5">
    ${schedaCop(d, pt)}
    ${schedaCalore(d, pt)}
    ${schedaEnergia(d, pt)}
    ${meseCosto(d.mese)}
    ${schedaOre(d, pt)}
  </div>
  ${notaConf(d)}
  ${comeSiCalcola(d)}
  <div class="grid2 uguali">${barre}${curva}${cicli}${bollitore}</div>`;
}
const GRAFICI_EF = {'g-en': (d, w, tel) => barreGiorni(d.giorni, w, tipici(d), tel), 'g-bin': (d, w, tel) => curvaCop(d.bins, w, tel)};
function disegnaEfficienza(d) {
  EF.d = d;
  const box = $('#eff'), firma = JSON.stringify([d.ora, d.n_giorni, box.clientWidth]);
  if (box.dataset.f === firma) return;
  box.dataset.f = firma; const y0 = window.scrollY; box.innerHTML = paginaEfficienza(d);
  S.comeAperti.forEach(id => apriCome(box, id, true));
  const w0 = box.querySelector('#g-en').clientWidth || 320, tel = w0 < 480, w = tel ? w0 + 15 : w0;   // telefono: i grafici escono dal padding, come in Analisi
  for (const [id, disegno] of Object.entries(GRAFICI_EF)) {
    const el = $(`#${id}`);
    if (!el) continue;
    if (tel) el.style.margin = '0 -6px 0 -9px';
    el.innerHTML = disegno(d, w, tel);
  }
  if (window.scrollY !== y0) window.scrollTo(0, y0);
}
// «Come leggerli» / «Come si calcola»: testo a scomparsa che si ricorda se era aperto
function apriCome(radice, id, apri) {
  const t = radice.querySelector(`#come-${id}`), b = radice.querySelector(`[data-come="${id}"]`);
  if (!t || !b) return;
  t.hidden = !apri; b.classList.toggle('on', apri); b.setAttribute('aria-expanded', apri ? 'true' : 'false');
  apri ? S.comeAperti.add(id) : S.comeAperti.delete(id);
}
document.addEventListener('click', ev => {
  const b = ev.target.closest && ev.target.closest('[data-come]'); if (!b) return;
  apriCome(document, b.dataset.come, b.getAttribute('aria-expanded') !== 'true');
});

function cicliHtml(d) {
  const c = d.cicli, t = tileHtml;
  const media = x => (x == null ? 'nessun ciclo' : `media ${durata(Math.round(x))}`);
  return gruppoTile('c-casa', 'Riscaldamento', t('Cicli', c.casa.n, media(c.casa.media_min)) + t('Brevi', c.casa.brevi, 'sotto 10 min') + sbrinamentiTile(d.sbr))
    + gruppoTile('c-acs', 'Acqua calda', t('Cicli', c.acs.n, media(c.acs.media_min))
      + (d.prezzo_kwh > 0 && c.acs.n > 0 ? t('Costo a ciclo', euro(d.tot.el_acs * d.prezzo_kwh / c.acs.n), 'in media') : '')) + sbrinamentiElenco(d.sbr);
}
// Riquadro «Sbrinamenti» (numero, sotto i kWh): se ce ne sono, al tocco apre l'elenco a scomparsa (stesso meccanismo di «Come si calcola»)
function sbrinamentiTile(s) {
  if (!s || !s.n) return tile('Sbrinamenti', s ? 0 : '—');
  return `<div class="tile" data-come="sbr" role="button" tabindex="0" aria-expanded="false"><small>Sbrinamenti</small>`
    + `<b>${s.n}</b>${s.kwh != null ? `<small>${num(s.kwh, 1)} kWh</small>` : ''}</div>`;
}
function sbrinamentiElenco(s) {
  if (!s || !s.n) return '';
  const gradiC = v => `${num(Math.round(v) + 0, 0)} °C`, quando = t => `${data(t, {day: 'numeric', month: 'short'})} · ${hhmm(t)}`;
  const rigaSbr = x => `<div class="sr"><span>${quando(x.ts)}</span><span>${x.incorso ? 'in corso' : `${x.min} min`}</span><span>${x.kwh != null ? `~${num(x.kwh, 2)}` : '—'}</span>`
    + `<span>${x.esterna != null ? gradiC(x.esterna) : '—'}</span></div>`;
  const v = [s.media_min != null ? `${num(s.media_min, 0)} min` : '', s.kwh != null && s.n ? `~${num(s.kwh / s.n, 2)} kWh` : '',
    s.esterna != null ? gradiC(s.esterna) : ''].filter(Boolean).map(t => `<span class="pill">${t}</span>`);
  const testa = `<div class="tiles"><div class="tile"><span class="mut">Media</span> ${v.join(' ')}</div></div>`;
  return `<div class="come-t sbr" id="come-sbr" hidden>${testa}<div>${s.elenco.map(rigaSbr).join('')}</div></div>`;
}

// Giorni "tipici" (solo con Confronta): per ogni giorno, il consumo normale per il suo freddo. Vuoto se non ce ne sono abbastanza.
const tipici = d => S.confronto && d.tipici && Object.keys(d.tipici).length ? d.tipici : null;
// Cornice comune dei grafici di Efficienza: scala da zero, colonna dei numeri, apertura dell'svg
function cornice(tipo, mx, passi, W, tel, B = 24) {
  const H = 210, R = tel ? 7 : 6, T = 14, ph = H - T - B, sc = scalaNice(0, mx, passi); sc.lo = 0;
  // l'ultima tacca sta sopra il valore più alto, non sotto
  if (sc.tick.at(-1) < sc.hi) sc.tick.push(+(sc.tick.at(-1) + sc.passo).toFixed(6));
  sc.hi = sc.tick.at(-1);
  const L = larghezzaNumeriY(sc, tel) + (tel && tipo === 'en' ? 10 : 0), Y = v => T + ph - v / sc.hi * ph;
  return {H, T, ph, L, pw: W - L - R, sc, Y, apri: `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" data-ef="${tipo}">${grigliaY(sc.tick.filter(v => v >= 0), Y, L, W, R, decimali(sc))}`};
}
// sotto l'asse: il giorno, tutti se sono pochi, altrimenti uno ogni tanto
const conData = (i, n) => n <= 10 || i % Math.ceil(n / 7) === 0;
// linea spezzata sui punti [x, y]; dove un punto manca (null) si stacca
function tracciato(punti) {
  let p = '', prec = false;
  for (const xy of punti) {
    if (xy) p += `${(prec ? 'L' : 'M') + xy[0].toFixed(1)} ${xy[1].toFixed(1)} `;
    prec = !!xy;
  }
  return p;
}
const cerchio = (x, y, r, col) => `<circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="${r}" fill="${col}"/>`;
const testoSvg = (x, y, testo, altro = 'text-anchor="middle"') => `<text x="${x.toFixed(1)}" y="${y}" ${altro}>${testo}</text>`;
// il «tipico» di un giorno sul grafico a barre: trattino e, se il consumo e' oltre il normale, un pallino rosso
function segnoTipico(t, x, bw, y, yt, raggio) {
  const linea = `<line x1="${(x - bw / 2 - 3).toFixed(1)}" x2="${(x + bw / 2 + 3).toFixed(1)}" y1="${yt.toFixed(1)}" y2="${yt.toFixed(1)}" class="tip-l"/>`;
  return linea + (t.sopra ? `<circle cx="${x.toFixed(1)}" cy="${(y - raggio).toFixed(1)}" r="3.2" class="tip-a"/>` : '');
}
function barreGiorni(giorni, W, tip, tel) {
  const n = giorni.length;
  const mx = Math.max(0, ...giorni.map(totEl), ...(tip ? Object.values(tip).map(t => t.el) : []));
  const {H, T, ph, L, pw, sc, Y, apri} = cornice('en', mx, 4, W, tel);
  const bw = Math.min(46, pw / n * 0.7), cx = i => L + pw / n * (i + 0.5);
  const parti = [['el_riposo', COL.riposo], ['el_sbr', COLS.sbr], ['el_acs', COLS.acs], ['el_casa', COLS.casa]];
  const alta = v => v / sc.hi * ph;
  // le fette di un giorno, dal basso: y = dove comincia in alto ciascuna
  const fette = g => { let y = Y(0); return parti.map(([k, c]) => { const h = alta(g[k]); if (h > 0) y -= h; return {k, c, h, y}; }); };
  // etichetta: la linea del tipico o il segmento sotto il dito; sopra la barra il totale e il COP
  const seg = (i, yy) => {
    const g = giorni[i], f = fette(g).find(x => yy >= x.y), t = tip && tip[g.giorno];
    if (t && Math.abs(yy - Y(t.el)) < 7) return [quando(g), [`tipico: ${t.n} giorni a ${num(t.esterna, 0)} °C`]];
    if (f) return [quando(g), [`${num(g[f.k], 1)} kWh`, f.c]];
    const cop = g.cop == null ? [] : [[`COP ${copApprossimato(EF.d, g.dt_casa, g.dt_acs) ? '~' : ''}${num(g.cop, 2)}`]];
    return [quando(g), [`${num(totEl(g), 1)} kWh`], ...cop];
  };
  // la riga del cursore si ferma in cima alla colonna, senza tagliarla
  const cima = i => Y(totEl(giorni[i]));
  EF.en = {xs: giorni.map((_, i) => cx(i)), L, pw, T, seg, cima};
  // l'unità sta in piedi a sinistra dei numeri: sul PC nel margine della scheda
  const ux = tel ? 8 : -5, uy = T + ph / 2;
  const unita = testoSvg(ux, uy, 'kWh', `class="ass" text-anchor="middle" transform="rotate(-90 ${ux} ${uy})"`);
  const barra = (g, i) => {
    let y = Y(0), s = '';
    for (const {c, h, y: su} of fette(g)) {
      if (h <= 0) continue; y = su;
      s += `<rect x="${(cx(i) - bw / 2).toFixed(1)}" y="${y.toFixed(1)}" width="${bw.toFixed(1)}" height="${Math.max(0.5, h).toFixed(1)}" fill="${c}"/>`;
    }
    s = `<g class="pila">${s}</g>`;   // le fette sono dritte: si arrotonda solo la cima della colonna
    const t = tip && tip[g.giorno];
    if (t && Y(t.el) < y && y - Y(t.el) < 15) y = Y(t.el);
    if (t) s += segnoTipico(t, cx(i), bw, y, Y(t.el), n <= 10 ? 17 : 8);
    if (g.cop != null) s += testoSvg(cx(i), (y - 4).toFixed(1), num(g.cop, 1), `text-anchor="middle" class="vt${n > 14 ? ' fitte' : ''}" data-i="${i}"`);
    return s + (conData(i, n) ? testoSvg(cx(i), H - 7, giornoBreve(g)) : '');
  };
  return `${apri}${unita}${giorni.map(barra).join('')}${curEf(T, ph)}</svg>`;
}

// il COP di un modo per fascia di temperatura esterna; il numero sta sopra il punto più alto della fascia e sotto il più basso
function serieFasce(bins, modo, X, Y) {
  const b = bins[modo], altra = bins[modo === 'casa' ? 'acs' : 'casa'];
  if (!b.length) return '';
  const col = COLS[modo], punti = b.map(x => [X((x.da + x.a) / 2), Y(x.cop)]);
  const segni = b.map((x, i) => {
    const [px, py] = punti[i], o = altra.find(y => y.da === x.da);
    const sopra = !o || x.cop > o.cop || (x.cop === o.cop && modo === 'casa');
    const valore = b.length <= 12 ? testoSvg(px, (py + (sopra ? -8 : 15)).toFixed(1), num(x.cop, 1), 'text-anchor="middle" class="vt"') : '';
    return cerchio(px, py, 4, col) + valore;
  }).join('');
  return `<path d="${tracciato(punti)}" fill="none" stroke="${col}" stroke-width="2.2" stroke-linejoin="round"/>${segni}`;
}
// fascia di temperatura e ore di lavoro di ogni modo che ne ha
function etichettaFascia(bins, da) {
  const ore = ['casa', 'acs'].flatMap(m => bins[m].filter(x => x.da === da).map(x => [`${num(x.ore, 1)} h`, COLS[m]]));
  return [da < 0 ? `Fuori da ${da} a ${da + 2} °C` : `Fuori ${da}–${da + 2} °C`, ['lavoro'], ...ore];
}
function curvaCop(bins, W, tel) {
  const tutti = [...bins.casa, ...bins.acs];
  if (!tutti.length) return '<div class="vuoto">Servono più ore di funzionamento per questo grafico.</div>';
  const x0 = Math.min(...tutti.map(b => b.da)), x1 = Math.max(...tutti.map(b => b.a)), mx = Math.max(...tutti.map(b => b.cop));
  const {H, T, ph, L, pw, Y, apri} = cornice('bin', mx, 5, W, tel, 34);
  const X = t => L + (t - x0) / Math.max(1, x1 - x0) * pw;
  const das = [...new Set(tutti.map(b => b.da))].sort((a, b) => a - b);
  EF.bin = {bins: das, xs: das.map(t => X(t + 1)), lab: das.map(t => etichettaFascia(bins, t)), L, pw, T,
    dots: i => ['casa', 'acs'].map(m => { const b = bins[m].find(x => x.da === das[i]); return b ? Y(b.cop) : null; })};
  let assi = '';
  for (let t = Math.ceil(x0 / 2) * 2; t <= x1; t += (x1 - x0 > 20 ? 5 : 2)) assi += testoSvg(X(t), H - 16, `${t}°`, `text-anchor="${X(t) > W - 14 ? 'end' : 'middle'}"`);
  assi += testoSvg(L + pw / 2, H - 2, 'Temperatura esterna', 'text-anchor="middle" class="ass"');
  return `${apri}${assi}${['casa', 'acs'].map(m => serieFasce(bins, m, X, Y)).join('')}${curEf(T, ph, [COLS.casa, COLS.acs])}</svg>`;
}
