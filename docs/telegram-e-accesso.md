# Telegram e accesso da fuori casa

Gli avvisi su Telegram e come raggiungere il pannello da internet.

## Telegram: gli avvisi

Il pannello ti scrive su Telegram quando succede qualcosa di strano e quando poi torna tutto a posto.

### Collegamento

Hai già un bot? Serve il **token** (da BotFather) e il **chat ID** (il numero della tua chat con il bot; per ottenerlo scrivi al bot e poi guarda `https://api.telegram.org/bot<TOKEN>/getUpdates`: cerca `"chat":{"id": …`).

Scrivi `bot_token` e `chat_id` in `config.json` → `telegram` (o dalla pagina *Impostazioni → Collegamenti → Telegram*).

Prova:

```
python pdc_pannello.py telegram-prova
```

Se arriva “Prova riuscita!” hai finito. Se no, ti dice perché (token sbagliato, chat sbagliata, bot bloccato, niente rete…).

In *Impostazioni → Avvisi* ci sono, nell'ordine: *Canali* (Telegram e questo dispositivo, ognuno con lo stato, il tasto «Prova» e l'interruttore o il tasto per attivarlo), *quando avvisarti* (l'elenco degli allarmi, uno per uno; le soglie dell'umidità stanno dentro i due avvisi sull'umidità), *consegna* (silenzio notturno, promemoria, limite all'ora, riepilogo del mattino: valgono per Telegram e per le notifiche) e *testi dei messaggi*. Token, chat e file delle credenziali di Telegram si impostano in *Impostazioni → Collegamenti*. In `config.json` le regole comuni stanno nella sezione `avvisi`, quelle solo di Telegram in `telegram` (i vecchi valori sotto `telegram` si spostano da soli al primo avvio).

### Cosa ti avvisa

Tutte le anomalie compaiono sempre anche nel pannello (banner in alto); qui decidi cosa mandare anche a Telegram. Gli allarmi con le soglie di partenza (modificabili in Impostazioni → *Quando avvisarti*, o in `config.json` → `allarmi`):

| Allarme | Scatta quando |
|---|---|
| Collegamenti e token | SmartThings o Netatmo non rispondono, token scaduto o in scadenza, pompa offline, errori dello script |
| `nessun_dato` | nessun dato nuovo dalla pdc da 20 minuti |
| `pdc_ferma_con_richiesta` | lo Smarther chiede calore da 60 minuti ma la pompa è ferma |
| `casa_fredda` | meno di 17 °C in casa per 30 minuti |
| `umidita_alta` / `umidita_molto_alta` | umidità dello Smarther sopra 60 % / 70 % per 30 minuti (le soglie, i minuti e il rientro si cambiano dentro gli avvisi «Umidità alta» e «Umidità molto alta» in Impostazioni → Avvisi; valgono anche per i colori della Dashboard e le linee del grafico) |
| `cicli_brevi` | 4 o più cicli sotto i 10 minuti in 3 ore |
| `portata_bassa` | portata sotto 6 L/min per 15 minuti con il compressore acceso |
| `mandata_lontana` | mandata più di 12 °C sopra, o più di 8 °C sotto, la curva climatica per 40 minuti (sopra la curva la PdC sta spesso: compressore a bassa frequenza) |
| `acs_bassa` | acqua calda sotto 35 °C per 30 minuti |
| `cop_basso` | COP stimato delle ultime 24 ore sotto 2 |
| `sbrinamenti_frequenti` | 6 o più sbrinamenti in 3 ore |
| `sbrinamento_inizio` / `sbrinamento_fine` | **avvisi informativi**: la pompa inizia / finisce uno sbrinamento (alla fine: durata e consumo), appena il pannello riceve il dato. Arrivano **sempre in silenzio** (senza suono), non si ripetono e non hanno “rientro”. Hanno lo stile degli altri messaggi (emoji e «Pompa di calore» in grassetto sulla prima riga). Si spengono o si riscrivono in *Impostazioni → Avvisi* (segnaposto `{impianto} {esterna} {ora}` / `{impianto} {durata} {consumo}`) |
| `finestre_chiudi` | **avviso informativo**: dopo una finestra aperta, quando nella Dashboard compare «Puoi chiudere» arriva un messaggio (calo di umidità e umidità di adesso). **Con suoneria** (di notte vale il silenzio notturno), una sola volta per apertura, appena arriva il dato di casa; dopo un riavvio del pannello un «Puoi chiudere» già comparso non si riannuncia. Si spegne o si riscrive in *Impostazioni → Avvisi* (segnaposto `{impianto} {calo} {um}`). |

