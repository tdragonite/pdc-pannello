// ---------- Changelog ----------
// Una voce per ogni versione, la piu' recente in alto; le sotto-versioni stanno nella versione madre.
// Ogni riga: [tipo, titoletto, frase]  con tipo n = Novità, m = Migliorato, s = Sistemato. Una frase sola.
const CL_TIPI = {n: 'Novità', m: 'Migliorato', s: 'Sistemato'};
const CL = {breve: [], versioni: []};   // riempito da costruisci.py con sorgenti/changelog.json
const CL_IC = {server: '☁', euro: '€', refresh: '↻', ora: '◷', tipici: '≈', avviso: '!', sbr: '❄',
  login: '🔑', plugin: '🧩', reg: '✎', boost: '⚡', indietro: '⇤', fin: '▣', webhook: '⇄'};

const clRiga = r => rigaImp({n: 'ok', m: 'acs', s: 'en'}[r[0]], esc(r[1]), esc(r[2]), CL_TIPI[r[0]]);   // una riga del Changelog (Pannello e Plugin)
// una versione: la testata (numero, etichette, titolo, data) e le sue righe
function clVersione(c, {attuale = '', quando, prima = ''}) {
  const data = quando ? `<span class="cl-d">${esc(quando)}</span>` : '';
  const bollino = attuale ? `<span class="pill en">${attuale}</span>` : '';
  return `<section class="cl-v${attuale ? ' att' : ''}"><div class="cl-h">${prima}<span class="cl-n">${esc(c.v)}</span>${bollino}<span class="cl-ti">${esc(c.titolo)}</span>${data}</div>`
    + `<div class="righe">${c.righe.map(clRiga).join('')}</div></section>`;
}
function disegnaChangelogPannello() {
  const versioni = lista => lista.map((c, k) => clVersione(c, {quando: c.quando, attuale: lista === recenti && k === 0 ? 'Attuale' : ''})).join('');
  const recenti = CL.versioni.slice(0, 3), prima = CL.versioni.slice(3).filter(c => !c.antico), antiche = CL.versioni.filter(c => c.antico);
  const punto_ = b => `<div class="cl-bi">${CL_IC[b[0]] ? `<span class="cl-ic">${CL_IC[b[0]]}</span>` : iconaMeteo(b[0], 22)}<span><b>${esc(b[1])}</b> ${esc(b[2])}</span></div>`;
  return `<div class="cl-breve"><div class="eti">In breve</div>${CL.breve.map(punto_).join('')}</div><div class="cl-tl">${versioni(recenti)}`
    + `<details class="cl-vecchie"><summary>Versioni precedenti</summary>${versioni(prima)}<div class="eti">Le prime versioni</div>${versioni(antiche)}</details></div>`;
}

// Changelog: due tab, Pannello (qui sopra) e Plugin (la cronologia che ogni plugin dichiara nel suo file, dall'API)
let clDati = null;
const dataIt = d => { const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(d || ''); return m ? `${+m[3]} ${MESI_IT[+m[2] - 1]} ${m[1]}` : ''; };
const vuotoCl = testo => `<div class="card vuoto">${testo}</div>`;
function filtriPlugin(plug, filtro) {
  const voci = [['', 'Tutti'], ...plug.map(p => [p.nome, p.titolo])];
  return `<div class="filtri cl-filtro">${voci.map(([k, t]) => `<button data-clp="${esc(k)}" class="${k === filtro ? 'on' : ''}">${esc(t)}</button>`).join('')}</div>`;
}
function disegnaChangelogPlugin() {
  if (!clDati) return vuotoCl('Carico…');
  const plug = clDati.plugin || [];
  if (!plug.length) return vuotoCl('Nessun plugin con una cronologia. Un plugin la dichiara con la lista <code>CHANGELOG</code> nel suo file.');
  const filtro = plug.some(p => p.nome === S.clPlugin) ? S.clPlugin : '';
  const voci = plug.filter(p => !filtro || p.nome === filtro).flatMap(p => p.changelog.map(c => ({p, c})));
  voci.sort((a, b) => (b.c.data || '').localeCompare(a.c.data || ''));   // stabile: a pari data resta l'ordine del plugin
  const corpo = voci.map(({p, c}) => clVersione(c, {
    attuale: c.v === p.versione ? 'Installato' : '', quando: c.data && dataIt(c.data), prima: filtro ? '' : `<span class="pill up">${esc(p.titolo)}</span>`,
  })).join('');
  return `${scorrevole(filtriPlugin(plug, filtro))}<div class="cl-tl">${corpo}</div>`;
}
function vistaChangelog() {
  const plugin = S.sub === 'plugin';
  const tabs = subTabs('changelog', [['', 'Pannello'], ['plugin', 'Plugin']], plugin ? 'plugin' : '', 'cl-tabs');
  const prima = $('#pagina .scorri'), x = prima ? prima.scrollLeft : 0;
  $('#pagina').innerHTML = `<div class="changelog">${tabs}${plugin ? disegnaChangelogPlugin() : disegnaChangelogPannello()}</div>`;
  const fila = $('#pagina .scorri'); if (fila) { fila.scrollLeft = x; segnaScorri(fila); }
  window.scrollTo(0, 0);
  if (plugin && !clDati) caricaChangelogPlugin();
}
async function caricaChangelogPlugin() {
  try {
    const r = await leggiJson('/api/plugin/changelog'); if (!r) return;
    clDati = r.ok ? await r.json() : {plugin: []};
  } catch { clDati = {plugin: []}; }
  if (S.pagina === 'changelog' && S.sub === 'plugin') { const y = window.scrollY; vistaChangelog(); window.scrollTo(0, y); }
}
document.addEventListener('click', e => {
  const b = e.target.closest && e.target.closest('button[data-clp]');
  if (!b || S.pagina !== 'changelog') return;
  S.clPlugin = b.dataset.clp; vistaChangelog();
});

