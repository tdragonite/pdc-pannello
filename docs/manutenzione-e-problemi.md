# Manutenzione, problemi e sicurezza

Backup, aggiornamenti, cosa fare se qualcosa non va e cosa è bene sapere sulla sicurezza.

## Manutenzione, backup, aggiornamenti

- **Storico:** tengo i dati dettagliati per 365 giorni; più indietro una media ogni 15 minuti, così il database non cresce all'infinito. Lo fa da solo, di notte. Per farlo subito: `python pdc_pannello.py compatta`.
- **Backup automatico:** ogni notte (tra le 3 e le 6; se il pannello era spento, al primo avvio utile) il pannello fa un pacchetto **`pdc-GG-MM-AAAA-HHMMSS.tar.xz`** con database (copia coerente e controllata), `config.json`, plugin e loghi in **`dati/backup`**. Senza bucket restano le ultime 7 copie; sono sullo stesso computer, quindi ogni tanto copiale altrove. `config.json` contiene chiavi e il pacchetto non è cifrato.
- **Backup in un bucket:** con [rclone](https://rclone.org/) installato, in `config.json` → `backup` scrivi `bucket` (per esempio `backup:nome-bucket`) e, se serve, `rclone_config` (il file di configurazione di rclone, leggibile dall'utente del pannello). Il pacchetto va in `giornalieri/`, il primo di ogni mese anche in `mensili/`, e la copia sul disco si cancella solo a caricamento riuscito. La scadenza la decidi sul bucket (per esempio una regola che cancella `giornalieri/` dopo 30 giorni). Al caricamento bastano i permessi di creare ed elencare. Se non riesce, le copie restano sul disco (al massimo `copie`), il registro e la pagina Registro lo dicono e il pannello riprova. Per ripristinare: scarica il pacchetto dal bucket, mettilo in `dati/backup` e lancia `python pdc_pannello.py ripristina`.
- **Ripristino:** `python pdc_pannello.py ripristina` (a pannello fermo) rimette il database, se vuoi anche `config.json`, e i plugin e i loghi che mancano (quelli già presenti non li tocca).
- **Azzerare il database:** *Impostazioni → Dati → Azzera il database…*. Cancella tutto lo storico (misure, grafici, anomalie) e riparte da zero; restano impostazioni, password e collegamenti. Chiede di scrivere **RESETTA** e la tua password, e **prima** fa una copia di sicurezza nella cartella dei backup (`prima-del-reset-GG-MM-AAAA-HHMMSS.db.xz`). Se la copia non riesce, non cancella niente. Per tornare indietro: ferma il pannello e lancia `python pdc_pannello.py ripristina`, che elenca anche queste copie.
- **Registro:** in *Impostazioni → Registro* vedi gli avvisi degli ultimi giorni; col tasto «Log» le ultime righe del registro del programma (password e token sono nascosti), la sua dimensione e quando è stato fatto l'ultimo backup. La dimensione del database è in *Impostazioni → Stato*.
- **Aggiornamento da script (solo Linux):** il segnale `SIGHUP` fa quello che fanno «Applica aggiornamento» e «Ricarica i plugin», senza login; nel registro compare `Segnale di aggiornamento: OK`, `ERRORE` o `RIAVVIO`.
- **Backup a mano:** copia, **a pannello fermo**, `config.json` e `dati/pdc.db` (e le loro copie `pdc.db-wal`/`pdc.db-shm` se esistono). Basta questo per spostare tutto su un'altra macchina.
- **Aggiornare lo script:** ferma il pannello, sostituisci `pdc_pannello.py`, riavvia. `config.json` e lo storico restano; le nuove impostazioni vengono aggiunte da sole. (C'è anche l'aggiornamento senza fermare la raccolta, qui sotto.)
- **Spostare su un'altra macchina:** ferma il pannello, copia l'intera cartella e **non riaccendere la copia vecchia**.
- **Log:** `log/pdc_pannello.log` (si ruota da solo); come servizio anche `journalctl -u pdc`.
- **Aggiornare senza fermare la raccolta:** sostituisci `pdc_pannello.py` **senza riavviare**, poi vai in *Impostazioni → Stato → Aggiornamento*. Il pannello confronta il file nuovo con quello in uso e ti dice cosa è cambiato:
  - *«È pronta la versione X»* → premi **Applica aggiornamento**: pagine, grafici, API, Impostazioni, Dispositivi, comandi allo Smarther e plugin vengono ricaricati a caldo e la lettura dei dati non si ferma mai (il server web non si riavvia, cambia solo il codice che risponde). Le pagine aperte si ricaricano da sole.
  - *«Serve il riavvio completo»* → è cambiato il nucleo (lettura e decodifica dei dati, database), Telegram o il backup: riavvia il pannello (`sudo systemctl restart pdc`). Il solo numero di versione non richiede riavvio.
  - Se il file nuovo ha un errore (di scrittura o durante il caricamento) non cambia niente: continua il codice di prima e il motivo è scritto nel messaggio. Dopo un aggiornamento a caldo, la riga «Aggiornamento a caldo applicato» compare nel registro.
  - Limiti: la prima volta (per far entrare la funzione) serve un riavvio completo; funziona solo in modalità normale, non nella demo.
- **Come è organizzata la cartella:**
  ```
  pdc/
    pdc_pannello.py        il programma
    pdc_strumenti.py       lo strumento per SmartThings/ID
    config.json            le tue impostazioni (l'unico file che modifichi a mano)
    dati/                  database (pdc.db), backup/ (copie notturne), loghi/ (i tuoi loghi)
    log/                   pdc_pannello.log
    diagnostica/           i file da mandare a chi ti aiuta: diagnostica.json e i dump di pdc_strumenti.py
    plugin/                le integrazioni (alexa.py…): vedi [plugin.md](plugin.md)
    docs/                  la documentazione (se la vuoi tenere qui)
  ```


---

## Se qualcosa non va

| Sintomo | Cosa fare |
|---|---|
| “config.json non è un JSON valido” | Una virgola o una virgoletta di troppo/in meno. Annulla l'ultima modifica o controlla le righe vicine a quelle che hai toccato. |
| Non apro la pagina da un altro dispositivo | Con `--host 127.0.0.1` serve il tunnel SSH o il reverse proxy; senza, controlla il firewall e usa l'indirizzo della macchina, non `localhost`. |
| “Un'altra copia del pannello è già attiva” | Ne hai già una avviata: `systemctl status pdc`, oppure cerca con `ps aux \| grep pdc_pannello`. |
| “Non riesco ad aprire la porta web” | Un altro programma usa la 7000: cambia `generale.porta` in `config.json`. |
| Non ricordo la password | `python pdc_pannello.py imposta-password` (a pannello fermo). |
| SmartThings 401 | Token personale scaduto (dura 24 ore): generane uno nuovo, oppure configura OAuth. |
| SmartThings 403 | Al token mancano i permessi (devices: list e see; per i comandi anche control / `x:devices:*`). |
| SmartThings 429 | Troppe richieste: alza `intervallo_pdc_secondi` (e, se l'hai acceso, `refresh.ogni_secondi`). |
| «refresh fermo: manca il permesso di comando» (Dashboard) | Il token SmartThings non ha lo scope `x:devices:*`: vedi «Servono permessi di comando sui token» in [comandi-e-regolazioni.md](comandi-e-regolazioni.md). Oppure spegni l'opzione. |
| SmartThings 402/“a pagamento” | Il servizio potrebbe essere diventato a pagamento: guarda il messaggio nella Dashboard. |
| “Pompa offline” | La pdc non risulta connessa a SmartThings (wifi/modulo): controlla nell'app SmartThings. |
| Netatmo: token rifiutato | Rigenera i token dal portale con gli scope dello Smarther e incollali (i vecchi sono invalidati). |
| Il COP o le “ore di funzionamento” sono strani | Controlla l'avviso giallo in Efficienza: se mancano dati di potenza o portata, il COP è parziale. |
| Mancano i dati del ciclo (frequenza, portata…) | Si aggiornano solo mentre la pdc è in funzione: da ferma non ci sono punti nuovi. |
| La portata (o il COP) è strana dal 5/11 pomeriggio | La pompa rimanda a volte lo stesso istante con la portata corrotta (17-24 l/min senza senso). Dalla 0.25.2 la portata si legge dai byte 6-7 insieme (16 bit, ÷10) e tutto sopra 60 l/min si scarta; il `config.json` si aggiorna da solo se non hai cambiato la vecchia regola. Per rimettere a posto lo storico, a pannello fermo: `python pdc_pannello.py backup`, poi `python pdc_pannello.py ridecodifica`. Le versioni diverse dello stesso istante si leggono in `dati/diag_versioni_ciclo.txt`. |
| Telegram non arriva | `python pdc_pannello.py telegram-prova` dice il motivo. Hai scritto almeno un messaggio al bot? |
| Non so cosa succede | Guarda `log/pdc_pannello.log`; se devi chiedere aiuto, `python pdc_pannello.py esporta-diagnostica` crea `diagnostica/diagnostica.json`, senza password né token. |


---

## Sicurezza: cosa è bene sapere

- Il pannello **legge** tutto e **comanda** solo quello che gli permetti (e solo se i token hanno il permesso di comando). Accendere/spegnere riscaldamento, acqua calda e Smarther si può anche da fuori casa; le **regolazioni della pompa** (codici FSV, temperatura e modo dell'acqua calda, modo della pompa, boost) solo «da casa» (stessa rete o tunnel SSH), e il pannello rifiuta la richiesta se arriva da internet. In ogni caso il login è sempre richiesto e tutto sta dietro un lucchetto.
- Il login è **sempre richiesto**. Le password sono salvate solo come impronta (PBKDF2), i tentativi sbagliati vengono limitati, i cookie di sessione sono protetti.
- Collegandosi **direttamente nella rete locale** il collegamento è HTTP normale: chi è sul tuo wifi potrebbe, in teoria, leggere la password mentre la digiti. Su una rete domestica fidata è ragionevole; se non lo è, usa l'indirizzo pubblico (HTTPS) anche da casa.
- **`config.json` è riservato**: contiene token SmartThings/Netatmo, il token del bot Telegram e l'eventuale chiave del proxy. Non condividerlo, non metterlo in cartelle sincronizzate pubblicamente.
- Se pubblichi il pannello su internet, scegli una password lunga e unica; meglio ancora un reverse proxy con un suo login a due fattori (vedi [telegram-e-accesso.md](telegram-e-accesso.md)).
- Le **integrazioni a plugin** sono codice che gira con gli stessi permessi del pannello: copia nella cartella `plugin` solo file di cui ti fidi. Un plugin nuovo parte spento. Gli indirizzi pubblici dei plugin (`/plugin/…`) rispondono **senza login**: per questo ognuno deve difendersi da solo (Alexa usa un indirizzo segreto, riconosce solo la tua skill, scarta le richieste vecchie o ripetute e, se vuoi, controlla la firma di Amazon: vedi [plugin.md](plugin.md)) e il pannello limita comunque dimensione (64 KB) e frequenza (60 richieste al minuto per indirizzo).
- Il COP, le soglie degli allarmi e le fasce di funzionamento sono **stime ragionevoli, non misure certificate**: servono per capire le tendenze e accorgersi dei guasti, non per diagnosi tecniche.
