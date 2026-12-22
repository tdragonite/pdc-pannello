// ---------- Meteo (riga nella scheda Esterna) ----------
// Icone a tratto, 32x32, nello stesso stile del resto dell'app. Ogni colore e' una variabile CSS (vedi .mt-*).
const NUV = 'd="M10 24a5 5 0 0 1-.5-9.97A7 7 0 0 1 23 13.2 5.4 5.4 0 0 1 22.4 24z"/>';   // il contorno della nuvola, uguale in tutte le icone
const NUV_PIOGGIA = `<path class="mt-n" transform="translate(5 1) scale(.8)" ${NUV}<path class="mt-p" d="M14.4 24.4l-1.2 2.6M19 24.4l-1.2 2.6M23.6 24.4l-1.2 2.6"/>`;
const MT = {
  nuvola: `<path class="mt-n" ${NUV}`,
  nuvolaP: `<path class="mt-n" transform="translate(6.5 7.5) scale(.72)" ${NUV}`,
  nuvolaAlta: `<path class="mt-n" transform="translate(0 -3)" ${NUV}`,
  sole: (cx, cy, r, ray) => `<circle class="mt-s" cx="${cx}" cy="${cy}" r="${r}"/>${[0, 45, 90, 135, 180, 225, 270, 315].map(a => {
    const t = a * Math.PI / 180, c = Math.cos(t), n = Math.sin(t);
    return `<path class="mt-s" d="M${(cx + c * (r + 2.6)).toFixed(1)} ${(cy + n * (r + 2.6)).toFixed(1)}L${(cx + c * (r + 2.6 + ray)).toFixed(1)} ${(cy + n * (r + 2.6 + ray)).toFixed(1)}"/>`;
  }).join('')}`,
  luna: (tr) => `<path class="mt-l" ${tr || ''} d="M23.5 19.5A9 9 0 0 1 12.5 8.5 9 9 0 1 0 23.5 19.5z"/>`,
  gocce: '<path class="mt-p" d="M12 26.2l-1.4 3M17.4 26.2L16 29.2M22.8 26.2l-1.4 3"/>',
  fulmine: '<path class="mt-f" d="M17.6 21.2l-3.4 5h4.4l-2.4 4.6"/>',
};
const ICONE_METEO = {
  sole: MT.sole(16, 16, 5.6, 3.2),
  luna: MT.luna('transform="translate(-.5 .5)"'),
  'sole-nuvola': MT.sole(10.5, 10.5, 3.6, 2.2) + MT.nuvolaP,
  'luna-nuvola': MT.luna('transform="translate(-2.6 -2.5) scale(.74)"') + MT.nuvolaP,
  nuvola: MT.nuvola,
  pioggia: MT.nuvolaAlta + MT.gocce,
  'sole-pioggia': MT.sole(10, 9.5, 3.2, 2) + NUV_PIOGGIA,
  'luna-pioggia': MT.luna('transform="translate(-2 -3) scale(.68)"') + NUV_PIOGGIA,
  temporale: MT.nuvolaAlta + MT.fulmine,
  neve: `${MT.nuvolaAlta}<path class="mt-v" d="M12 26.5v.01M16.5 28.5v.01M21 26.5v.01"/>`,
  nebbia: '<path class="mt-n" d="M7 11h14M5 16h20M9 21h16M7 26h10"/>',
};
const iconaMeteo = (nome, px) => `<svg class="mt-i" viewBox="0 0 32 32" width="${px}" height="${px}" fill="none" stroke-width="1.9" `
  + `stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICONE_METEO[nome] || ICONE_METEO.nuvola}</svg>`;

