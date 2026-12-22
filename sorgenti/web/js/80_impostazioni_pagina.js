function controllo(c) {
  const id = idCampo(c);
  let ctl;
  if (c.tipo === 'bool') ctl = `<label class="sw"><input type="checkbox" id="${id}" data-k="${c.chiave}" ${c.valore ? 'checked' : ''}><span></span></label>`;
  else if (c.tipo === 'scelta') ctl = `<select id="${id}" data-k="${c.chiave}">${
    c.opzioni.map(([v, t]) => `<option value="${esc(v)}" ${v === c.valore ? 'selected' : ''}>${esc(t)}</option>`).join('')}</select>`;
  else if (c.tipo === 'segreto') ctl = `<input type="password" id="${id}" data-k="${c.chiave}" autocomplete="new-password" placeholder="${c.impostato ? '•••••• impostato' : 'non impostato'}">`;
  else if (c.tipo === 'lungo') ctl = `<textarea id="${id}" data-k="${c.chiave}" rows="${Math.min(7, Math.max(2, String(c.valore).split('\n').length + 1))}" `
    + `spellcheck="false">${esc(c.valore)}</textarea>`;
  else if (c.tipo === 'int' || c.tipo === 'float') ctl = `<input type="text" inputmode="decimal" id="${id}" data-k="${c.chiave}" value="${esc(String(c.valore).replace('.', ','))}">`;
  else ctl = `<input type="${c.tipo === 'ora' ? 'time' : 'text'}" id="${id}" data-k="${c.chiave}" value="${esc(c.valore)}" `
    + `class="${/_id$/.test(c.chiave) ? 'mono' : ''}" autocapitalize="none" autocorrect="off" spellcheck="false">`;
  return ctl;
}
function campoHtml(c) {
  const h = c.aiuto ? `<small class="aiuto">${esc(c.aiuto)}</small>` : '';
  const corto = ['bool', 'scelta', 'int', 'float', 'ora'].includes(c.tipo);
  return `<div class="campo ${corto ? 'in' : 'lg'}"><label for="${idCampo(c)}">${esc(c.et)}</label>${controllo(c)}${h}${erroreCampo(c)}</div>`;
}
// Righe delle impostazioni degli Avvisi, come quelle del Registro: barretta colorata, titolo, spiegazione, controlli a destra
const campoSolo = c => `<span class="campo in cs">${controllo(c)}${erroreCampo(c)}</span>`;
const rigaImp = (colore, titolo, sotto, stato, az, attr) => voce({cl: `imp c-${colore}`, titolo, sotto, stato, az, attr});
const campiPer = (d, ...chiavi) => chiavi.map(k => d.sezioni.flatMap(s => s.campi).find(c => c.chiave === k));
// [colore, parola] dello stato di un collegamento
function statoTelegram(t) { return !t.abilitato ? ['no', 'Spento'] : t.problema || t.messaggio ? ['bad', 'Da controllare'] : ['ok', 'Attivo']; }
const statoNetatmo = n => !n.configurato ? ['no', 'Non configurato'] : n.messaggio ? ['bad', 'Problema'] : ['ok', 'OK'];
function canaliHtml(d) {
  const t = d.stato.telegram, [abilita] = campiPer(d, 'telegram.abilitato');
  const [colore, stato] = statoTelegram(t), guasto = colore === 'bad';
  const sotto = guasto ? esc(t.problema || t.messaggio) : t.ultimo_ok ? `Ultimo avviso ${fa(t.ultimo_ok)}.` : 'Nessun avviso ancora.';
  return `<article class="card"><div class="ch"><h2>Canali</h2></div>
    ${rigaImp(colore, 'Telegram', punto(sotto), stato, `<button type="button" class="sec piccolo" id="b-prova" title="Usa i valori già salvati: salva prima.">Prova</button>${campoSolo(abilita)}`)}
    ${rigaImp('no', 'Questo dispositivo', 'Si attiva dispositivo per dispositivo.', 'Spento',
      '<button type="button" class="sec piccolo" id="b-push">Attiva</button><button type="button" class="sec piccolo" id="b-push-prova" hidden>Prova</button>',
      'id="riga-push"')}</article>`;
}
function consegnaHtml(d) {
  const campo = k => campiPer(d, `avvisi.${k}`)[0], notte = k => campo(`silenzio_notturno.${k}`);
  return riquadro('consegna', 'Consegna', `<p class="nota-sez">Valgono per Telegram e per le notifiche.</p>
    ${rigaImp('acs', 'Silenzio notturno', 'Di notte gli avvisi arrivano senza suoneria.', '', `${campoSolo(notte('attivo'))}dalle ${campoSolo(notte('da'))} alle ${campoSolo(notte('a'))}`)}
    ${rigaImp('acs', 'Promemoria', 'Se un’anomalia resta aperta, si ripete ogni tot ore. 0 = mai.', '', `${campoSolo(campo('promemoria_ore'))}ore`)}
    ${rigaImp('acs', 'Limite all’ora', 'Oltre questo numero alcuni avvisi saltano e te lo dico.', '', campoSolo(campo('max_messaggi_ora')))}
    ${rigaImp('acs', 'Riepilogo del mattino', 'Ogni giorno, come è andato ieri.', '', `${campoSolo(campo('riepilogo_mattina.attivo'))}alle ${campoSolo(campo('riepilogo_mattina.ora'))}`)}
    <div class="lista-allarmi altre"><details class="allarme"><summary><span class="t">Altre opzioni</span><span class="d">Errori gravi e riepilogo della notte.</span></summary>
      <div class="campi">${[notte('anche_errori'), notte('oscillazione_gradi')].map(campoHtml).join('')}</div></details></div>`);
}

