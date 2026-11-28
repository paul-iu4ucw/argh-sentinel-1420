# argh-sentinel-1420

**A.R.G.H. (Astronomical Radio Ground Hub) – stazione di monitoraggio RFI a 1420 MHz**

Un Raspberry Pi con RTL-SDR e antenna collineare registra 24 ore su 24 le interferenze nella banda protetta 1400–1427 MHz, attorno alla riga dell'idrogeno neutro (1420,406 MHz). Ogni 30 minuti calcola un indice di qualità del sito da 0 a 100 e invia un rapporto JSON ad [argh.space](https://argh.space/dashboard). Serve a sapere quando le osservazioni H I del radiotelescopio sono possibili.

Versione dello script: **4** (24/11/2026).

📖 **Wiki di riferimento:** [Cos'è Sentinel 1420](https://wiki.argh.space/sentinel-panoramica/cose-sentinel-1420)

## Contenuto del repository

| File | A cosa serve |
|---|---|
| `argh_rfi_monitor.py` | Script di acquisizione (versione 4) |
| `install.sh` | Installazione sul Raspberry Pi |
| `requirements.txt` | Librerie Python |
| `argh.env.example` | Modello di configurazione della stazione |
| `argh-rfi.service` | Modello del servizio systemd |
| `docs/` | Documento tecnico, specifica di dati e API, schema dell'antenna, versioni dello script (v1–v3 superate) |

## Hardware

```
Antenna COCO ── LNA SAWbird+ H1 ──── cavo H155 ──── RTL-SDR R820T ── Raspberry Pi 4/5
  (esterno)       (esterno)        (segnale + 5 V)     (interno)         (interno)
```

- Antenna collineare coassiale verticale, 4 elementi, circa 4–5 dBi, in radome di PVC.
- LNA con filtro SAW subito sotto l'antenna, alimentato dal bias-tee dell'SDR.
- RTL-SDR con tuner R820T e bias-tee, guadagno fisso 40,2 dB, AGC disattivato.
- Raspberry Pi 4 (2 GB o più) o 5, alimentatore ufficiale, rete via cavo.
- SDR su porta USB 2.0, con prolunga e ferriti, a qualche metro dall'antenna.

> **Attenzione:** il bias-tee è attivo per default. Se l'antenna è collegata direttamente all'SDR, senza LNA, impostare `ARGH_BIAS_TEE="0"`.

### Antenna (1420 MHz, cavo con VF 0,66)

| Elemento | Taglio consigliato (mm) |
|---|---|
| L1 – stilo λ/4 in cima (da accorciare in taratura) | 55 |
| L2 – lunghezza schermata dello spezzone | 69,5 |
| L3 – lunghezza di taglio dello spezzone | 77,5 |
| 4 radiali alla base, a 45° verso il basso | 53 |
| Estremità dello spezzone (calza + dielettrico + centrale) | 3 + 1 + 3 |

Tolleranza ±0,5 mm. Taratura con NanoVNA, antenna già nel radome: ROS inferiore a 2:1 in 1400–1427 MHz. Costruzione completa nel documento tecnico in `docs/`.

## Installazione sul Raspberry Pi

### 1. Sistema operativo

Con Raspberry Pi Imager scrivere **Raspberry Pi OS Lite 64 bit** (Bookworm), impostando nome host, utente, SSH con chiave pubblica e fuso orario. Poi:

```bash
sudo apt update && sudo apt full-upgrade -y
sudo apt install -y git
sudo reboot
```

L'orario deve essere esatto: `timedatectl` deve mostrare `System clock synchronized: yes`.

### 2. Programma

```bash
git clone https://github.com/paul-iu4ucw/argh-sentinel-1420.git
cd argh-sentinel-1420
bash install.sh
sudo reboot
```

`install.sh` installa i pacchetti, disattiva il driver DVB, crea l'ambiente Python in `~/argh-rfi`, crea `argh.env` e installa il servizio systemd con l'utente corrente (senza avviarlo). Per usare un'altra cartella: `ARGH_INSTALL_DIR=/percorso bash install.sh`.

### 3. Configurazione

```bash
nano ~/argh-rfi/argh.env
```

Compilare almeno:

| Variabile | Contenuto |
|---|---|
| `ARGH_STATION_ID` | Identificativo della stazione |
| `ARGH_LAT`, `ARGH_LON`, `ARGH_ALT` | Posizione dell'antenna |
| `ARGH_ANTENNA` | Descrizione dell'antenna |
| `ARGH_API_KEY` | Chiave della stazione su argh.space |
| `ARGH_PPM` | Errore di frequenza della chiavetta (`rtl_test -p`) |

Le altre variabili sono commentate in [argh.env.example](argh.env.example).

### 4. Prove prima di attivare il servizio

```bash
cd ~/argh-rfi
set -a; . ./argh.env; set +a     # carica la configurazione nel terminale

# senza hardware: dati simulati, non invia nulla
venv/bin/python argh_rfi_monitor.py --simulate --once

# con l'SDR: un rapporto di 60 secondi, senza invio
venv/bin/python argh_rfi_monitor.py --once --no-send --interval 60
```

Senza `--interval`, un rapporto richiede 30 minuti.

### 5. Servizio

```bash
sudo systemctl enable --now argh-rfi
systemctl status argh-rfi
journalctl -u argh-rfi -f
```

Il servizio parte al boot e si riavvia da solo in caso di errore.

### Aggiornamento

```bash
cd ~/argh-sentinel-1420
git pull
bash install.sh      # non sovrascrive argh.env
```

## Opzioni dello script

| Opzione | Effetto |
|---|---|
| `--once` | Un solo rapporto, poi esce |
| `--simulate` | Dati simulati, senza RTL-SDR; non invia mai |
| `--no-send` | Salva solo in locale |
| `--interval N` | Periodo di rapporto in secondi (default 1800) |
| `-v` | Log dettagliato |

Per provare lo script su un PC (anche Windows), senza hardware:

```bash
pip install numpy requests
python argh_rfi_monitor.py --simulate --once
```

## Come funziona

1. Scansiona 1396–1432 MHz alternando due griglie sfalsate, per scartare i ±60 kHz attorno al centro di ogni passo.
2. Calcola lo spettro (FFT da 1024 punti, 64 medie, risoluzione 2,34 kHz) e il rumore di fondo con mediana mobile.
3. Marca come interferiti i canali oltre 5 sigma robuste (minimo 3 dB); la kurtosi spettrale riconosce i segnali impulsivi.
4. Esclude le spurie note della chiavetta (multipli di 14,4 MHz) e le riporta a parte.
5. Ogni 30 minuti calcola l'indice, salva il rapporto e lo invia all'API.

### Classi di qualità

| Classe | Indice | Osservazioni H I |
|---|---|---|
| A | ≥ 90 | Senza restrizioni |
| B | ≥ 75 | Possibili, controllare i segnali principali |
| C | ≥ 50 | Da pianificare nei periodi di classe A o B |
| D | < 50 | Sconsigliate |

I pesi dell'indice sono provvisori. Le potenze sono in dBFS (non calibrate).

## Invio e dati locali

`POST https://argh.space/api/v1/rfi/reports`, con intestazione `Authorization: Bearer <chiave>`, schema `argh.rfi.report/1`.

| Risposta | Comportamento |
|---|---|
| 2xx in JSON, oppure 409 | Consegnato |
| 400, 413, 422 | Rifiutato: va in `rejected.jsonl`, non si ritenta |
| Tutto il resto, errori di rete compresi | Resta in coda (fino a 500) |

File in `~/argh_rfi/`: `reports.jsonl` (tutti i rapporti), `queue.jsonl` (da inviare), `rejected.jsonl`, `state.json` (rumore di fondo degli ultimi 7 giorni), `simulate/` (prove).

## Risoluzione dei problemi

| Sintomo | Controllo |
|---|---|
| `usb_claim_interface error` o chiavetta occupata | Driver DVB ancora attivo (riavviare), oppure il servizio è già in esecuzione: `sudo systemctl stop argh-rfi` |
| Permesso negato sull'USB | `groups` deve contenere `plugdev`; riavviare |
| Errore su `pkg_resources` | `venv/bin/pip install "setuptools<81"` |
| Errore su `rtlsdr_set_dithering` all'avvio | La versione di pyrtlsdr non è compatibile con la librtlsdr di sistema: provare `venv/bin/pip install pyrtlsdr==0.2.93` |
| Avviso `Coordinate 0,0` | `argh.env` non compilato o non caricato |
| Risposta 401 | `ARGH_API_KEY` mancante o errata |
| Alimentazione instabile | `vcgencmd get_throttled` deve rispondere `throttled=0x0` |

## Documentazione

La documentazione di riferimento del progetto è sulla wiki: <https://wiki.argh.space/sentinel-panoramica/cose-sentinel-1420>

In [docs/](docs/) ci sono il documento tecnico della stazione (antenna, LNA, configurazione del Pi, calibrazione, risultati delle prime prove) e la specifica dei dati e dell'API.
