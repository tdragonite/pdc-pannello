// HTML di ogni pagina (e dopo i click su lucchetti ed editor) con dati finti e orologio fermo, per il confronto prima/dopo del JS.
//   python3 prove/confronto.py prima.json web-prima
//   NODE_PATH=<cartella con jsdom>/node_modules node prove/pagine.js web-prima prima.json prima.html
// Rifare dopo la modifica e usare diff. Gli spazi tra i tag e nelle classi non contano.
const fs = require('fs'), {apri, leggi} = require('./dom');
const [web, risp, out] = process.argv.slice(2);
const dati = leggi(risp);
const azioni = {'dashboard': ['#b-lock', '#b-lock'], 'impostazioni/registro': ['[data-log="1"]'], 'dispositivi/installatore': ['#b-lock-fsv', '[data-fsv-mod]', '[data-fsv-conf]', '[data-fsv-annulla]', '[data-reg-mod]', '[data-reg-annulla]', '[data-boost-apri]', '[data-boost-annulla]', '[data-boost-apri]', '#b-lock-fsv']};
const vie = ['dashboard', 'analisi', 'efficienza', 'dispositivi', 'dispositivi/regolazioni', 'dispositivi/installatore', 'impostazioni', 'impostazioni/collegamenti',
  'impostazioni/avvisi', 'impostazioni/integrazioni', 'impostazioni/accesso', 'impostazioni/dati', 'impostazioni/registro', 'changelog', 'changelog/plugin'];
(async () => {
  let s = '';
  for (const largo of [true, false]) for (const via of vie) {
    const errori = [], {w, avvia} = apri(web, dati, via, {largo, misure: {clientWidth: 1000, offsetWidth: 1000, clientHeight: 600, offsetHeight: 100}, errore: e => errori.push(e)});
    avvia();
    await new Promise(r => setTimeout(r, 120));
    s += `\n===== ${via} ${largo ? 'largo' : 'stretto'}\n${errori.join('\n')}\n` + w.document.body.innerHTML.replace(/></g, '>\n<');
    for (const sel of azioni[via] || []) {
      const el = w.document.querySelector(sel); if (el) el.click(); await new Promise(r => setTimeout(r, 20));
      s += `\n--- ${sel} ${el ? '' : 'MANCA'}\n` + w.document.body.innerHTML.replace(/></g, '>\n<');
    }
    w.close();
  }
  fs.writeFileSync(out, s.replace(/class="([^"]*) "/g, 'class="$1"').replace(/(class=&quot;[^&]*) &quot;/g, '$1&quot;').replace(/ &quot;&gt;/g, '&quot;&gt;')
    .replace(/\s+(?=&lt;|<)/g, '').replace(/(&gt;|>)\s+/g, '$1').replace(/<|&lt;/g, '\n$&')); process.exit(0);
})();