// Riquadri collassabili: lo stato aperto/chiuso si ricorda per ogni riquadro (per il primo di ogni tab, aperto di partenza)
const IMP_APERTI = {stato: true};   // aperti di partenza: lì si vede se qualcosa non va
const impAperti = () => ({...IMP_APERTI, ...ls.get('imp_aperti', {})});
const impRicorda = (id, aperto) => ls.set('imp_aperti', {...impAperti(), [id]: aperto});
// riquadro che si chiude: parte chiuso e ricorda cosa apri. La testata puo' essere piu' di un titolo
function pieghevole(id, testata, corpo, classe) {
  const m = impAperti(), ap = id in m ? m[id] : false;
  return `<details class="card ${classe} riq" data-id="${id}" ${ap ? 'open' : ''}><summary>${testata}</summary><div class="riq-c">${corpo}</div></details>`;
}
const riquadro = (id, titolo, corpo, classe = 'imp') => pieghevole(id, `<h2>${esc(titolo)}</h2>`, corpo, classe);
document.addEventListener('toggle', e => { const t = e.target;
  if (t.classList && t.classList.contains('riq') && t.dataset.id) {
  const m = impAperti();
  if (t.open !== (t.dataset.id in m ? m[t.dataset.id] : false)) impRicorda(t.dataset.id, t.open);
  } }, true);
// mostra un campo (per esempio con un errore): apre i riquadri che lo contengono e passa al tab giusto
function mostraCampo(el) {
  let n = el; while ((n = n.closest && n.closest('details'))) { n.open = true; n = n.parentElement; }
  const g = el.closest('.imp-tab'); if (g && g.hidden) location.hash = `#/impostazioni${g.dataset.t === 'stato' ? '' : `/${g.dataset.t}`}`;
}
// riga che si apre: la testata è una riga come quelle degli Avvisi; aperto/chiuso si ricorda
const rigaApri = (id, titolo, corpo, colore = 'acs', stato) =>
  `<details class="riq riga-a" data-id="${id}" ${impAperti()[id] ? 'open' : ''}><summary>${rigaImp(colore, esc(titolo), undefined, stato)}</summary><div class="riq-c">${corpo}</div></details>`;
