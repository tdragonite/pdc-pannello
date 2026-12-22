const logoImg = (d, nome, alt, cls = '') => {
  const u = d.loghi && d.loghi[nome];
  return u ? `<img class="dev-logo lg-${esc(nome)} ${cls} ${d.loghi_bianchi ? 'bianco' : ''}" src="${esc(u)}" alt="${esc(alt)}">` : '';
};
function logoTitolo(d) {
  const el = document.getElementById('c-et'); if (!el) return;
  const u = d.loghi && d.loghi.smarther, k = `${u || ''}|${d.loghi_bianchi}`;
  if (el.dataset.k === k) return;
  el.dataset.k = k;
  el.innerHTML = u ? `Casa · <img class="logo-et ${d.loghi_bianchi ? 'bianco' : ''}" src="${esc(u)}" alt="Smarther">` : 'Casa · Smarther';
}
// dove nel testo c'e' la parola "Netatmo", se l'utente ha il suo logo lo mostro al posto della scritta
function conLogo(d, testo) {
  const u = d.loghi && d.loghi.netatmo, t = esc(testo);
  return u ? t.replace(/Netatmo/g, `<img class="nel-testo ${d.loghi_bianchi ? 'bianco' : ''}" src="${esc(u)}" alt="Netatmo">`) : t;
}
// riga di dato: barretta di stato, nome a sinistra, valore (ed eventuale tasto) a destra
const dato = (colore, titolo, valore, tasto = '') => voce({cl: `imp dato c-${colore}`, titolo, az: `<span class="dato-v">${valore}</span>${tasto}`});
function rigaDisp(r, d) {
  let v;
  if (r.v == null) v = '<span class="mut">—</span>';
  else if (r.k === 'd') v = esc(dataLunga(r.v));
  else if (r.k === 'b') v = `<span class="pill ${esc(r.cls)}">${esc(r.v)}</span>`;
  else if (r.k === 'l') v = `<span class="marca-riga">${logoImg(d, r.logo, r.v, 'in-riga') || esc(r.v)}${r.nota ? `<span class="mut con">${conLogo(d, r.nota)}</span>` : ''}</span>`;
  else if (r.k === 'c') v = `<span class="cv"><span class="val-c">${esc(r.v)}</span>`
    + `<button type="button" class="copia" data-copia="${esc(r.v)}" title="Copia" aria-label="Copia ${esc(r.et)}">Copia</button></span>`;
  else v = esc(r.v);
  return dato((r.k === 'b' && BARRA[r.cls]) || 'no', esc(r.et).replace(/Wi-Fi/g, 'Wi\u2011Fi'), `${v}${r.nota && r.k !== 'l' ? `<small class="mut nota-r">${esc(r.nota)}</small>` : ''}`);
}
function schedaDisp(s, d) {
  const marca = logoImg(d, s.loghi[0], s.marca) || `<span class="dev-marca">${esc(s.marca)}</span>`;
  return pieghevole(`disp-${esc(s.titolo)}`, `<div class="dev-head">
      <div class="dev-id">${marca}<div><h2>${esc(s.titolo)}</h2><small class="mut">${conLogo(d, s.sotto)}</small></div></div>
      <div class="dev-st"><span class="pill ${esc(s.stato.cls)}">${esc(s.stato.testo.toUpperCase())}</span><small class="mut">ultimo dato ${s.ultimo_dato ? fa(s.ultimo_dato) : 'mai'}</small></div>
    </div>`,
    s.gruppi.map(g => `<section class="dev-gr"><h3 class="eti">${esc(g.titolo)}</h3>${g.righe.map(r => rigaDisp(r, d)).join('')}</section>`).join(''), 'dev');
}
const TAB_DISP = [['', 'Dispositivi'], ['installatore', 'Regolazioni']];
const tabsDisp = () => subTabs('dispositivi', TAB_DISP, S.sub === 'installatore' ? 'installatore' : '');
document.addEventListener('toggle', e => {
  const g = e.target && e.target.dataset && e.target.dataset.fsv; if (!g) return;
  if (e.target.open) S.fsvAperti.add(g); else S.fsvAperti.delete(g);
}, true);
// ---- impostazioni installatore: lettura, cronologia e modifica (lucchetto di 30 s, poi matita, poi conferma) ----
// la matita ✎ sulla riga: attiva solo con le modifiche sbloccate e da casa
const bottoneMatita = (attr, sbl, occ, aria, titolo) => `<button type="button" class="matita" ${attr} ${sbl && !occ && !S.fuori ? '' : 'disabled'} `
  + `aria-label="${aria}" title="${S.fuori ? 'Solo dal tunnel SSH' : sbl ? titolo : 'Prima sblocca le modifiche'}">✎</button>`;
