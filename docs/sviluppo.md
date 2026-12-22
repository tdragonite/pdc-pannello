# Per chi modifica il codice

Il programma che avvii (`pdc_pannello.py`) è un file **generato**. I sorgenti veri stanno in `sorgenti/` (una parte per argomento: nucleo, web, Telegram, impostazioni, manutenzione, dispositivi, controlli, plugin, aggiornamento, comandi; i file con lo stesso prefisso, come `p3_avvisi*.py`, sono una parte sola; in `sorgenti/web/` pagine, stile e script; in `sorgenti/dati/` cataloghi, testi, soglie e schema delle Impostazioni in JSON, che nel codice si richiamano con `DATO("file.chiave")`; in `sorgenti/fonti/<nome>/` tutto ciò che dipende da dove arrivano i dati). Per rigenerarlo:

```
python costruisci.py
```

Serve Python 3.11 o più recente. Gli spazi interni delle schede stanno tutti in `sorgenti/web/css/95_spazi.css`.

## Controlli

Prima di riordinare il codice: `python prove/confronto.py prima.json`, poi la modifica, poi `dopo.json`: i due file devono essere uguali. Dopo ogni modifica:

| Comando | Cosa controlla |
|---|---|
| `python prove/confronto.py` | le risposte del server, prima e dopo |
| `python prove/accesso.py` | chi entra e cosa si può fare da fuori casa |
| `python prove/scritture.py` | ciò che scrive: indirizzi usati dalla pagina, config.json, boost, colori ripetuti nel JavaScript |
| `python prove/coda.py` | la coda degli avvisi (Telegram e notifiche), senza rete |
| `python prove/comandi.py` | le modifiche sulla pompa, con una pompa finta |
| `python prove/ripristino.py` | `ripristina`: rimette ciò che manca e non rovina il database se fallisce |
| `node prove/pagine.js`, `node prove/interazioni.js` | l'HTML delle pagine e l'effetto di click e tocchi, prima e dopo (serve jsdom; uso in testa ai file) |
| `ruff check pdc_pannello.py pdc_strumenti.py plugin_esempio` | stile del Python, sui file costruiti (regole in `ruff.toml`) |
| `zsh prove/misura-python.sh`, `zsh prove/misura-js.sh` | funzioni troppo lunghe o intricate e righe oltre 200 caratteri |

jsdom non disegna: aspetto e spazi si guardano in un browser vero.

Le pagine e i dati che il pannello manda al browser sono compressi (gzip), così su telefono pesano circa un terzo; `app.js` e `app.css` restano nella cache del browser (l'indirizzo cambia a ogni versione) e la prima Dashboard arriva già dentro la pagina. Le note tecniche (architettura, come è fatto il database, come si leggono i dati grezzi, decisioni) sono in [PIANO.md](PIANO.md); la cronologia delle versioni è nel Changelog del pannello. Gli strumenti di appoggio (dump SmartThings/Netatmo, OAuth, esperimenti) sono in `pdc_strumenti.py`, descritti in [strumenti.md](strumenti.md).
