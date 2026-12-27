# Urmet CallMe per Home Assistant (modulo 1083/58A)

Integrazione **non ufficiale**, non affiliata né approvata da Urmet. "Urmet" e "CallMe" sono marchi
dei rispettivi titolari. Realizzata per interoperabilità con un impianto proprio: usala solo sul tuo
account e sul tuo impianto, a tuo rischio. Si registra sul server SIP Urmet come un telefono in più.

**Nelle segnalazioni non allegare** `.ulinphonerc`, log, backup dell'app, utente SIP o MAC.

## Cosa fa
Per ogni modulo:

| Entità | Cosa fa |
|---|---|
| Evento **Campanello** | `ring` / `ring_end` |
| **Apri cancello principale** / **Apri cancello scala** | apre direttamente quel cancello, anche mentre suona |
| **Apri entrambi i cancelli** | apre il principale, cambia telecamera e apre la scala |
| **Apri a chi suona** | risponde e apre il posto esterno che ha chiamato |
| **Guarda cancello principale** / **scala** | autoaccensione con video dal vivo |
| **Guarda chi suona** | risponde allo squillo e mostra il video |
| **Cambia cancello** | passa all'altra telecamera durante il video |
| **Chiudi videochiamata** | chiude (si chiude comunque dopo 60 s senza comandi) |
| **Videocamera** | video della chiamata attiva, a riposo l'ultimo fotogramma |
| **Inquadratura** | spenta / principale / scala / chi suona |
| **Ultima chiamata persa** | dal modulo, aggiornata ogni 15 minuti |
| **Debug DTMF 1 / 2 / 3 / 4** | toni grezzi (porta, cancello, prossima telecamera, canale audio), disabilitati di default |

La videocamera non chiama mai da sola. Se un modulo non ha il cancello scala, disabilita quelle entità.
Non c'è audio.

L'evento di squillo non dice quale dei due posti esterni ha suonato. Per questo i pulsanti
principale/scala, se premuti durante uno squillo, rispondono, chiudono e richiamano
(lo squillo si ferma sui telefoni): il cancello aperto è sempre quello scritto sul pulsante.

## Scheda per la plancia
Controlla gli ID delle entità (dipendono dal nome del modulo).

    type: vertical-stack
    cards:
      - type: picture-entity
        entity: camera.citofono_videocamera
        camera_image: camera.citofono_videocamera
        camera_view: live
        show_state: false
      - type: entities
        entities:
          - sensor.citofono_inquadratura
          - button.citofono_guarda_cancello_principale
          - button.citofono_guarda_cancello_scala
          - button.citofono_cambia_cancello
          - button.citofono_chiudi_videochiamata
          - button.citofono_apri_porta          # "Apri cancello principale" (ID della 0.1)
          - button.citofono_apri_cancello_scala
          - button.citofono_apri_a_chi_suona

## Aggiornamento alla 0.3
Sostituisci la cartella `custom_components/urmet_callme` e riavvia. Non serve riconfigurare.

- Immagine: `ffmpeg` scartava il primo fotogramma chiave; ora viene chiesto di nuovo se non arriva.
- Tempi indicativi: cancello principale 4-5 s, scala circa 9 s; a videochiamata già aperta 1 s.
- Cancello scala: il tono `3` parte solo dopo che il video è arrivato. Senza video il comando
  viene annullato, per non aprire il cancello principale.
- Se la connessione al server è caduta, il comando se ne accorge dopo 6 s e si ricollega.
- Login cloud: email in minuscolo, stessa identificazione dell'app, motivo dell'errore a schermo.

Se dopo il cambio si apre ancora il cancello sbagliato: **Configura** → *Attesa dopo il cambio
cancello* (predefinita 3 s).

Per vedere i tempi nel registro, in `configuration.yaml`:

    logger:
      logs:
        custom_components.urmet_callme: info

## Pulsanti di debug (0.4)
Si abilitano dalla pagina del dispositivo (sezione Diagnostica, entità disabilitate). Inviano il
tono nella videochiamata aperta; se non ce n'è una la aprono (o rispondono allo squillo) e la
lasciano aperta, così si vede l'effetto. Si chiude con **Chiudi videochiamata** o dopo 60 s.
**I toni 1 e 2 possono aprire davvero.** Il tono 4 non fa sentire nulla: l'integrazione non ha audio.

## Prima prova da PC (consigliata)
Serve Python 3.11+ con `cryptography` (e `ffmpeg` per il fermo immagine).

    python tools/callme_cli.py --user cfwXXXXXXXXXXXX --ask-password list
    python tools/callme_cli.py --user cfwXXXXXXXXXXXX --ask-password listen
    python tools/callme_cli.py --user cfwXXXXXXXXXXXX --ask-password snapshot 00:1E:E0:XX:XX:XX foto.jpg
    python tools/callme_cli.py --user cfwXXXXXXXXXXXX --ask-password open 00:1E:E0:XX:XX:XX [--stairs]   # APRE DAVVERO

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
- Verificati sull'impianto: configurazione manuale, campanello, ultima chiamata persa.
- Le correzioni della 0.3 (video, cambio cancello, login cloud) sono provate solo contro un finto
  server.
- Si presume che l'autoaccensione parta sempre dal cancello principale.
- Il modulo gestisce una chiamata alla volta: se è occupato il comando fallisce.
- Urmet può cambiare il servizio in qualsiasi momento.
- Per aprire in automatico valuta bene le condizioni: non legarlo al solo squillo.

## Sicurezza
La cartella dati dell'app contiene l'HA1 SIP (vale come una password), il token push e il cookie
di sessione del cloud: non condividerla e cancella le copie che non servono.