// stato degli editor per ciascuno (fsv, reg, boost): Mod = cosa è aperto, Val = valore scritto, Err = messaggio, Occ = invio in corso
const EDITOR = ['fsv', 'reg', 'boost'];
// chiude gli editor aperti nella scheda Regolazioni (FSV, regolazione, boost): se ne tiene aperto uno alla volta
const chiudiUno = k => { S[`${k}Mod`] = null; S[`${k}Err`] = ''; };
function chiudiEditor() { EDITOR.forEach(chiudiUno); }
const lockFsv = lucchetto(() => { chiudiEditor(); ridisegnaInstallatore(); });
function ridisegnaInstallatore() { if (S.dati && S.pagina === 'dispositivi' && S.sub === 'installatore') disegnaDispositivi(S.dati); }
function trovaFsv(id) { const i = S.dati && S.dati.installatore; if (!i) return null; for (const g of i.gruppi) { const r = g.righe.find(x => x.id === id); if (r) return r; } return null; }
const bottoniEditor = (k, conferma) => `<div class="fe-b"><button type="button" class="sec piccolo" data-${k}-annulla ${S[`${k}Occ`] ? 'disabled' : ''}>Annulla</button>`
  + `<button type="button" class="piccolo cambia" data-${k}-conf ${S[`${k}Occ`] ? 'disabled' : ''}>${S[`${k}Occ`] ? 'Invio…' : conferma}</button></div>`;
const righeEditor = ([et, val]) => `<div class="fe-r"><span class="mut">${et}</span>${val}</div>`;
const editor = (k, titolo, righe, note, conferma) => `<div class="fsv-edit"><div class="fe-t">${titolo}</div>
  ${righe.map(righeEditor).join('')}
  ${note}
  ${S[`${k}Err`] ? boxAvviso('Da controllare', esc(S[`${k}Err`]), 'errore') : ''}
  ${bottoniEditor(k, conferma)}</div>`;
const noteEditor = note => note.filter(Boolean).map(n => `<small class="mut">${n}</small>`).join('');
const erroreEditor = (k, m) => { S[`${k}Err`] = m; lockFsv.arma(); ridisegnaInstallatore(); };
const confermato = testo => { lockFsv.arma(); return window.confirm(testo); };
const numero = s => Number(String(s).replace(',', '.'));     // «21,5» o «21.5» -> 21.5 (NaN se non e' un numero)
// campo del valore nuovo: elenco di scelte [[valore, testo]] oppure numero intero
const campoScelta = (k, nome, voci) => `<select data-${k}-val aria-label="${nome}">${
  voci.map(([v, t]) => `<option value="${esc(v)}" ${String(v) === String(S[`${k}Val`]) ? 'selected' : ''}>${t}</option>`).join('')}</select>`;
const campoNumero = (k, nome, unita, lo, hi) => `<input type="number" inputmode="numeric" step="1"${lo == null ? '' : ` min="${lo}" max="${hi}"`} `
  + `data-${k}-val value="${esc(S[`${k}Val`])}" aria-label="${nome}"> <span class="mut">${esc(unita)}</span>`;
