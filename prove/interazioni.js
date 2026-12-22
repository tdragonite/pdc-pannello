// clicca tutto e passa il dito sui grafici: un registro di cosa succede, da confrontare prima/dopo
//   NODE_PATH=<cartella con jsdom>/node_modules node prove/interazioni.js web-prima prima.json prima.txt   (poi cmp tra prima e dopo)
const fs = require('fs'), {apri, leggi} = require('./dom');
const [web, risp, out] = process.argv.slice(2);
const dati = leggi(risp);
const vie = ['dashboard', 'analisi', 'efficienza', 'dispositivi', 'dispositivi/installatore', 'impostazioni', 'impostazioni/avvisi', 'impostazioni/integrazioni', 'impostazioni/accesso', 'impostazioni/dati', 'impostazioni/registro', 'changelog', 'changelog/plugin'];
const norma = h => h.replace(/\s+/g, ' ').replace(/> </g, '><').replace(/ (?=["<])/g, '').replace(/ &quot;/g, '&quot;');
(async () => {
  const log = [];
  for (const largo of [true, false]) for (const via of vie) {
    const lw = largo ? 1000 : 360;
    const {w, avvia} = apri(web, dati, via, {largo, misure: {clientWidth: lw, offsetWidth: lw, clientHeight: 600, offsetHeight: 100},
      errore: e => log.push('ERRORE ' + e), post: (p, corpo) => log.push('POST ' + p + ' ' + corpo)});
    const doc = w.document;
    w.confirm = t => { log.push('CONFERMA ' + t); return true; };
    w.Element.prototype.scrollIntoView = () => {}; w.Element.prototype.setPointerCapture = () => {};
    w.Element.prototype.getBoundingClientRect = () => ({left: 0, top: 0, width: 1000, height: 300, right: 1000, bottom: 300, x: 0, y: 0});
    w.SVGElement.prototype.getBBox = () => ({x: 0, y: 0, width: 80, height: 12});
    w.SVGElement.prototype.getComputedTextLength = () => 80;
    const pausa = (ms = 25) => new Promise(r => setTimeout(r, ms));
    avvia(); await pausa(120);
    let ultimo = '';
    const nota = che => { const h = norma(doc.body.innerHTML); if (h === ultimo) { log.push(che + ' ='); return; }
      const a = new Set(ultimo.split('><')); log.push(che + ' ' + h.split('><').filter(x => !a.has(x)).join('><').slice(0, 4000)); ultimo = h; };
    log.push('===== ' + via + (largo ? ' largo' : ' stretto')); ultimo = norma(doc.body.innerHTML);
    const ev = (el, tipo, x = 0, y = 0, extra = {}) => { const e = new w.MouseEvent(tipo, {bubbles: true, cancelable: true, clientX: x, clientY: y});
      for (const [k, v] of Object.entries({pointerId: 1, pointerType: 'touch', ...extra})) Object.defineProperty(e, k, {value: v}); el.dispatchEvent(e); };
    const grafici = () => [...doc.querySelectorAll('#grafici svg[data-id], #eff svg[data-ef], #tlw, #curva svg, #grafici g[data-fin]')];
    for (let i = 0; i < grafici().length && i < 14; i++) for (const x of [60, 333, 650, 990]) { const el = grafici()[i]; if (!el) break; ev(el, 'pointermove', x, 150); await pausa(30); nota(`muovi ${i} ${x}`); }
    ev(doc.body, 'pointerleave'); nota('esci');
    const g = () => doc.querySelector('#grafici svg[data-id="casa"]');
    if (g()) {
      const segna = doc.querySelector('#fin-add');
      if (segna) { segna.click(); nota('segnala'); for (const x of [700, 300]) { ev(g(), 'click', x, 100); await pausa(); nota('clic grafico ' + x); } doc.querySelector('#fin-ok')?.click(); await pausa(); nota('salva finestra'); }
      for (const dy of [-120, -120, 120]) { const e = new w.WheelEvent('wheel', {bubbles: true, cancelable: true, deltaY: dy, clientX: 500, ctrlKey: true}); g().dispatchEvent(e); await pausa(60); nota('rotella ' + dy); }
      ev(g(), 'pointerdown', 500, 100); ev(g(), 'pointermove', 700, 102); await pausa(60); ev(g(), 'pointerup', 700, 102); await pausa(60); nota('trascina');
      ev(g(), 'pointerdown', 300, 100, {pointerId: 1}); ev(g(), 'pointerdown', 600, 100, {pointerId: 2}); ev(g(), 'pointermove', 100, 100, {pointerId: 1}); await pausa(60);
      ev(g(), 'pointerup', 100, 100, {pointerId: 1}); ev(g(), 'pointerup', 600, 100, {pointerId: 2}); await pausa(60); nota('pizzico');
      ev(g(), 'dblclick', 500, 100); await pausa(60); nota('doppio');
    }
    const sel = 'button, [data-come], [data-fin], [data-meteo], [role=button], #imp summary, #dsp summary, a.lnk';
    for (let i = 0; i < 90; i++) {
      const el = doc.querySelectorAll(sel)[i]; if (!el) break;
      const nome = `${el.tagName} ${el.id} ${[...el.attributes].filter(a => a.name.startsWith('data-')).map(a => a.name + '=' + a.value).join(' ').slice(0, 60)}`;
      el.click(); await pausa(); nota(`clic ${i} ${nome}`);
      const campo = doc.querySelector('[data-fsv-val],[data-reg-val],[data-boost-val]');
      if (campo) { campo.value = campo.tagName === 'SELECT' ? campo.options[campo.options.length - 1].value : '47'; campo.dispatchEvent(new w.Event('change', {bubbles: true}));
        doc.querySelector('[data-fsv-conf],[data-reg-conf],[data-boost-conf]')?.click(); await pausa(); nota('conferma campo'); }
    }
    w.close();
  }
  fs.writeFileSync(out, log.join('\n') + '\n'); process.exit(0);
})();
