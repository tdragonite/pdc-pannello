// ---------- Aggiornamento a caldo ----------
function aggiornamentoHtml(a) {
  const cosa = (a.parti || []).map(p => esc(p.titolo)).join(', ');
  if (a.stato === 'applicabile') {
    return `<p class="agg-ok"><b>È pronta la versione ${esc(a.versione_disco)}</b> (cambiato: ${cosa}).<br>Si applica subito, <b>senza fermare la raccolta dei dati</b>.</p><div class="azioni">`
      + `<button type="button" id="agg-applica">Applica aggiornamento</button></div>`;
  }
  if (a.stato === 'riavvio') {
    const perche = `${cosa ? `Cambiato: ${cosa}.<br>` : ''}La raccolta dei dati continua finché non riavvii il pannello (da RunWisp: Stop, poi Start).${a.messaggio ? `<br>${esc(a.messaggio)}` : ''}`;
    return boxAvviso(`Per la versione ${esc(a.versione_disco)} serve il riavvio completo`, perche);
  }
  if (a.stato === 'errore') return boxAvviso('Controllo non riuscito', esc(a.messaggio || 'Non riesco a controllare.'));
  return `<p class="agg-ok">Il pannello è aggiornato (versione ${esc(a.versione)}). Quando sostituisci il file, qui compare cosa è cambiato e se si può applicare a caldo.</p>`;
}
async function aggCarica() {
  const box = $('#agg-corpo'); if (!box || box.dataset.occupato) return;
  try {
    const r = await leggiJson('/api/aggiornamento'); if (!r) return;
    box.innerHTML = aggiornamentoHtml(await r.json());
  } catch { box.textContent = 'Non riesco a controllare gli aggiornamenti.'; }
}
setInterval(() => { if (S.pagina === 'impostazioni' && !S.sub && !document.hidden) aggCarica(); }, 20000);
// bottone disattivato mentre lavora; se il pannello non risponde lo dice
async function conBottone(b, lavoro, nonRisponde = 'Server non raggiungibile') {
  b.disabled = true;
  try { await lavoro(); } catch { toast(nonRisponde, true); }
  b.disabled = false;
}
const NON_RISPONDE = 'Il pannello non risponde: riprova fra qualche secondo';
async function aggApplica(b) {
  const box = $('#agg-corpo'); box.dataset.occupato = '1'; b.disabled = true;
  try {
    const r = await inviaPost('/api/aggiornamento/applica', {});
    if (r.ok) { toast(r.messaggio || 'Aggiornato'); setTimeout(() => location.reload(), 900); return; }
    toast(r.messaggio || 'Non è stato possibile aggiornare', true);
  } catch { toast(NON_RISPONDE, true); }
  delete box.dataset.occupato; aggCarica();
}
function resetForm(aperto) {
  const f = $('#rst-form'); if (!f) return;
  f.hidden = !aperto;
  if (!aperto) { $('#rst-parola').value = ''; $('#rst-pw').value = ''; $('#rst-msg').textContent = ''; }
}
async function resetVai(b) {
  const msg = $('#rst-msg'); b.disabled = true; msg.textContent = '';
  try {
    const r = await inviaPost('/api/database/reset', {conferma: $('#rst-parola').value, password: $('#rst-pw').value});
    if (r.ok) { toast(r.messaggio || 'Fatto'); setTimeout(() => location.reload(), 1500); return; }
    msg.textContent = r.messaggio || 'Non è stato possibile.'; toast(msg.textContent, true);
  } catch { toast(NON_RISPONDE, true); }
  b.disabled = false;
}
function mostraErrori(errori) {
  Object.entries(errori).forEach(([k, m]) => { const el = document.querySelector(`[data-e="${k}"]`); if (el) { el.textContent = punto(m); mostraCampo(el); } });
  toast('Controlla i campi in rosso', true);
}
async function salvaImpostazioni() {
  const r = await inviaPost('/api/impostazioni/salva', {modifiche: S.mod});
  document.querySelectorAll('.err').forEach(x => x.textContent = '');
  if (r.errori) return mostraErrori(r.errori);
  if (!r.ok) return toast(r.errore || 'Non salvato', true);
  toast(r.riavvio ? 'Salvato. Gli intervalli nuovi valgono dal prossimo riavvio.' : 'Salvato!');
  S.sporco = false; S.ricarica = true; await carica();
}
async function ricaricaPlugin() {
  const r = await inviaPost('/api/plugin/ricarica', {});
  toast(r.ok ? `Plugin riletti: ${r.plugin}` : 'Non riuscito', !r.ok);
  S.sporco = false; S.ricarica = true; await carica();
}
async function cambiaPassword() {
  const r = await inviaPost('/api/impostazioni/password', {utente: $('#p-ut').value, attuale: $('#p-at').value, nuova: $('#p-nu').value});
  const msg = $('#pw-msg'); msg.textContent = r.messaggio ? punto(r.messaggio) : ''; msg.className = `msg ${r.ok ? 'ok' : 'bad'}`;
  if (r.ok) { $('#p-at').value = ''; $('#p-nu').value = ''; }
}
document.addEventListener('keydown', ev => {
  if ((ev.key !== 'Enter' && ev.key !== ' ') || !ev.target.matches('[role="button"]:not(button)')) return;
  ev.preventDefault();
  ev.target.dispatchEvent(new MouseEvent('click', {bubbles: true}));
});
async function prova(url, corpo) {
  const r = await inviaPost(url, corpo); toast(r.messaggio || 'Fatto', !r.ok);
}
// i tasti della pagina Impostazioni: id -> cosa fa (riceve il tasto)
const TASTI_IMP = {
  'agg-ricontrolla': aggCarica,
  'agg-applica': aggApplica,
  'rst-apri': () => resetForm(true),
  'rst-annulla': () => resetForm(false),
  'rst-vai': resetVai,
  'b-agg': () => { S.ricarica = false; carica(); toast('Stato aggiornato'); },
  'b-annulla': () => { S.sporco = false; S.ricarica = true; disegnaImpostazioni(S.dati); },
  'b-salva': b => conBottone(b, salvaImpostazioni),
  'b-prova': b => conBottone(b, () => prova('/api/impostazioni/telegram-prova', {})),
  'b-push': b => conBottone(b, cambiaPush),
  'b-push-prova': b => conBottone(b, () => prova('/api/push/prova', {endpoint: iscrizione.endpoint})),
  'plg-ricarica': b => conBottone(b, ricaricaPlugin),
  'b-pw': b => conBottone(b, cambiaPassword),
};
async function azioniImpostazioni(e) {
  const fai = Object.hasOwn(TASTI_IMP, e.target.id) && TASTI_IMP[e.target.id];
  if (fai) await fai(e.target);
}