const gradi = v => v == null ? '—' : `${Math.round(v)}°`;     // gradi interi del meteo
function meteoRiga(m) {
  const el = document.getElementById('e-mt');
  if (!el) return;
  if (!m) { el.hidden = true; chiudiMeteo(); return; }
  el.hidden = false;
  const breve = (m.breve || '').replace(/(\d)–(\d)/g, '$1⁠–⁠$2');
  el.title = m.testo ? m.testo.charAt(0).toUpperCase() + m.testo.slice(1) : '';
  html('e-mt', `${iconaMeteo(m.icona, 26)}<b class="mt-g">${gradi(m.tmin)}–${gradi(m.tmax)}</b>${ 
    breve ? `<span class="mt-pi ${m.livello}">${esc(breve)}</span>` : ''}`);
  if (S.meteoAperto) disegnaPannelloMeteo(m);
}
function pannelloMeteoHtml(m) {
  const righe = (m.ore || []).map(o => {
    const mm = o.mm > 0 ? `${o.mm < 0.1 ? '<0,1' : num(o.mm)} mm` : '';
    const pioggia = o.p === 'certa' ? (mm || 'pioggia') : o.p === 'possibile' ? `possibile${mm ? ` · ${mm}` : ''}` : 'asciutto';
    return `<div class="mt-r ${o.p || 'nessuna'}">${iconaMeteo(o.i || 'nuvola', 20)}<span class="mt-h">${String(o.h).padStart(2, '0')}:00</span><b>${gradi(o.t)}</b>`
      + `<span class="mt-mm">${pioggia}</span></div>`;
  }).join('');
  const MODELLI = {italia_meteo_arpae_icon_2i: 'ICON-2I', ecmwf_ifs025: 'ECMWF'};
  const mod = (m.modelli_nomi || []).map(n => MODELLI[n] || n).join(' + ');
  const agg = m.agg ? hhmm(m.agg) : '';
  return `<div class="eti">${esc(m.giorno)} · ogni 3 ore</div>${righe || '<div class="mt-r"><span class="mt-h">Nessun dettaglio orario</span></div>'}` +
    `<div class="mt-fo"><span>${esc(mod)}${agg ? ` · agg. ${agg}` : ''}</span><span>Dati: <a href="https://open-meteo.com/" target="_blank" rel="noopener">Open-Meteo</a> (CC BY 4.0)</span></div>`;
}
// Pannello sospeso (fuori dalla scheda, cosi' non la allunga): si chiude toccando fuori, con Esc o scorrendo la pagina.
function disegnaPannelloMeteo(m) {
  let p = document.getElementById('mt-pan');
  if (!p) { p = document.createElement('div'); p.id = 'mt-pan'; p.className = 'mt-pan'; document.body.appendChild(p); }
  p.innerHTML = pannelloMeteoHtml(m);
  const ref = document.getElementById('e-mt'); if (!ref) return;
  const r = ref.closest('article').getBoundingClientRect(), sotto = r.bottom + 8;
  posaPannello(p, r, 290, h => sotto + h > window.innerHeight - 90 && r.top - h - 8 > 10 ? r.top - h - 8 : Math.max(10, sotto));
}
function chiudiMeteo() { S.meteoAperto = false; const p = document.getElementById('mt-pan'); if (p) p.remove(); }
document.addEventListener('click', ev => {
  if (ev.target.closest && ev.target.closest('[data-meteo]')) {
    if (S.meteoAperto) return chiudiMeteo();
    if (S.dati && S.dati.meteo) { S.meteoAperto = true; disegnaPannelloMeteo(S.dati.meteo); }
  } else if (S.meteoAperto && !(ev.target.closest && ev.target.closest('#mt-pan'))) chiudiMeteo();
});