const scheda = (titolo, righe, tasto = '') => `<article class="card"><div class="ch"><h2>${titolo}</h2>${tasto}</div>${righe}</article>`;
// ---------- Impostazioni > Integrazioni (plugin) ----------
const PLG_STATO = {attivo: ['ok', 'Attivo'], spento: ['no', 'Spento'], errore: ['bad', 'Errore']};
const statoPlugin = p => PLG_STATO[p.stato] || ['no', esc(p.stato)];
function pluginRighe(p) {
  const base = p.base || location.origin;      // l'indirizzo pubblico, se è scritto in config.json
  const rotte = p.rotte.map(r => `<span class="cv"><span class="val-c">${esc(base + r)}</span>`
    + `<button type="button" class="copia" data-copia="${esc(base + r)}" aria-label="Copia l'indirizzo">Copia</button></span>`).join('<br>');
  return [
    p.messaggio ? riga('Stato', esc(p.messaggio)) : '',
    p.errore ? boxAvviso('Problema', esc(p.errore), 'errore') : '',
    riga('File', `<span>${esc(p.file)}${SEP}<small class="mut">${p.versione ? `versione ${esc(p.versione)}${SEP}` : ''}${esc(p.sha)}</small></span>`),
    p.rotte.length ? riga('Indirizzi pubblici', rotte) : '',
    p.rotte.length ? riga('Richieste', `<span>${num(p.richieste, 0)}${SEP}<small class="mut">ultima ${fa(p.ultima)}</small></span>`) : '',
  ].join('');
}
function pluginRiquadro(s) {
  const p = s.plugin;
  return rigaApri(`s-${s.id}`, s.titolo, `${s.nota ? `<p class="nota-sez">${esc(s.nota)}</p>` : ''}<div class="righe plg">${pluginRighe(p)}</div>
      ${s.campi.length ? `<div class="campi">${s.campi.map(campoHtml).join('')}</div>` : ''}`, ...statoPlugin(p));
}
// Stato e contatore dei plugin si aggiornano da soli (ogni 5 s, solo se guardi la scheda Integrazioni): si rifanno le righe e il badge,
// mai i campi, cosi' quello che stai scrivendo e le righe aperti restano com'erano.
let plgOccupato = false;
async function plgAggiorna() {
  if (plgOccupato || document.hidden || S.pagina !== 'impostazioni' || S.sub !== 'integrazioni') return;
  plgOccupato = true;
  try {
    const r = await leggiJson('/api/plugin/stato');      // solo i plugin, non tutte le impostazioni
    if (!r || !r.ok || S.sub !== 'integrazioni') return;
    const d = await r.json();
    d.sezioni.filter(x => x.tab === 'integrazioni' && x.plugin).forEach(x => {
      const det = document.querySelector(`#imp details.riq[data-id="s-${x.id}"]`); if (!det) return;
      const righe = det.querySelector('.righe.plg'), testa = det.querySelector('summary .voce'), sel = window.getSelection && window.getSelection();
      if (righe && !(sel && !sel.isCollapsed && righe.contains(sel.anchorNode))) {      // non toccare un testo che stai selezionando
        const nuovo = pluginRighe(x.plugin);
        if (righe.innerHTML !== nuovo) righe.innerHTML = nuovo;
      }
      const [colore, stato] = statoPlugin(x.plugin);
      testa.className = `voce imp c-${colore}`; testa.querySelector('em').innerHTML = stato;
    });
  } catch { /* al prossimo giro */ } finally { plgOccupato = false; }
}
setInterval(plgAggiorna, 5000);
function pluginTab(d) {
  const lista = d.sezioni.filter(s => s.tab === 'integrazioni');
  return scheda('Integrazioni', `<p class="nota-sez">Le integrazioni sono file nella cartella <code>plugin</code>, accanto a <code>pdc_pannello.py</code>: `
    + `si aggiungono e si aggiornano senza toccare il pannello.
      Un plugin nuovo parte spento; un errore dentro un plugin non ferma mai il pannello. `
      + `Dopo aver cambiato un file premi «Ricarica i plugin».${lista.length ? '' : '<br><b>Nessun plugin trovato.</b>'}</p>${lista.map(pluginRiquadro).join('')}`,
  '<button type="button" class="sec piccolo" id="plg-ricarica">Ricarica i plugin</button>');
}
// Notifiche push di questo dispositivo (a mostrarle pensa sw.js). Il permesso va chiesto subito nel tocco: chiave e iscrizione si preparano prima.
const PUSH = 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window;   // su iPhone solo dalla Home
const daBase64 = s => Uint8Array.from(atob(s.replace(/-/g, '+').replace(/_/g, '/')), c => c.charCodeAt(0));
let swPush = null, iscrizione = null, chiavePush = '';
function mostraPush() {
  const b = $('#b-push'); if (!b) return;
  b.textContent = iscrizione ? 'Disattiva' : 'Attiva';
  $('#b-push-prova').hidden = !iscrizione;
  const r = $('#riga-push'); r.classList.toggle('c-ok', !!iscrizione); r.classList.toggle('c-no', !iscrizione); r.querySelector('em').textContent = iscrizione ? 'Attivo' : 'Spento';
}
async function preparaPush() {
  mostraPush();
  if (!PUSH || chiavePush) return;
  try {
    await navigator.serviceWorker.register('/sw.js');
    swPush = await navigator.serviceWorker.ready;
    iscrizione = Notification.permission === 'granted' ? await swPush.pushManager.getSubscription() : null;
    const r = await leggiJson('/api/push/chiave'); if (!r) return;
    chiavePush = (await r.json()).chiave || '';
  } catch { /* senza service worker il tasto spiega cosa fare al tocco */ }
  mostraPush();
}
async function cambiaPush() {
  if (!PUSH) return toast('Su iPhone le notifiche funzionano solo dal pannello aggiunto alla Home: Condividi → Aggiungi alla schermata Home', true);
  if (!swPush || !chiavePush) return toast('Le notifiche non sono disponibili: ricarica la pagina', true);
  let r;
  if (iscrizione) {
    r = await inviaPost('/api/push/togli', {endpoint: iscrizione.endpoint});
    await iscrizione.unsubscribe(); iscrizione = null;
  } else {
    if (await Notification.requestPermission() !== 'granted') return toast('Notifiche non permesse: si cambiano nelle impostazioni del dispositivo', true);
    const nuova = await swPush.pushManager.subscribe({userVisibleOnly: true, applicationServerKey: daBase64(chiavePush)});
    r = await inviaPost('/api/push/iscrivi', nuova.toJSON());
    if (r.ok) iscrizione = nuova; else await nuova.unsubscribe();
  }
  toast(r.messaggio, !r.ok);
  mostraPush();
}
const campoTesto = (id, et, tipo, extra = '') => `<div class="campo lg"><label for="${id}">${et}</label><input id="${id}" type="${tipo}" ${extra}></div>`;
function formPassword(utente, minimo) {
  return `<div class="campi">
      ${campoTesto('p-ut', 'Utente', 'text', `autocomplete="username" value="${esc(utente || '')}" autocapitalize="none"`)}
      ${campoTesto('p-at', 'Password attuale', 'password', 'autocomplete="current-password"')}
      ${campoTesto('p-nu', `Nuova password (almeno ${minimo} caratteri)`, 'password', 'autocomplete="new-password"')}</div>
      <div class="azioni"><button type="button" class="sec" id="b-pw">Cambia password</button><small class="msg" id="pw-msg"></small></div>`;
}
const NOTA_RESET = 'Cancella <b>tutti i dati raccolti</b> (storico, grafici, anomalie) e riparte da zero. Restano le impostazioni, la password e i collegamenti.<br>'
  + 'Prima di cancellare il pannello fa una <b>copia di sicurezza</b> nella cartella dei backup (<code>prima-del-reset-…db</code>); se la copia non riesce, non cancella niente. '
  + 'Si rimette con <code>python pdc_pannello.py ripristina</code>.';