function editorFsv(r) {
  const nome = `Nuovo valore di ${esc(r.id)}`;
  const campo = r.opzioni ? campoScelta('fsv', nome, r.opzioni.map(([k, t]) => [k, `${esc(t)} · ${k}`])) : campoNumero('fsv', nome, r.unita, r.lo, r.hi);
  const note = [r.nota && esc(r.nota), r.limiti && `Limiti del manuale: ${esc(r.limiti)}`,
    `Il valore parte dal pannello alla pompa tramite ${esc(S.dati.fonte.nome)}. Poi va riletto: finché la pompa non lo conferma, la riga dice «in attesa».`];
  return editor('fsv', `Modifica ${esc(r.id)} · ${esc(r.nome)}`, [['Ora', `<b>${esc(r.v)}</b>`], ['Nuovo valore', `<span>${campo}</span>`]], noteEditor(note), 'Cambia nella pompa');
}
function rigaFsv(r) {
  const sbl = lockFsv.aperto();
  const fuori = r.fuori ? ' <span class="pill bad" title="Fuori dai limiti indicati dal manuale">fuori limiti</span>' : '';
  const note = [];
  if (r.limiti) note.push(esc(r.limiti));
  const cambio = r.cambio ? `<small class="mut nota-r">visto cambiato il ${esc(dataLunga(r.cambio.ts))} (prima: ${esc(r.cambio.prima)})</small>` : '';
  const attesa = r.attesa ? `<small class="nota-r in-attesa">in attesa: `
    + `richiesto ${esc(r.attesa.dopo)} alle ${esc(hhmm(r.attesa.ts))}${r.attesa.vecchia ? ', la pompa non l’ha ancora confermato (controlla sul suo pannello).' : ''}</small>` : '';
  const matita = r.modificabile && !S.fuori ? bottoneMatita(`data-fsv-mod="${esc(r.id)}"`, sbl, S.fsvOcc, `Modifica ${esc(r.id)}`, 'Modifica questa impostazione') : '';
  const testa = dato(r.fuori ? 'bad' : r.attesa ? 'en' : r.cambio ? 'acs' : 'no', `<i class="fsv-id">${esc(r.id)}</i>${esc(r.nome)}`,
    `<span class="val-c">${esc(r.v)}${fuori}</span>${note.length ? `<small class="mut nota-r nw">${note.join(' · ')}</small>` : ''}${cambio}${attesa}`, matita);
  return testa + (sbl && S.fsvMod === r.id ? editorFsv(r) : '');
}
const PER_PAG_FSV = 6;
function cronologiaFsv(lista) {
  const scheda = corpo => riquadro('cron-fsv', 'Cronologia modifiche', corpo, 'dev');
  if (!lista || !lista.length) return scheda('<p class="nota-sez">Nessun cambio visto da quando il pannello osserva.</p>');
  const righe = elencoAPagine(lista, 'pagFsv', PER_PAG_FSV, v => {
    const fonte = v.fonte === 'pannello'
      ? (v.stato === 'in attesa' ? `chiesto dal pannello, in attesa della pompa` : v.stato === 'non confermata' ? `chiesto dal pannello, `
      + `la pompa non l’ha confermato` : v.stato ? 'chiesto dal pannello (già a quel valore)' : `cambiato dal pannello${v.ip ? ` (${esc(v.ip)})` : ''}`)
      : 'letto dalla pompa';
    const colore = v.stato === 'in attesa' ? 'en' : v.stato === 'non confermata' ? 'bad' : v.fonte === 'pannello' ? 'ok' : 'acs';
    return voce({cl: `c-${colore}`, prima: `<time>${hhmm(v.ts)}</time>`, titolo: `${esc(v.id)} · ${esc(v.nome)}`, sotto: `${esc(v.prima)} → ${esc(v.dopo)}`, stato: fonte});
  });
  return scheda(`<p class="nota-sez">I cambi che il pannello ha visto nelle impostazioni, con il valore di prima. `
      + `La data è quella in cui il pannello ha visto il valore nuovo: ${esc(S.dati.fonte.nome)} può essere in ritardo rispetto alla pompa.</p>${righe}`);
}
function disegnaInstallatore(d) {
  S.fuori = d.da_casa === false;     // da fuori casa: FSV, temperatura/modo dell'acqua e boost restano bloccati
  const i = d.installatore, testa = cardRegolazioni(d);
  if (!i || !i.totale) return `${testa}<article class="card dev">`
    + `<div class="vuoto">La pompa non ha ancora comunicato impostazioni installatore. Appena ${esc(S.dati.fonte.nome)} le manda, compaiono qui (il pannello le legge ogni ora circa).</div></article>`;
  const testo = i.gruppi.map(g => `${g.titolo}\n${g.righe.map(r => `${r.id}  ${r.nome}: ${r.v}`).join('\n')}`).join('\n\n');
  const sommario = [`<b>${i.totale}</b> impostazioni`, i.cambiati ? `<b>${i.cambiati}</b> cambiate da quando il pannello osserva` : '',
    i.fuori ? `<b class="rosso">${i.fuori}</b> fuori limiti` : '', i.letto ? `lette ${esc(fa(i.letto))}` : ''].filter(Boolean).join(' · ');
  return `${testa}<article class="card dev">
    <div class="ch"><h2>Impostazioni installatore (FSV)</h2><span class="ch-b">`
      + `<button type="button" class="copia" data-copia="${esc(testo)}" title="Copia tutto l'elenco">Copia elenco</button></span></div>
    <p class="nota-sez">${sommario}</p>
    <p class="nota-sez">Sono i valori che la pompa comunica tramite ${esc(S.dati.fonte.nome)} (i codici FSV del manuale). `
      + `L'intervallo sotto ogni valore è quello del manuale Samsung EHS Mono e può variare da modello a modello. ${S.fuori ? '' : 'Per cambiarne uno: «Sblocca modifiche» in alto, la matita ✎ della riga, il nuovo valore e la conferma.'}</p>
  </article>${i.gruppi.map(g => `<details class="card dev fsv-gr" data-fsv="${esc(g.id)}" ${S.fsvAperti.has(g.id) || (S.fsvMod && g.righe.some(r => r.id === S.fsvMod)) ? 'open' : ''}><summary>`
    + `<span class="t">${esc(g.titolo)}</span><span class="d">${g.righe.length} impostazioni</span></summary>${g.righe.map(rigaFsv).join('')}</details>`).join('')}${cronologiaFsv(i.cronologia)}`;
}
// pagine «‹ 1 di N ›» (cronologia FSV e registro comandi): chiave = campo di S che tiene la pagina corrente
const pagNav = (k, tot) => tot > 1 ? `<div class="pager"><button type="button" data-pag="${k}:-1" ${S[k] === 0 ? 'disabled' : ''} aria-label="Più recenti">‹</button>`
  + `<span>${S[k] + 1} di ${tot}</span><button type="button" data-pag="${k}:1" ${S[k] >= tot - 1 ? 'disabled' : ''} aria-label="Meno recenti">›</button></div>` : '';