**Le soglie sono un punto di partenza, non verità**: dopo qualche settimana guardale con i tuoi dati e ritoccale.

Per spegnere un allarme: `"attivo": false`. Per spegnere intere famiglie, in `allarmi` aggiungi una voce con asterisco, per esempio `"st_conn_*": {"attivo": false}`.

### Comportamento

- Un problema ti arriva **una volta** e poi, quando passa, un messaggio “tutto di nuovo regolare” con la durata. Se resta aperto, un promemoria ogni 6 ore (`promemoria_ore`, 0 = mai).
- Un'anomalia che si risolve da sola entro il ritardo che imposti (`ritardo_minuti`, di solito 0) non ti scrive.
- Massimo 20 messaggi all'ora (`max_messaggi_ora`): oltre, ne salta alcuni e te lo dice.
- **Silenzio notturno** (spento di default): di notte gli avvisi arrivano senza suoneria (Telegram e notifiche).
- **Riepilogo del mattino** (spento di default): ogni giorno all'ora scelta, un messaggio con energia, COP, ore di funzionamento e temperature di ieri. Se il silenzio notturno è acceso, aggiunge una sezione **«Di notte»** solo quando è successo qualcosa durante il silenzio: temperatura in casa variata di almeno 2 °C (cambia in Impostazioni), umidità sopra la soglia gialla, avvisi scattati e già rientrati.
- I **testi** si personalizzano in Impostazioni → Avvisi → *Testi dei messaggi* (segnaposto come `{testo}`, `{ora}`, `{durata}`; un modello scritto male, per esempio con `{testo.x}`, viene rifiutato quando salvi, con il motivo); per cambiare il testo di un solo allarme usa `per_codice` in `config.json`.


---

## Notifiche push

Gli stessi avvisi possono arrivare come notifiche del telefono o del computer, con o senza Telegram: stessi allarmi, soglie, ritardi, promemoria e silenzio notturno.

Si attivano, un dispositivo alla volta, in *Impostazioni → Avvisi → Canali → Questo dispositivo*; lì c'è anche il tasto «Prova». Servono:

- il pannello aperto in **https**;
- su iPhone e iPad (iOS 16.4 o più nuovo), il pannello **aggiunto alla schermata Home** e aperto da lì;
- sul server il pacchetto Python `cryptography` (su Debian: `python3-cryptography`).

Chiavi e dispositivi iscritti stanno in `dati/push.json`: se si cancella, basta riattivare le notifiche.

## Accesso da fuori casa (reverse proxy)

Il pannello non crea tunnel: per usarlo da internet gli si mette davanti un **reverse proxy** con HTTPS (per esempio Caddy o nginx), di solito su un server. Cose da sistemare:

1. Avvia il pannello in ascolto solo sul computer: `--host 127.0.0.1` (o `generale.host`).
2. In `config.json` → `generale.indirizzo_pubblico` scrivi l'indirizzo `https://...` da cui lo raggiungi: serve ai webhook Netatmo e agli indirizzi dei plugin.
3. Il proxy **deve aggiungere `X-Forwarded-For`**: è dalle intestazioni di proxy che il pannello capisce che la richiesta viene da fuori. Un proxy che non ne aggiunge nessuna farebbe sembrare tutti «di casa», sbloccando le regolazioni della pompa.

Di partenza il pannello chiede il suo utente e la sua password. **Facoltativo, login fatto dal proxy:** se il proxy ha un suo accesso (meglio se con codice a due fattori), scrivi in `accesso.chiave_proxy` una chiave segreta di almeno 32 caratteri e fai mandare al proxy l'intestazione `X-Pdc-Accesso` con quel valore, **solo dopo** aver controllato il visitatore. Il proxy deve sempre sovrascrivere o cancellare quella mandata dal visitatore, anche sui percorsi lasciati senza login: `/nt/*` (Netatmo), `/plugin/*` (Alexa, widget), `/icona.png`, `/favicon.png`, `/manifest.webmanifest`, `/avvio/*`. La chiave vale solo se la richiesta arriva dallo stesso computer del pannello.

**«Da casa»** vuol dire: richiesta senza intestazioni di proxy, da un indirizzo privato o dallo stesso computer. Con il pannello su un server si ottiene con un **tunnel SSH** (poi serve la password del pannello). Da internet le regolazioni della pompa restano bloccate anche dopo il login.