function formReset() {
  return `<p class="nota-sez">${NOTA_RESET}</p>
        <div class="azioni"><button type="button" class="sec pericolo" id="rst-apri">Azzera il database…</button></div>
        <div id="rst-form" hidden><div class="campi">
          ${campoTesto('rst-parola', 'Per confermare scrivi RESETTA', 'text', 'autocomplete="off" autocapitalize="characters"')}
          ${campoTesto('rst-pw', 'La tua password', 'password', 'autocomplete="current-password"')}</div>
          <div class="azioni"><button type="button" class="pericolo" id="rst-vai">Sì, cancella tutto</button><button type="button" class="sec" id="rst-annulla">Annulla</button>`
      + `<small class="msg" id="rst-msg"></small></div></div>`;
}
// i riquadri delle sezioni di una scheda; fai = come si disegna il riquadro
function sezioniTab(d, tab, fai = rigaApri) {
  const stati = {telegram: statoTelegram(d.stato.telegram), netatmo: statoNetatmo(d.stato.netatmo)};
  const corpo = s => `${s.nota ? `<p class="nota-sez">${esc(s.nota)}</p>` : ''}
      <div class="campi">${s.campi.map(campoHtml).join('')}</div>
      ${s.id === 'stazione' ? `<p class="nota-sez" id="stz-st">${esc(d.stato.stazione || '')}</p>` : ''}`;
  return d.sezioni.filter(s => s.tab === tab && !s.propria).map(s => fai(`s-${s.id}`, s.titolo, corpo(s), ...(stati[s.id] || []))).join('');
}
function allarmiHtml(d) {
  const righe = d.allarmi.map(a => `
    <details class="allarme"><summary><span class="t">${esc(a.titolo)}</span><span class="d">${esc(a.descrizione)}</span></summary>
      <div class="campi">${[...a.campi, ...campiPer(d, ...a.soglie)].map(campoHtml).join('')}</div></details>`).join('');
  return `<p class="nota-sez">Tocca un avviso per cambiarne le soglie o spegnerlo. Valgono per Telegram e per le notifiche.</p><div class="lista-allarmi">${righe}</div>`;
}
const tastoTesta = (id, testo) => `<button type="button" class="sec piccolo" id="${id}">${testo}</button>`;
function paginaImpostazioni(d) {
  const tab = (nome, corpo, nascosta = true) => `<div class="imp-tab" data-t="${nome}"${nascosta ? ' hidden' : ''}>${corpo}</div>`;
  return [
    tab('stato', `<article class="card" id="agg"><div class="ch"><h2>Aggiornamento</h2>${tastoTesta('agg-ricontrolla', 'Controlla')}</div>`
      + `<div id="agg-corpo" class="agg-corpo">Controllo…</div></article>
      ${riquadro('stato', 'Stato', `<div class="righe" id="imp-stato">${statoImpostazioni(d.stato)}</div><div class="azioni-t">${tastoTesta('b-agg', 'Aggiorna')}</div>`)}`, false),
    tab('collegamenti', scheda('Collegamenti', sezioniTab(d, 'collegamenti'))),
    tab('avvisi', `${canaliHtml(d)}${riquadro('allarmi', 'Quando avvisarti', allarmiHtml(d))}${consegnaHtml(d)}${sezioniTab(d, 'avvisi', (id, titolo, corpo) => riquadro(id, titolo, corpo))}`),
    tab('integrazioni', pluginTab(d)),
    tab('accesso', scheda('Accesso', rigaApri('password', 'Utente e password', formPassword(d.utente, d.password_min)) + sezioniTab(d, 'accesso'))),
    tab('dati', scheda('Dati', sezioniTab(d, 'dati') + rigaApri('reset', 'Azzera il database', formReset(), 'bad'))),
    '<div class="barra-salva" id="barra" hidden><span id="barra-t">Modifiche non salvate</span>'
      + '<button type="button" class="sec" id="b-annulla">Annulla</button><button type="button" id="b-salva">Salva</button></div>',
  ].join('');
}
function disegnaImpostazioni(d) {
  const box = $('#imp'); if (!box) return;
  const stato_ = $('#imp-stato'); if (stato_) stato_.innerHTML = statoImpostazioni(d.stato);
  const stazione = $('#stz-st'); if (stazione) stazione.textContent = d.stato.stazione || '';   // riga di stato della stazione meteo vicina
  if (box.dataset.pronto && (S.sporco || !S.ricarica)) return;            // non cancellare quello che stai scrivendo
  S.ricarica = false; box.dataset.pronto = '1';
  box.innerHTML = paginaImpostazioni(d);
  S.mod = {}; S.sporco = false;
  preparaPush();
  vistaImp();
  aggCarica();
}

function segnaModifica(e) {
  const k = e.target.dataset && e.target.dataset.k; if (!k) return;
  S.mod[k] = e.target.type === 'checkbox' ? e.target.checked : e.target.value;
  S.sporco = true; $('#barra').hidden = false;
  const er = document.querySelector(`[data-e="${k}"]`); if (er) er.textContent = '';
}
