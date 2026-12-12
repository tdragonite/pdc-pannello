# Comandi del programma e config.json

## Tutti i comandi

```
python pdc_pannello.py                      avvia tutto (raccolta + web + Telegram)
python pdc_pannello.py --demo               prova con dati finti
python pdc_pannello.py --porta 7010         usa un'altra porta, solo per questa volta
python pdc_pannello.py --una-volta          una lettura e mostra i valori (non avvia il web)
python pdc_pannello.py stato                ultimi valori salvati e anomalie aperte
python pdc_pannello.py imposta-password     scegli utente e password
python pdc_pannello.py telegram-prova       manda un messaggio di prova
python pdc_pannello.py compatta             compatta ora lo storico vecchio
python pdc_pannello.py backup               fa ora il pacchetto di backup (.tar.xz) e, se c’è un bucket, lo carica
python pdc_pannello.py ripristina           rimette una copia di backup o una fatta prima di un reset (a pannello fermo)
python pdc_pannello.py ridecodifica         rifà la lettura dei dati grezzi del ciclo
python pdc_pannello.py esporta-diagnostica  crea un file di diagnosi da mandare a chi ti aiuta
python pdc_pannello.py --versione
```

Nella stessa cartella c'è anche `pdc_strumenti.py` (vedi [strumenti.md](strumenti.md)): oltre ai dump, `rip-diag` e `sbrinamenti [--giorni 7] [--salva]` (elenco degli sbrinamenti letti dal database). Anche `meteo-prova` (stazione meteo vicina, capitolo 7 di strumenti.md) e **`analisi`**: crea in un colpo solo un file `diagnostica/analisi_….json` con tutti i dati del database (impostazioni, cicli, sbrinamenti, serie nel tempo, senza token né indirizzi), da mandare a chi ti aiuta (capitolo 8 di strumenti.md). Ci sono anche `st-capacita` e `st-osserva` (i comandi della pompa e cosa cambia quando premi Boost, capitolo 9 di strumenti.md).

I comandi «da guardare» (`stato`, `telegram-prova`…) si lanciano a mano con l'utente del pannello (vedi [installazione.md](installazione.md)).


---

## Il file config.json spiegato

| Sezione | Cosa c'è |
|---|---|
| `generale` | `porta` (7000), `host` (`0.0.0.0` = raggiungibile dalla rete; `127.0.0.1` = solo da quella macchina; `--host` all'avvio ha la precedenza), `intervallo_pdc_secondi` (60, minimo 20), `intervallo_netatmo_secondi` (120), `database`, `sessione_giorni` (30), `porta_lock`, `fonte` (da dove arrivano i dati della pompa: vuoto = SmartThings, `esp32` = ESP32 via MQTT; serve il riavvio) |
| `esp32` | solo con quella fonte: `host` (127.0.0.1), `porta` (1883), `utente`, `password` del server MQTT; serve `mosquitto-clients` |
| `accesso` | utente e hash della password (non scrivere l'hash a mano); `chiave_proxy` (facoltativa, almeno 32 caratteri): login già fatto dal reverse proxy |
| `smartthings` | `device_id`, `pat`, `oauth` (compilato da `st-oauth`; i token ruotano da soli) e `refresh` (`attivo`, `ogni_secondi`: vedi «Dati più freschi») |
| `netatmo` | chiavi dell'app, token (ruotano da soli), `home_id`, `room_id` |
| `telegram` | credenziali, orari, testi, limiti |
| `allarmi` | soglie e interruttori di ogni allarme |
| `dispositivi` | `ip_pdc`, `mac_pdc`, `ip_smarther`, `mac_smarther` (facoltativi, scritti a mano: solo per mostrarli), `modello_smarther`, `loghi_bianchi` |
| `generale.indirizzo_pubblico` | l'indirizzo `https://...` da cui il pannello si raggiunge da internet: serve ai webhook Netatmo e agli indirizzi dei plugin |
| `meteo` | `latitudine` e `longitudine` per il meteo di oggi nella card Esterna (Open-Meteo), in gradi decimali; vuote (di partenza) = meteo spento |
| `stazione` | `url`: indirizzo dei dati della stazione WeatherLink vicina (umidità esterna); vuoto = spenta. Si cambia da *Impostazioni → Collegamenti* |
| `umidita` | `giallo` (60), `rosso` (70), `minuti` (30), `rientro_punti` (2): le soglie dell'umidità, uniche per Telegram, Dashboard e grafico |
| `tariffa` | `prezzo_kwh`: euro per kWh (0 = non mostrare i costi) |
| `bollitore` | `litri` (300): serve per la salute del bollitore; `ricircolo_spento` (fasce orarie, es. `13:00-17:00,22:00-07:00`) e `ricircolo_dal` (`GG-MM-AAAA HH:MM`), facoltativi: con questi il comando `analisi` misura quanto si raffredda l'acqua a ricircolo spento |
| `backup` | `attivo`, `cartella` (`dati/backup`), `copie` (copie sul disco, 7), `bucket` (destinazione di rclone, vuoto = solo disco), `rclone_config` |
| `conservazione` | quanti giorni di dati dettagliati tenere (365) e ogni quanti minuti fare la media dopo (15); `elimina_dati_grezzi_ciclo` (sì) toglie i byte grezzi del ciclo quando compatta |
| `plugin` | un riquadro per plugin: `attivo` (spento di partenza) e i campi che il plugin dichiara. Per Alexa: `segreto`, `skill_id`, `verifica_firma` (vedi [plugin.md](plugin.md)). Si cambiano da *Impostazioni → Integrazioni* |
| `mappa_ciclo` | come si leggono i dati grezzi del compressore (non toccarla se non te lo chiede chi ti aiuta) |

Le modifiche valgono quasi tutte **subito**; fanno eccezione porta, host e intervalli di lettura, che valgono dal riavvio.
