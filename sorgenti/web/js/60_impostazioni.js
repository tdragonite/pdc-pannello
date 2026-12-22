// ---------- Impostazioni ----------
// secondi -> [quantità, unità]: 0 minuti, 1 ore, 2 giorni
const scalaTempo = s => s < 5400 ? [Math.round(s / 60), 0] : s < 172800 ? [Math.round(s / 3600), 1] : [Math.round(s / 86400), 2];
function fa(t) {
  if (!t) return 'mai'; const s = ora() - t; if (s < 90) return 'adesso';
  const [v, u] = scalaTempo(s); return `${v} ${['min', 'ore', 'giorni'][u]} fa`;
}
// "da quanto" (senza "fa"): acceso da 2 minuti, da 3 ore, da 4 giorni
function daQuanto(t) {
  if (!t) return '—'; const s = Math.max(0, ora() - t);
  if (s < 90) return 'meno di un minuto';
  const [v, u] = scalaTempo(s);
  return `${v} ${[['minuto', 'minuti'], ['ora', 'ore'], ['giorno', 'giorni']][u][v === 1 ? 0 : 1]}`;
}
const SEP = ' <span class="sep">·</span> ';

// colore della barretta a partire dalla classe della pillola
const BARRA = {si: 'ok', bad: 'bad', warn: 'en', en: 'en'};
// righe di «Stato»: barretta colorata come la pillola di destra
const rigaStato = (titolo, cls, testo, sotto) => rigaImp(BARRA[cls] || 'no', titolo, sotto || undefined, '', testo == null ? undefined : pallino(cls, testo));
const guasto = (titolo, msg) => rigaImp('bad', titolo, punto(esc(msg)), '', pallino('bad', 'Problema'));
const esito = (titolo, ok, quando) => rigaStato(titolo, ok ? 'si' : 'bad', ok ? 'OK' : 'Problema', fa(quando));
function statoFonte(s) {
  if (!s) return [];
  const nome = esc(s.nome), lettura = `${nome} · ${esc(s.lettura || 'ultima lettura')}`, x = s.accesso;
  const accesso = x ? [rigaStato(`${nome} · accesso`, x.cls, x.stato || null, esc(x.testo) + (x.ora ? `${SEP}${esc(x.nota)} ${hhmm(x.ora)}` : ''))] : [];
  return [...accesso,
    s.messaggio ? guasto(`${lettura} non riuscita`, s.messaggio) : esito(lettura, s.ultimo_ok, s.ultimo_ok),
    ...s.righe.map(r => rigaStato(`${nome} · ${esc(r.et)}`, r.cls, esc(r.testo), r.nota && esc(r.nota)))];
}
function statoSmarther(n) {
  if (!n.configurato) return rigaStato('Netatmo · Smarther', 'no', 'non configurato');
  return n.messaggio ? guasto('Netatmo · Smarther', n.messaggio) : esito('Netatmo · Smarther', n.ultimo_ok, n.ultimo_ok);
}
function statoRigaTelegram(t) {
  if (!t.abilitato) return rigaStato('Telegram', 'no', 'spento');
  if (t.problema || t.messaggio) return guasto(t.problema ? 'Telegram da configurare' : 'Telegram: ultimo invio fallito', t.problema || t.messaggio);
  return rigaStato('Telegram', 'si', 'attivo', t.ultimo_ok && `ultimo messaggio ${fa(t.ultimo_ok)}`);
}
function statoImpostazioni(st) {
  const db = st.database;
  const misure = `${num(db.righe, 0)} misure${db.mb != null ? ` · ${num(db.mb, 1)} MB` : ''}${db.dal ? ` dal ${giornoMese(db.dal)}` : ''}`;
  return [
    ...statoFonte(st.fonte),
    statoSmarther(st.netatmo),
    st.fonte_dal ? rigaStato('Dati della pompa', 'no', null, `${esc(st.fonte_dal.nome)}${SEP}dal ${dm(st.fonte_dal.ts)}`) : '',
    statoRigaTelegram(st.telegram),
    rigaStato('Database', 'si', null, misure),
    rigaStato('Anomalie aperte', st.eventi_aperti ? 'bad' : 'si', st.eventi_aperti || 'nessuna'),
    rigaImp('no', `Versione ${esc(st.versione)}`, `Python ${esc(st.python)} · acceso da ${daQuanto(st.avviato)}`, '', '<a class="lnk" href="#/changelog">Changelog</a>'),
  ].join('');
}
