// ---------- Impostazioni > Registro ----------
const TAB_IMP = [['', 'Stato'], ['collegamenti', 'Collegamenti'], ['avvisi', 'Avvisi'], ['integrazioni', 'Integrazioni'], ['accesso', 'Accesso'], ['dati', 'Dati'], ['registro', 'Registro']];
function vistaImp() {
  const tab = $('#imp-tabs'); if (!tab) return;
  const cur = TAB_IMP.some(([k]) => k === S.sub) ? S.sub : '';
  const prima = tab.querySelector('.scorri'), x = prima ? prima.scrollLeft : 0;
  tab.innerHTML = scorrevole(subTabs('impostazioni', TAB_IMP, cur));
  tab.querySelector('.scorri').scrollLeft = x;
  const reg = cur === 'registro';
  const att = tab.querySelector('a.on'); if (att && att.scrollIntoView) att.scrollIntoView({inline: 'nearest', block: 'nearest'});
  segnaScorri(tab.querySelector('.scorri'));
  $('#imp').hidden = reg; $('#reg').hidden = !reg;
  document.querySelectorAll('#imp .imp-tab').forEach(g => { g.hidden = g.dataset.t !== (cur || 'stato'); });
  if (reg) caricaRegistro();
}
// Impostazioni > Registro: gli avvisi (predefinito) oppure il log del programma
const tastoRegistro = (log, nome) => `<button type="button" class="sec" data-log="${log}">${nome}</button>`;
// il nome del servizio resta solo nel titolo; il corpo JSON della risposta non si mostra
function dettaglio(testo, titolo) {
  const t = testo.replace(/\s*\{.*$/s, ''), [, da, resto] = t.match(/^([^:]+): (.*)$/s) || [];
  return da && titolo.includes(da) ? resto : t;
}
function voceAvviso(v) {
  const inCorso = v.min == null;
  let colore = 'acs', titolo = esc(v.titolo), sotto, stato;
  if (!v.livello) titolo += ` <span>· ${inCorso ? 'in corso' : durata(v.min)}</span>`;   // sbrinamento
  else {
    colore = !inCorso ? 'ok' : v.livello === 'errore' ? 'bad' : 'en';
    stato = inCorso ? 'In corso'
      : `Rientrato ${stessoGiorno(v.ts, v.fine) ? `alle ${hhmm(v.fine)}` : `il ${dm(v.fine)}`}, dopo ${durata(v.min)}`;
    sotto = punto(esc(dettaglio(v.testo, v.titolo)));
  }
  return voce({cl: `c-${colore}`, prima: `<time>${hhmm(v.ts)}</time>`, titolo, sotto, stato});
}
function disegnaAvvisi(d) {
  $('#reg').innerHTML = `<article class="card"><div class="ch"><h2>Avvisi degli ultimi ${d.giorni} giorni</h2><div class="azioni-t">${tastoRegistro('1', 'Log')}</div>`
    + `</div>${perGiorno(d.voci, voceAvviso) || '<div class="vuoto">Niente da segnalare.</div>'}</article>`;
}
async function caricaRegistro() {
  const box = $('#reg'); if (!box) return;
  try {
    const log = S.log, r = await leggiJson(log ? '/api/registro?righe=150' : '/api/storico'); if (!r) return;
    const d = await r.json(); if (log !== S.log) return;   // scheda cambiata mentre si leggeva
    if (log) { S.reg = d; disegnaRegistro(); } else disegnaAvvisi(d);
  } catch { box.innerHTML = '<article class="card"><div class="vuoto">Non riesco a leggere il registro: il pannello non risponde.</div></article>'; }
}
const pesoTxt = b => b >= 1e6 ? `${num(b / 1e6, 1)} MB` : `${num(b / 1e3, 0)} KB`;
const righeRegistro = d => d.righe.filter(r => !S.solo || ['WARNING', 'ERROR', 'CRITICAL'].includes(r.livello));   // con «Solo avvisi ed errori» spuntato
// «gg/mm hh:mm:ss LIVELLO messaggio» -> [tutto, giorno, orario, messaggio]; le righe di un errore lungo restano come sono
const RIGA_LOG = /^(\d\d\/\d\d) (\d\d:\d\d:\d\d) \w+ ([\s\S]*)$/;
function voceLog(r) {
  const [, , alle = '', msg = r.testo] = r.testo.match(RIGA_LOG) || [];
  const colore = r.livello === 'WARNING' ? 'en' : ['ERROR', 'CRITICAL'].includes(r.livello) ? 'bad' : 'no';
  return voce({cl: `log c-${colore}`, prima: `<time>${alle}</time>`, titolo: esc(msg)});
}
function statoBackup(d) {
  if (!d.backup_attivo) return 'spento';
  const dove = d.backup_bucket ? `nel bucket${d.backup_copie ? ` · ${d.backup_copie} in attesa` : ''}` : `${d.backup_copie} copie`;
  const ultimo = d.backup_ts ? `${esc(dataLunga(d.backup_ts))} · ${dove}` : 'ancora nessuno';
  return ultimo + (d.backup_errore ? ` · <b>NON riuscito ${esc(dataLunga(d.backup_errore))}</b>` : '');
}
const coloreBackup = d => (d.backup_errore ? 'bad' : d.backup_attivo && d.backup_ts ? 'ok' : 'no');
const giornoLog = r => (r.testo.match(RIGA_LOG) || [])[1] || '';
function disegnaRegistro() {
  const box = $('#reg'), d = S.reg; if (!box || !d) return;
  const righe = perGiorno(righeRegistro(d), voceLog, giornoLog) || '<div class="vuoto">Nessuna riga da mostrare.</div>';
  const sc = box.querySelector('.reg-log'), inFondo = !sc || sc.scrollTop + sc.clientHeight >= sc.scrollHeight - 24;
  box.innerHTML = `<article class="card"><div class="ch"><h2>Registro del pannello</h2>
      <div class="azioni-t">${tastoRegistro('', 'Avvisi')}<button type="button" class="sec" id="reg-agg">Aggiorna</button><button type="button" class="sec" id="reg-copia">Copia</button></div></div>
    ${rigaImp('no', 'File del registro', pesoTxt(d.log_byte))}
    ${rigaImp(coloreBackup(d), 'Ultimo backup', statoBackup(d))}
    <label class="reg-filtro"><input type="checkbox" id="reg-solo" ${S.solo ? 'checked' : ''}> Solo avvisi ed errori</label>
    <div class="reg-log" tabindex="0">${righe}</div>
    <p class="nota f reg-fine">Ultime ${d.righe.length} righe di <code>pdc_pannello.log</code>. I token e le password vengono nascosti, `
      + `ma controlla comunque prima di incollare il testo in giro.</p></article>`;
  const n = box.querySelector('.reg-log'); if (n && inFondo) n.scrollTop = n.scrollHeight;
}
document.addEventListener('click', async e => {
  const t = e.target; if (!t.closest) return;
  const scheda = t.closest('[data-log]');
  if (scheda) { S.log = !!scheda.dataset.log; caricaRegistro(); return; }
  if (t.closest('#reg-agg')) { caricaRegistro(); return; }
  if (t.closest('#reg-copia')) {
    const d = S.reg; if (!d) return;
    const ok = await copiaTesto(righeRegistro(d).map(r => r.testo).join('\n'));
    toast(ok ? 'Registro copiato' : 'Non riesco a copiare', !ok);
  }
});
document.addEventListener('change', e => { if (e.target && e.target.id === 'reg-solo') { S.solo = e.target.checked; disegnaRegistro(); } });
setInterval(() => { if (S.pagina === 'impostazioni' && S.sub === 'registro' && !document.hidden) caricaRegistro(); }, 15000);

