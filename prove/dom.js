// pagina finta comune a pagine.js e interazioni.js: jsdom, dati di confronto.py, orologio fermo
const fs = require('fs'), {JSDOM, VirtualConsole} = require('jsdom');
const ORA = 1768471200000;
function apri(web, dati, via, {largo, misure, errore, post}) {
  const vc = new VirtualConsole().on('jsdomError', e => errore(e.message + ' ' + (e.detail?.stack || e.detail?.message || '').split('\n')[0])).on('error', e => errore(String(e)));
  const dom = new JSDOM(fs.readFileSync(web + '/index.html', 'utf8').replace(/<script src[^>]*><\/script>/, '').replace('{{dati0}}', ''),
    {url: 'http://pdc.test/#/' + via, runScripts: 'outside-only', pretendToBeVisual: true, virtualConsole: vc});
  const w = dom.window, D = w.Date;
  w.Date = class extends D { constructor(...a) { if (a.length) super(...a); else super(ORA); } static now() { return ORA; } };
  w.matchMedia = () => ({matches: largo, addEventListener() {}, addListener() {}});
  w.scrollTo = () => {}; w.ResizeObserver = class { observe() {} disconnect() {} };
  for (const [k, v] of Object.entries(misure)) Object.defineProperty(w.HTMLElement.prototype, k, {get: () => v});
  const risposta = (u, d) => ({ok: d !== undefined, status: d === undefined ? 404 : 200, redirected: false, url: u, headers: {get: () => null}, text: async () => JSON.stringify(d), json: async () => structuredClone(d)});
  w.fetch = async (u, o) => {
    const p = new URL(u, 'http://pdc.test').pathname;
    if (post && o?.method === 'POST') { post(p, o.body); return risposta(u, {ok: true, messaggio: 'fatto'}); }
    return risposta(u, Object.entries(dati).find(([k]) => k.split('{')[0] === p)?.[1]);
  };
  return {w, avvia: () => w.eval(fs.readFileSync(web + '/app.js', 'utf8'))};
}
module.exports = {apri, leggi: f => JSON.parse(fs.readFileSync(f))};