// finestre aperte: tocco sull'icona -> pannellino per confermare; «＋ Finestra» per segnarne una a mano
function finRidisegna() { const b = $('#grafici'); if (b) b.dataset.f = ''; carica(); }
async function finInvia(url, corpo) {
  const r = await inviaPost(url, corpo);
  if (!r.ok) { toast(r.errore || 'Non sono riuscito a salvare.', true); return false; }
  return true;
}
const segno = v => (Math.abs(v) < 0.05 ? '' : v > 0 ? '+' : '−');
function testoFinestra(f, info) {
  const ok = f.stato === 'si';
  const bottone = (az, testo) => `<button type="button" class="sec" data-az="${az}">${testo}</button>`;
  const domanda = ok ? (f.manuale ? 'Segnalata da te.' : 'Confermata da te.') : 'Era una finestra aperta?';
  const tasti = ok ? bottone('annulla', f.manuale ? 'Elimina' : 'Togli la conferma') : bottone('si', 'Sì') + bottone('no', 'No');
  const taratura = info.tarato ? `Soglie tarate su ${info.n} risposte.` : `Risposte date: ${info.risposte || 0}<br>Per tarare servono 2 «sì» e 2 «no».`;
  return `<div class="eti">${ok ? 'Finestra aperta' : 'Possibile finestra aperta'}</div>
    ${riga('Orario', `${hhmm(f.da)}–${hhmm(f.a)}`)}
    ${f.calo != null ? riga('Calo di temperatura', `−${num(f.calo, 1)} °C`) : ''}
    ${f.ah != null ? riga('Umidità assoluta', `${segno(f.ah)}${num(Math.abs(f.ah), 1)} g/m³`) : ''}
    <div class="riga rg-az"><span>${domanda}</span>
      <div class="azioni-t" id="fin-az">${tasti}</div></div>
    <div class="mt-fo">${taratura}</div>`;
}
const ESITO_FIN = {si: 'Segnata come finestra aperta.', no: 'Ok, non era una finestra.'};
async function finRispondi(f, az, pannello) {
  const fatto = az === 'annulla' ? await finInvia('/api/finestre/annulla', {da: f.da})
    : await finInvia('/api/finestre/giudica', {da: f.da, a: f.a, calo: f.calo, ah: f.ah, stato: az});
  pannello.remove();
  if (fatto) { finRidisegna(); toast(ESITO_FIN[az] || 'Fatto.'); }
}
function finPannello(ic) {
  const f = ((S.dati || {}).finestre || [])[+ic.dataset.fin]; if (!f) return;
  const p = document.createElement('div'); p.id = 'fin-pan'; p.className = 'mt-pan';
  p.innerHTML = testoFinestra(f, (S.dati || {}).finestre_info || {});
  document.body.appendChild(p);
  const r = ic.getBoundingClientRect(), sotto = window.innerHeight - 70;      // 70: la barra in basso del telefono
  posaPannello(p, r, 280, h => Math.max(10, r.bottom + 8 + h > sotto ? r.top - h - 8 : r.bottom + 8));
  p.addEventListener('click', ev => { const az = ev.target.dataset && ev.target.dataset.az; if (az) finRispondi(f, az, p); });
}
// «Segnala finestra»: apre o chiude la barra con Da/A, dove si puo' anche scegliere con due clic sul grafico
function finApriSegnala() {
  const barra = $('#fin-man'), a = ora();
  $('#fin-da').value = loc(a - 3600); $('#fin-a').value = loc(a); barra.hidden = !barra.hidden;
  if (barra.hidden) { finScegliChiudi(); return; }
  S.finSel = null; S.finScegli = 1; document.body.classList.add('fin-scegli'); finHint();
  barra.scrollIntoView({block: 'center', behavior: 'smooth'});
}
async function finSalva() {
  const da = leggiData('#fin-da'), a = leggiData('#fin-a');
  if (!isFinite(da) || !isFinite(a) || a <= da || a - da > 86400) { toast('Controlla le date: "A" deve venire dopo "Da" (al massimo 24 ore).', true); return; }
  if (!await finInvia('/api/finestre/manuale', {da: Math.floor(da), a: Math.floor(a)})) return;
  $('#fin-man').hidden = true; finScegliChiudi(); finRidisegna(); toast('Finestra segnata.');
}
// un clic sul grafico: prima l'inizio, poi la fine (se vengono al contrario si scambiano)
function finClicGrafico(svg, x) {
  const d = S.dati, t = Math.round((d.da + unita(frazSvg(svg, x)) * (d.a - d.da)) / 60) * 60;
  if (S.finScegli === 1) { S.finSel = [t, t]; S.finScegli = 2; } else { S.finSel = [Math.min(S.finSel[0], t), Math.max(S.finSel[0], t)]; S.finScegli = 1; }
  $('#fin-da').value = loc(S.finSel[0]); $('#fin-a').value = loc(S.finSel[1]); finSelAgg(); finHint();
}
document.addEventListener('click', ev => {
  const t = ev.target;
  if (t.id === 'fin-add') return finApriSegnala();
  if (t.id === 'fin-ok') return finSalva();
  const vecchio = document.getElementById('fin-pan'), ic = t.closest && t.closest('[data-fin]');
  const grafico = S.finScegli && !ic && t.closest && t.closest('#grafici svg[data-id="casa"]');
  if (grafico && S.dati && S.dpag === 'analisi') return finClicGrafico(grafico, ev.clientX);
  if (vecchio && (ic || !(t.closest && t.closest('#fin-pan')))) vecchio.remove();
  if (ic) finPannello(ic);
});
document.addEventListener('change', ev => {
  if (!S.finScegli || (ev.target.id !== 'fin-da' && ev.target.id !== 'fin-a')) return;
  const da = leggiData('#fin-da'), a = leggiData('#fin-a');
  if (isFinite(da) && isFinite(a) && a > da) { S.finSel = [da, a]; S.finScegli = 1; finSelAgg(); finHint(); }
});
// Esc o lo scorrimento della pagina chiudono i pannellini sospesi (meteo e finestra)
function chiudiPannelli() { if (S.meteoAperto) chiudiMeteo(); const v = document.getElementById('fin-pan'); if (v) v.remove(); }
document.addEventListener('keydown', ev => { if (ev.key === 'Escape') chiudiPannelli(); });
window.addEventListener('scroll', chiudiPannelli, {passive: true});