// ---------- dati e tempo reale ----------
function finestra() {
  if (S.pagina === 'impostazioni') return {da: 0, a: 0, live: false};
  if (S.pagina === 'dispositivi' || S.pagina === 'efficienza') return {da: 0, a: 0, live: true};
  if (S.range === 'custom' && S.custom) return {da: S.custom.da, a: S.custom.a, live: false};
  const a = S.fine || ora();   // S.fine: fine della finestra quando ci si e' spostati indietro nel tempo (vuoto = in diretta)
  return {da: a - (S.range === '6h' ? 6 : 24) * 3600, a, live: !S.fine};
}
function urlDati() {
  const w = finestra();
  if (S.pagina === 'impostazioni') return '/api/impostazioni';
  if (S.pagina === 'dispositivi') return '/api/dispositivi';
  if (S.pagina === 'efficienza') return `/api/efficienza?giorni=${RANGE_EFF[S.rangeEff] || 7}${S.confronto ? '&confronta=1' : ''}`;
  if (S.pagina === 'analisi') return `/api/analisi?da=${w.da}&a=${w.a}&n=${Math.max(120, Math.min(400, Math.round(($('#pagina').clientWidth || 800) / 3)))}`;
  return `/api/dashboard?da=${w.da}&a=${w.a}`;
}
// La finestra della Dashboard (6h/24h) si scrive anche in un cookie: cosi' il server puo' mettere i dati giusti dentro la pagina.
function ricordaFinestra() {
  try { document.cookie = `pdc_r=${S.range};path=/;max-age=31536000;samesite=lax${location.protocol === 'https:' ? ';secure' : ''}`; } catch { /* niente */ }
}
// La Dashboard arriva gia' dentro la pagina (blocco #dati0): si disegna subito, senza aspettare il giro dei dati. Solo in diretta e sulla finestra salvata.
function datiIniziali() {
  const el = $('#dati0'); if (!el) return false;
  let d = null; try { d = JSON.parse(el.textContent); } catch { /* niente */ }
  el.remove();
  if (!d || !d.dati || S.pagina !== 'dashboard' || S.fine || d.r !== S.range) return false;
  S.dati = d.dati; S.dpag = 'dashboard'; S.off = S.dati.ora - Math.floor(Date.now() / 1000); S.fetchedAt = Date.now();
  disegna();
  return true;
}
let caricando = false;
async function carica() {
  if (S.pagina === 'changelog') return;  // pagina fissa: niente da caricare
  if (caricando) { S.ripeti = true; return; }
  caricando = true;
  const pag = S.pagina;
  try {
    const r = await leggiJson(urlDati()); if (!r) return;
    // se lo script del pannello e' stato aggiornato mentre la pagina era aperta, si ricarica da sola (una volta sola, per evitare giri a vuoto)
    const nuova = r.headers.get('X-Pdc-Build');
    if (nuova && window.BUILD && nuova !== window.BUILD) {
      let gia = null; try { gia = sessionStorage.getItem('pdc_build'); } catch { /* niente */ }
      if (gia !== nuova) { try { sessionStorage.setItem('pdc_build', nuova); } catch { /* niente */ } location.reload(); return; }
    }
    if (!r.ok) throw new Error(`risposta ${r.status}`);      // errore del server: restano a schermo gli ultimi dati buoni
    const dati = await r.json();
    if (pag !== S.pagina) return;
    S.dati = dati; S.dpag = pag; S.off = S.dati.ora - Math.floor(Date.now() / 1000); S.fetchedAt = Date.now();
    disegna();
  } catch {
    $('#dot').className = 'dot bad'; $('#agg').textContent = 'Server non raggiungibile';
  } finally {
    caricando = false;
    if (S.ripeti) { S.ripeti = false; carica(); }
  }
}
let attesa = null;
const presto = () => { clearTimeout(attesa); attesa = setTimeout(() => { if (!document.hidden && finestra().live) carica(); }, S.pagina === 'dashboard' ? 400 : 3000); };

