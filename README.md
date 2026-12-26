# Urmet CallMe per Home Assistant (modulo 1083/58A)

Integrazione non ufficiale. Si registra sul server SIP Urmet come un telefono in più.

## Cosa fa
Per ogni modulo:

| Entità | Note |
|---|---|
| Evento **Campanello** | `ring` / `ring_end` (con `answered_elsewhere`) |
| Pulsante **Apri porta** | se sta suonando, risponde e apre (lo squillo si ferma sugli altri telefoni) |
| Pulsante **Apri cancello** | disabilitato di default (secondo comando) |
| **Videocamera** | disabilitata di default: fermo immagine, al massimo uno al minuto |
| Sensore **Ultima chiamata persa** | dal modulo, aggiornato ogni 15 minuti |

Più un sensore di connessione e l'evento sul bus `urmet_callme_ring` (`mac`, `name`).

Non fa: audio bidirezionale, video in diretta.

## Prima prova da PC (consigliata)
Serve Python 3.11+ con `cryptography` (e `ffmpeg` per il fermo immagine).

    python tools/callme_cli.py --user cfwXXXXXXXXXXXX --ask-password list
    python tools/callme_cli.py --user cfwXXXXXXXXXXXX --ask-password listen
    python tools/callme_cli.py --user cfwXXXXXXXXXXXX --ask-password snapshot 00:1E:E0:XX:XX:XX foto.jpg
    python tools/callme_cli.py --user cfwXXXXXXXXXXXX --ask-password open 00:1E:E0:XX:XX:XX   # APRE DAVVERO

Al posto di `--ask-password` puoi usare `--ulinphonerc percorso/.ulinphonerc` (il file
`files/.ulinphonerc` nella cartella dati dell'app). Con `-v` vedi il dettaglio degli errori.

## Installazione
1. Copia `custom_components/urmet_callme` in `config/custom_components/`.
2. Riavvia Home Assistant.
3. Impostazioni → Dispositivi e servizi → Aggiungi integrazione → **Urmet CallMe**.
4. Scegli:
   - **account CallMe** (email e password): l'account SIP viene letto dal cloud;
   - **manuale**: utente `cfw…` (non quello `cfwunique…`) e password SIP, oppure il valore `ha1`
     della sezione `[auth_info_N]` di `.ulinphonerc` con lo stesso `username`.

## Esempio di automazione

    alias: Notifica citofono
    triggers:
      - trigger: event
        event_type: urmet_callme_ring
    actions:
      - action: notify.notify
        data:
          message: "Suonano a {{ trigger.event.data.name }}"

## Limiti e stato
- Provata solo contro un finto server (`tests/test_fake_server.py`), **non** contro Urmet
  né dentro un Home Assistant reale. L'autenticazione è stata confrontata con il log dell'app.
- Il login via cloud è ricostruito dal codice: se fallisce usa la modalità manuale.
- Il fermo immagine è una chiamata di autoaccensione: non è disponibile mentre suona.
- Il modulo gestisce una chiamata alla volta: se è occupato il comando fallisce.
- Urmet può cambiare il servizio in qualsiasi momento.
- Per aprire la porta in automatico, valuta bene le condizioni: non legarla al solo squillo.

## Sicurezza
La cartella dati dell'app contiene l'HA1 SIP (vale come una password), il token push e il cookie
di sessione del cloud: non condividerla e cancella le copie che non servono.