// elenco lungo a pagine, diviso per giorno: righe della pagina corrente e barra
function elencoAPagine(lista, k, per, rigaDi) {
  const [pagina, nav] = paginaDi(lista, k, per);
  return perGiorno(pagina, rigaDi) + nav;
}
// una pagina di un elenco lungo: [righe della pagina corrente, barra «‹ 1 di N ›»]
function paginaDi(lista, k, per) {
  const pagine = Math.ceil(lista.length / per);
  S[k] = Math.min(Math.max(S[k] || 0, 0), pagine - 1);
  return [lista.slice(S[k] * per, (S[k] + 1) * per), pagNav(k, pagine)];
}
document.addEventListener('click', e => {
  const b = e.target.closest && e.target.closest('[data-pag]'); if (!b || b.disabled) return;
  const [k, d] = b.dataset.pag.split(':'); S[k] = (S[k] || 0) + Number(d);
  disegna();
});
document.addEventListener('click', e => {
  const t = e.target;
  if (!t.closest) return;
  if (t.closest('#b-lock-fsv')) {
    if (!lockFsv.alterna()) chiudiEditor();
    ridisegnaInstallatore(); return;
  }
  const m = t.closest('[data-fsv-mod]');
  if (m && !m.disabled) {
    const r = trovaFsv(m.dataset.fsvMod); if (!r) return;
    chiudiEditor(); S.fsvMod = r.id; S.fsvVal = r.n == null ? '' : String(r.n);
    lockFsv.arma(); ridisegnaInstallatore(); return;
  }
  if (t.closest('[data-fsv-conf]')) confermaFsv();
});
async function confermaFsv() {
  const r = trovaFsv(S.fsvMod); if (!r || S.fsvOcc) return;
  const nuovo = numero(S.fsvVal);
  const err = m => erroreEditor('fsv', m);
  if (S.fsvVal === '' || !Number.isFinite(nuovo)) return err('Scrivi o scegli un valore.');
  if (nuovo !== Math.round(nuovo)) return err('Queste impostazioni vanno a numeri interi.');
  if (nuovo === r.n) return err('È già a questo valore.');
  if (!r.opzioni && (nuovo < r.lo || nuovo > r.hi)) return err(`Fuori dai limiti del manuale (${r.limiti}).`);
  const opz = r.opzioni && r.opzioni.find(o => Number(o[0]) === nuovo);
  const descr = opz ? `${opz[1]} · ${nuovo}` : `${nuovo} ${r.unita}`.trim();
  if (!confermato(`Stai per cambiare un'impostazione installatore della pompa di calore.\n\n${r.id} · ${r.nome}\nOra: ${r.v}\nNuovo: ${descr}\n\nUn valore sbagliato può far lavorare male la pompa. Confermi?`)) return;
  inviaOp('fsv', '/api/fsv', {codice: r.id, valore: nuovo}, `${r.id}: modifica inviata, `
    + `aspetto che la pompa la confermi`, () => { S.fsvMod = null; }, 'Modifica non riuscita', 'la modifica è partita, controlla la cronologia');
}
// invio di un cambio alla pompa (FSV, regolazione, boost): k = prefisso dello stato in S (fsv/reg/boost: Occ = in corso, Err = messaggio)
async function inviaOp(k, url, corpo, okMsg, fine, erroreDef, partito) {
  S[`${k}Occ`] = true; S[`${k}Err`] = ''; ridisegnaInstallatore();
  try {
    const x = await inviaPost(url, corpo);
    if (x.ok) { toast(okMsg); fine(); carica(); }
    else { S[`${k}Err`] = x.errore || erroreDef; toast(erroreDef, true); }
  } catch { S[`${k}Err`] = `Il pannello non risponde: non so se ${partito}.`; toast('Il pannello non risponde', true); }
  S[`${k}Occ`] = false; lockFsv.arma(); ridisegnaInstallatore();
}
// ---- regolazioni: temperatura e modo dell'acqua calda, modo della pompa (stesso lucchetto degli FSV) ----
function trovaReg(cosa) { return S.dati && S.dati.regolazioni ? S.dati.regolazioni[cosa] : null; }
function editorReg(r) {
  const opz = r.opzioni && r.opzioni.find(o => String(o[0]) === String(S.regVal));
  const nome = `Nuovo valore: ${esc(r.nome)}`;
  const campo = r.opzioni ? campoScelta('reg', nome, r.opzioni.map(o => [o[0], esc(o[1])])) : campoNumero('reg', nome, r.unita, r.lo, r.hi);
  const note = noteEditor([r.lo != null && `Limiti della pompa: da ${r.lo} a ${r.hi} ${esc(r.unita)}`]) + (opz && opz[2] ? boxAvviso('Attenzione', esc(opz[2])) : '') +
    noteEditor([`Il comando parte dal pannello alla pompa tramite ${esc(S.dati.fonte.nome)}. Poi va riletto: finché la pompa non lo conferma, la riga dice «in attesa».`]);
  return editor('reg', `Modifica · ${esc(r.nome)}`, [['Ora', `<b>${esc(r.testo)}</b>`], ['Nuovo valore', `<span>${campo}</span>`]], note, 'Cambia nella pompa');
}
function rigaReg(r) {
  if (!r) return '';
  const sbl = lockFsv.aperto();
  const attesa = r.attesa ? `<small class="nota-r in-attesa">in attesa: richiesto ${esc(r.attesa.dopo)} alle ${esc(hhmm(r.attesa.ts))}, la pompa non l’ha ancora confermato.</small>` : '';
  const matita = r.modificabile && !S.fuori ? bottoneMatita(`data-reg-mod="${esc(r.cosa)}"`, sbl, S.regOcc, `Modifica: ${esc(r.nome)}`, 'Modifica') : '';
  return dato(r.attesa ? 'en' : 'no', esc(r.nome), `<span class="val-c">${esc(r.testo)}</span>${attesa}`, matita) + (sbl && S.regMod === r.cosa ? editorReg(r) : '');
}
function cardRegolazioni(d) {
  const g = d.regolazioni; if (!g) return '';
  const sbl = lockFsv.aperto();
  const lock = S.fuori ? '' : `<span class="ch-b"><button type="button" class="sec piccolo ${sbl ? 'sbloccato' : ''}" `
    + `id="b-lock-fsv" ${S.dati.fonte.comanda ? '' : 'disabled'}>${sbl ? 'Modifiche sbloccate · Blocca' : 'Sblocca modifiche'}</button></span>`;
  const testo = !S.dati.fonte.comanda ? `Qui sotto i valori della pompa. Con ${esc(S.dati.fonte.nome)} per ora non si possono cambiare.`
    : S.fuori ? 'Qui sotto i valori attuali della pompa.'
    : `Per cambiare un valore (qui sotto o negli FSV): «Sblocca modifiche» (restano sbloccate 30 secondi dall’ultima azione), la matita ✎, il nuovo valore e la conferma. `
      + `La pompa deve poi comunicare il valore nuovo: ${esc(S.dati.fonte.nome)} può metterci un po’, e finché non lo fa la riga dice «in attesa».`;
  const soloLettura = S.fuori ? boxAvviso('Sola lettura', 'Sei collegato da internet: le modifiche (FSV, acqua calda, Boost, modo della pompa) si fanno solo aprendo il pannello dal tunnel SSH.') : '';
  return `<article class="card dev"><div class="ch"><h2>Regolazioni</h2>${lock}</div>
    <p class="nota-sez">${testo}</p></article>${soloLettura}
    <article class="card dev"><div class="ch"><h2>Acqua calda</h2></div>${rigaReg(g.acs_setpoint)}${rigaReg(g.acs_modo)}${rigaBoost(d.boost)}</article>
    <article class="card dev"><div class="ch"><h2>Pompa</h2></div>${rigaReg(g.pompa_modo)}<p class="nota-sez">Il modo «Riscaldamento» è quello giusto d’inverno; `
      + `«Raffrescamento» serve d’estate.</p></article>`;
}
async function confermaReg() {
  const r = trovaReg(S.regMod); if (!r || S.regOcc) return;
  const err = m => erroreEditor('reg', m);
  let valore = S.regVal, descr, nota = '';
  if (r.opzioni) {
    const o = r.opzioni.find(x => String(x[0]) === String(valore)); if (!o) return err('Scegli un valore.');
    descr = o[1]; nota = o[2] || '';
    if (String(o[0]) === String(r.valore)) return err('È già a questo valore.');
  } else {
    const n = numero(valore);
    if (valore === '' || !Number.isFinite(n)) return err('Scrivi un valore.');
    if (n !== Math.round(n)) return err('La temperatura va a gradi interi.');
    if (n < r.lo || n > r.hi) return err(`Fuori dai limiti della pompa (da ${r.lo} a ${r.hi} ${r.unita}).`);
    if (n === Number(r.valore)) return err('È già a questo valore.');
    valore = n; descr = `${n} ${r.unita}`;
  }
  if (!confermato(`Stai per cambiare una regolazione della pompa di calore.\n\n${r.nome}\nOra: ${r.testo}\nNuovo: ${descr}\n${nota ? `\n${nota}\n` : ''}\nConfermi?`)) return;
  inviaOp('reg', '/api/regolazioni', {cosa: r.cosa, valore}, `${r.nome}: comando inviato, `
    + `aspetto che la pompa lo confermi`, () => { S.regMod = null; }, 'Comando non riuscito', 'il comando è partito, controlla più tardi');
}
document.addEventListener('click', e => {
  const t = e.target; if (!t.closest) return;
  const m = t.closest('[data-reg-mod]');
  if (m && !m.disabled) {
    const r = trovaReg(m.dataset.regMod); if (!r) return;
    chiudiEditor(); S.regMod = r.cosa;
    S.regVal = String(r.valore ?? '');
    lockFsv.arma(); ridisegnaInstallatore(); return;
  }
  if (t.closest('[data-reg-conf]')) confermaReg();
});
document.addEventListener('click', e => {
  const k = e.target.closest && EDITOR.find(x => e.target.closest(`[data-${x}-annulla]`)); if (!k) return;
  chiudiUno(k); lockFsv.arma(); ridisegnaInstallatore();
});
// il campo del valore nuovo (FSV, regolazione, boost): si tiene nello stato S mentre lo scrivi
for (const ev of ['input', 'change']) document.addEventListener(ev, e => {
  const t = e.target, k = t.matches && EDITOR.find(x => t.matches(`[data-${x}-val]`)); if (!k) return;
  S[`${k}Val`] = t.value; S[`${k}Err`] = ''; lockFsv.arma();
  if (k === 'reg' && ev === 'change' && t.tagName === 'SELECT') ridisegnaInstallatore();
});
// ---- Boost acqua calda (setpoint più alto + modo «forzato»; a fine boost si rimette tutto com'era) ----
function tastoBoost(attr, segno, aria, titolo) {
  if (S.fuori) return '';
  const si = lockFsv.aperto() && !S.boostOcc;
  return `<button type="button" class="matita" ${attr} ${si ? '' : 'disabled'} title="${lockFsv.aperto() ? titolo : 'Prima sblocca le modifiche'}" aria-label="${aria}">${segno}</button>`;
}
const gradiVirgola = v => (Math.round(v * 10) / 10).toString().replace('.', ',');
function boostAttivo(b) {
  const ora_ = b.temperatura != null ? ` · ora ${gradiVirgola(b.temperatura)} °C` : '';
  const fine = `finisce quando l’acqua arriva all’obiettivo, al più tardi alle ${esc(hhmm(b.scade))}; poi torna a ${esc(String(b.sp_prima))} °C e al modo di prima.`;
  return dato('en', 'Boost', `<span class="val-c">attivo · obiettivo ${b.obiettivo} °C${ora_}</span>`
    + `<small class="nota-r">${fine}</small>`, tastoBoost('data-boost-ferma', '■', 'Ferma il boost', 'Ferma il boost'))
    + (b.errore ? boxAvviso('Problema', esc(b.errore), 'errore') : '') + (S.boostErr ? boxAvviso('Da controllare', esc(S.boostErr), 'errore') : '');
}
function rigaBoost(b) {
  if (!b) return '';
  if (b.attivo) return boostAttivo(b);
  const riga_ = dato('no', 'Boost', '<span class="val-c">spento</span>', tastoBoost('data-boost-apri', '⚡', 'Avvia un boost', 'Avvia un boost'));
  if (!(lockFsv.aperto() && S.boostMod)) return riga_;
  const nota = `Il pannello alza il setpoint a questo valore e mette il modo «Forzato». Finito il boost (acqua arrivata all’obiettivo, o dopo ${b.massimo_min} minuti al massimo) `
    + 'rimette il modo e il setpoint di adesso. Il ripristino riparte anche se il pannello si riavvia.';
  const campo = `<span>${campoNumero('boost', 'Temperatura obiettivo del boost', '°C')}</span>`;
  return riga_ + editor('boost', 'Boost acqua calda', [['Temperatura obiettivo', campo]], noteEditor([nota]), 'Avvia il boost');
}
const inviaBoost = (corpo, okMsg) => inviaOp('boost', '/api/boost', corpo, okMsg, () => { S.boostMod = null; }, 'Comando non riuscito', 'il comando è partito, controlla più tardi');
document.addEventListener('click', e => {
  const t = e.target; if (!t.closest) return;
  const b = S.dati && S.dati.boost;
  if (t.closest('[data-boost-apri]')) {
    chiudiEditor(); S.boostMod = true;
    S.boostVal = String(b && b.predefinito != null ? b.predefinito : 50); lockFsv.arma(); ridisegnaInstallatore(); return;
  }
  if (t.closest('[data-boost-conf]')) {
    const n = numero(S.boostVal);
    if (S.boostVal === '' || !Number.isFinite(n) || n !== Math.round(n)) return erroreEditor('boost', 'Scrivi una temperatura a gradi interi.');
    if (!confermato(`Stai per avviare un BOOST dell’acqua calda.\n\nObiettivo: ${n} °C\nModo: Forzato (poi torna a quello di prima)\n\nConfermi?`)) return;
    inviaBoost({azione: 'avvia', obiettivo: n}, 'Boost avviato: la pompa lo conferma tra poco');
    return;
  }
  if (t.closest('[data-boost-ferma]')) {
    if (!confermato('Fermo il boost e rimetto modo e setpoint di prima?')) return;
    inviaBoost({azione: 'ferma'}, 'Boost fermato: rimetto le impostazioni di prima');
  }
});
function disegnaDispositivi(d) {
  const box = $('#dsp'); if (!box) return;
  if (S.sub === 'installatore') {
    // si sta scrivendo un valore
    if ((S.fsvMod || S.regMod || S.boostMod) && box.contains(document.activeElement)
      && document.activeElement.matches && document.activeElement.matches('[data-fsv-val],[data-reg-val],[data-boost-val]')) return;
    const h2 = tabsDisp() + disegnaInstallatore(d);
    if (box.dataset.h !== h2) { box.dataset.h = h2; box.innerHTML = h2; }
    return;
  }
  const sto = d.storico, ini = sto.iniziale.length ? Math.min(...sto.iniziale.map(e => e.ts)) : null;
  const righe = perGiorno(sto.cambi, e => voce({cl: 'c-acs', prima: `<time>${hhmm(e.ts)}</time>`, titolo: `${esc(e.dispositivo)} · ${esc(e.cosa)}`, sotto: `${esc(e.prima)} → ${esc(e.dopo)}`}))
    || `<div class="vuoto">Nessun cambio di versione da quando il pannello osserva${ini ? ` (dal ${esc(dataLunga(ini))})` : ''}.</div>`;
  const inizio = sto.iniziale.length ? `<details class="iniz">`
    + `<summary>Versioni viste alla prima lettura (${esc(dataLunga(ini))})</summary>${sto.iniziale.map(e => dato('no', `${esc(e.dispositivo)} · ${esc(e.cosa)}`, esc(e.valore))).join('')}</details>` : '';
  const h = `${tabsDisp()}<div class="dev-griglia">${d.schede.map(s => schedaDisp(s, d)).join('')}</div>
    ${cardComandi(d.comandi)}
    ${riquadro('versioni', 'Storico delle versioni', `<p class="nota-sez">Il pannello segna ogni volta che cambia una versione (per esempio quando la pompa si aggiorna). `
      + `Le date partono da quando il pannello ha iniziato a guardare.</p>${righe}${inizio}`, 'dev')}`;
  if (box.dataset.h !== h) { box.dataset.h = h; box.innerHTML = h; }
}
const PER_PAG = 5;
function cardComandi(lista) {
  if (!lista || !lista.length) return '';
  const righe = elencoAPagine(lista, 'pagCmd', PER_PAG, c => voce({cl: `c-${String(c.esito).startsWith('non') ? 'bad' : 'ok'}`, prima: `<time>${hhmm(c.ts)}</time>`,
    titolo: `${esc(c.cosa)} · ${c.testo ? esc(c.testo) : c.acceso ? 'acceso' : 'spento'}`, sotto: `da ${esc(c.ip)} · ${esc(c.esito)}`}));
  return riquadro('comandi', 'Comandi dati dal pannello', righe, 'dev');
}

const erroreCampo = c => `<small class="err" data-e="${c.chiave}"></small>`;