let flusso = null, ultimoMsg = 0;
// Safari chiude il canale in tempo reale (EventSource) quando la scheda dorme o la rete cambia, e spesso non lo riapre da solo:
// lo si riapre a mano (dopo un errore, al ritorno sulla scheda, quando torna la rete, o se per 45 s non arriva piu' nulla).
function collega() {
  if (!window.EventSource) return;
  if (flusso) { try { flusso.close(); } catch { /* niente */ } flusso = null; }
  const es = new EventSource('/api/flusso');
  flusso = es; ultimoMsg = Date.now();
  const vivo = () => { ultimoMsg = Date.now(); };
  es.addEventListener('ciao', () => { vivo(); S.sse = true; statoDati(); });
  es.addEventListener('ping', vivo);
  es.addEventListener('dati', () => { vivo(); presto(); });
  es.addEventListener('anomalia', () => { vivo(); carica(); });
  es.onerror = () => {
    S.sse = false; statoDati();
    if (es.readyState === 2) setTimeout(() => { if (flusso === es) collega(); }, 3000);  // chiuso del tutto: il browser non riprova
  };
}
function controllaFlusso() {
  if (!window.EventSource) return;
  if (!flusso || flusso.readyState === 2 || Date.now() - ultimoMsg > 45000) collega();
}

// cambio di indirizzo (#/pagina/scheda): pagina nuova, oppure solo un'altra scheda
function cambiaIndirizzo() {
  const [p, sub = ''] = leggiHash();
  if (p in TITOLI && p !== S.pagina) { S.pagina = p; S.sub = sub; mostraPagina(); carica(); return; }
  if (p !== S.pagina || sub === S.sub) return;
  S.sub = sub;
  if (p === 'impostazioni') vistaImp();
  else if (p === 'changelog') vistaChangelog();
  else if (S.dati) { const b = $('#dsp'); if (b) b.dataset.h = ''; disegna(); }
}
// barra dei modi o curva climatica sotto il puntatore: mostra il loro tooltip e torna true
function tooltipSotto(e) {
  const cv = e.target.closest && e.target.closest('#curva svg'); if (!cv) togliTipCurva();
  if (e.target.closest && e.target.closest('#tlw')) tooltipTimeline(e);
  else if (cv) tooltipCurva(e);
  else return false;
  return true;
}
function muoviPunt(e) {
  if (spostaMuovi(e) || zoomaMuovi(e) || dita.size > 1 || tooltipSotto(e)) return;
  const t = $('#tip'); if (t) t.hidden = true;
  if (!muoviCursore(e)) togliCursore();
}
// mouse, dita e trackpad sui grafici
function ascoltaPuntatore() {
  // i movimenti si elaborano una volta per fotogramma (l'ultimo di ogni dito), non a ogni evento: il browser ne manda anche piu' di uno per fotogramma
  const inCoda = new Map();
  document.addEventListener('pointermove', e => {
    if (!inCoda.size) requestAnimationFrame(() => { const l = [...inCoda.values()]; inCoda.clear(); l.forEach(muoviPunt); });
    inCoda.set(e.pointerId, e);
  });
  document.addEventListener('pointerdown', e => { spostaGiu(e); zoomaGiu(e); if (dita.size <= 1 && !tooltipSotto(e)) muoviCursore(e); });
  for (const ev of ['pointerup', 'pointercancel']) document.addEventListener(ev, e => { spostaSu(); zoomaSu(e); });
  document.addEventListener('pointerleave', togliCursore);
  document.addEventListener('wheel', zoomaRuota, {passive: false});
  for (const ev of ['gesturestart', 'gesturechange', 'gestureend']) document.addEventListener(ev, zoomaGesto, {passive: false});
  document.addEventListener('dblclick', e => { if (S.zoom && sulGrafico(e)) { S.zoom = null; disegna(); togliCursore(); } });
}
function ascoltaModuli() {
  document.addEventListener('input', segnaModifica); document.addEventListener('change', segnaModifica);
  document.addEventListener('click', e => {
    if (!(e.target.closest && e.target.closest('#imp') && e.target.tagName === 'BUTTON')) return;
    azioniImpostazioni(e).catch(() => { toast('Server non raggiungibile', true); e.target.disabled = false; });
  });
}
function ridimensiona() {
  if (!S.dati || S.pagina === 'dashboard') return;
  const b = $('#grafici') || $('#eff'); if (b) b.dataset.f = '';
  disegna();
}
// quando ricaricare i dati e tenere vivo il canale in tempo reale
function ascoltaTempo() {
  setInterval(() => { if (!document.hidden && finestra().live) carica(); }, 60000);   // scheda nascosta: niente carico, al ritorno si ricarica da sola (visibilitychange)
  setInterval(statoDati, 15000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) { controllaFlusso(); if (finestra().live) carica(); } });
  window.addEventListener('pageshow', controllaFlusso); window.addEventListener('online', controllaFlusso);
  setInterval(controllaFlusso, 10000);
}
function avvia() {
  costruisci();
  mostraPagina();
  window.addEventListener('hashchange', cambiaIndirizzo);
  ascoltaPuntatore();
  ascoltaModuli();
  let rid = null;
  window.addEventListener('resize', () => { clearTimeout(rid); rid = setTimeout(ridimensiona, 250); });
  if (S.range === 'custom' && conPeriodo()) { $('#custom').hidden = false; if (S.custom) { $('#c-da').value = loc(S.custom.da); $('#c-a').value = loc(S.custom.a); } }
  ricordaFinestra();
  if (!datiIniziali()) carica();
  collega();
  ascoltaTempo();
}
avvia();
})();
