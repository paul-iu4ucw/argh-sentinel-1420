#!/usr/bin/env python3
"""
A.R.G.H. - Stazione di monitoraggio RFI a 1420 MHz
==================================================
Versione 4 (24/11/2026)

Script di acquisizione per Raspberry Pi + RTL-SDR.

Cosa fa:
  1. Scansiona in continuo la banda 1396-1432 MHz con l'RTL-SDR, alternando
     due griglie di passi sfalsate: ogni frequenza viene misurata lontano dal
     centro di almeno uno dei passi, dove la chiavetta produce artefatti.
  2. Per ogni scansione calcola lo spettro (dBFS), stima il rumore di fondo,
     marca i canali interferiti e separa le spurie note della chiavetta.
  3. Ogni 30 minuti riassume le scansioni in un rapporto con l'indice di
     qualita' 0-100 e lo invia all'API di argh.space.
  4. Se l'invio fallisce per un errore temporaneo il rapporto resta in coda;
     se l'API lo rifiuta in modo definitivo finisce in rejected.jsonl.

Novita' della versione 4:
  - indice di qualita' a penalita' graduali (vedi quality_index): niente piu'
    salti di 20 punti quando un segnale supera di poco una soglia;
  - due griglie di scansione alternate ed esclusione di +-60 kHz attorno al
    centro di ogni passo;
  - nel rapporto, "quality_breakdown": i punti tolti da ciascun termine;
  - --simulate non invia mai nulla;
  - top_signals limitato a ARGH_TOP_N (default 5);
  - un rapporto e' consegnato solo se l'API risponde 2xx in JSON (o 409),
    senza seguire redirect;
  - la chiave API si legge solo dalla variabile ARGH_API_KEY (file argh.env);
  - memoria costante: non conserva piu' gli spettri di ogni scansione.

Installazione su Raspberry Pi OS (Bookworm):
  sudo apt install rtl-sdr librtlsdr-dev python3-numpy python3-requests
  pip install pyrtlsdr            (nel venv)
  echo 'blacklist dvb_usb_rtl28xxu' | sudo tee /etc/modprobe.d/rtl-sdr.conf

Uso:
  python3 argh_rfi_monitor.py                 # funzionamento normale
  python3 argh_rfi_monitor.py --once          # un solo rapporto, poi esce
  python3 argh_rfi_monitor.py --simulate --once   # prova senza hardware, non invia

Configurazione: variabili d'ambiente, di solito nel file argh.env caricato dal
servizio systemd (EnvironmentFile=). Vedi la sezione CONFIG.
"""

import argparse
import json
import logging
import math
import os
import signal
import socket
import time
import warnings
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

try:
    import requests
except ImportError:  # l'invio verra' disattivato
    requests = None

SCRIPT_VERSION = 4

# ---------------------------------------------------------------------------
# CONFIG
# ---------------------------------------------------------------------------
CONFIG = {
    # Identita' della stazione
    "station_id": os.getenv("ARGH_STATION_ID", "argh-rfi-01"),
    "latitude": float(os.getenv("ARGH_LAT", "0.0")),
    "longitude": float(os.getenv("ARGH_LON", "0.0")),
    "altitude_m": float(os.getenv("ARGH_ALT", "0.0")),
    "antenna": os.getenv("ARGH_ANTENNA", "COCO verticale"),

    # API argh.space
    "api_url": os.getenv("ARGH_API_URL", "https://argh.space/api/v1/rfi/reports"),
    "api_key": os.getenv("ARGH_API_KEY", ""),
    "api_timeout_s": 20,
    "top_n": int(os.getenv("ARGH_TOP_N", "5")),
    "send_breakdown": os.getenv("ARGH_SEND_BREAKDOWN", "1") == "1",

    # Periodo di rapporto
    "report_interval_s": int(os.getenv("ARGH_REPORT_INTERVAL", "1800")),  # 30 minuti

    # Banda
    "scan_start_mhz": 1396.0,
    "scan_stop_mhz": 1432.0,
    "protected_lo_mhz": 1400.0,   # banda protetta ITU RR 5.340
    "protected_hi_mhz": 1427.0,
    "hi_line_mhz": 1420.405751,   # riga H I
    "hi_window_khz": 1000.0,      # finestra +-500 kHz attorno alla riga

    # SDR
    "sample_rate": 2.4e6,
    "gain_db": float(os.getenv("ARGH_GAIN", "40.2")),  # guadagno fisso, AGC off
    "ppm": int(os.getenv("ARGH_PPM", "0")),
    "bias_tee": os.getenv("ARGH_BIAS_TEE", "1") == "1",
    "fft_size": 1024,             # risoluzione 2,34 kHz
    "n_frames": 64,               # FFT mediate per passo (anche per la kurtosi)
    "usable_fraction": 0.80,      # parte centrale dello spettro usata per passo
    "dc_notch_khz": float(os.getenv("ARGH_DC_NOTCH_KHZ", "60")),  # escluso attorno al centro

    # Rilevamento
    "floor_window_bins": 151,     # mediana mobile per il rumore di fondo
    "k_sigma": 5.0,               # soglia = fondo + k * sigma robusta
    "min_excess_db": 3.0,         # eccesso minimo sul fondo
    "sk_sigma": 3.0,              # soglia della kurtosi spettrale
    "signal_min_occ_pct": 10.0,   # un segnale entra nell'indice se presente >= 10% del tempo

    # Spurie strumentali note: multipli delle frequenze base (MHz) e frequenze
    # singole. Default: armoniche di 14,4 MHz del clock RTL-SDR (quarzo 28,8 MHz).
    "spur_bases_mhz": [float(x) for x in os.getenv("ARGH_SPUR_BASES", "14.4").split(",") if x.strip()],
    "spur_extra_mhz": [float(x) for x in os.getenv("ARGH_SPUR_EXTRA", "").split(",") if x.strip()],
    "spur_tol_khz": float(os.getenv("ARGH_SPUR_TOL_KHZ", "15")),

    # File locali
    "data_dir": Path(os.getenv("ARGH_DATA_DIR", str(Path.home() / "argh_rfi"))),
}

log = logging.getLogger("argh_rfi")
_stop = False


def _handle_stop(signum, frame):
    global _stop
    _stop = True
    log.info("Arresto richiesto (segnale %s)", signum)


# ---------------------------------------------------------------------------
# Sorgenti di campioni
# ---------------------------------------------------------------------------
class RtlSource:
    """Lettura campioni IQ dall'RTL-SDR tramite pyrtlsdr."""

    def __init__(self, cfg):
        warnings.filterwarnings("ignore", message=".*pkg_resources.*")
        from rtlsdr import RtlSdr  # import qui: non serve in simulazione
        self.sdr = RtlSdr()
        self.sdr.sample_rate = cfg["sample_rate"]
        if cfg["ppm"]:
            self.sdr.freq_correction = cfg["ppm"]
        self.sdr.gain = cfg["gain_db"]          # guadagno fisso, AGC del tuner off
        try:
            self.sdr.set_agc_mode(False)
        except Exception:
            pass
        if cfg["bias_tee"]:
            try:
                self.sdr.set_bias_tee(True)
                log.info("Bias-tee attivato (alimentazione LNA)")
            except Exception as e:
                log.warning("Bias-tee non disponibile: %s (usa 'rtl_biast -b 1')", e)
        self.gain = self.sdr.gain

    def read(self, center_hz, n_samples):
        self.sdr.center_freq = center_hz
        self.sdr.read_samples(16384)            # scarta campioni di assestamento
        return self.sdr.read_samples(n_samples)

    def close(self):
        try:
            self.sdr.close()
        except Exception:
            pass


class SimSource:
    """Sorgente simulata per provare lo script senza hardware (non invia mai)."""

    def __init__(self, cfg, seed=None):
        self.fs = cfg["sample_rate"]
        self.rng = np.random.default_rng(seed)
        self.gain = cfg["gain_db"]
        # portanti fittizie: (freq Hz, ampiezza, duty cycle)
        self.carriers = [(1410.2e6, 0.05, 1.0), (1420.9e6, 0.02, 0.3), (1429.5e6, 0.3, 1.0),
                         (1411.2e6, 0.05, 1.0)]   # l'ultima imita la spuria a 14,4 MHz x 98

    def read(self, center_hz, n_samples):
        t = np.arange(n_samples) / self.fs
        x = (self.rng.standard_normal(n_samples) + 1j * self.rng.standard_normal(n_samples)) * 0.01
        for f, a, duty in self.carriers:
            off = f - center_hz
            if abs(off) < self.fs / 2 and self.rng.random() < duty:
                x += a * np.exp(2j * np.pi * off * t)
        # residuo vicino al centro del passo, come nella chiavetta reale
        x += 0.004 * np.exp(2j * np.pi * (-37e3) * t)
        if self.rng.random() < 0.2:             # impulsi tipo radar
            idx = self.rng.integers(0, n_samples - 200, 5)
            for i in idx:
                x[i:i + 200] += 0.5 * np.exp(2j * np.pi * 0.1 * np.arange(200))
        return x

    def close(self):
        pass


# ---------------------------------------------------------------------------
# Griglia di frequenze
# ---------------------------------------------------------------------------
class Grid:
    """
    Tutte le frequenze sono multipli interi del passo di risoluzione df = fs/N.
    Le due griglie di scansione (A e B) sono sfalsate di circa un quarto di
    passo: il centro di ogni passo di una griglia cade a meta' di un passo
    dell'altra, quindi la zona vicina al centro esclusa in una griglia viene
    misurata dall'altra.
    """

    def __init__(self, cfg):
        n = cfg["fft_size"]
        self.df = cfg["sample_rate"] / n
        self.mid = n // 2
        self.keep = int(n * cfg["usable_fraction"] / 2)         # bin per lato
        self.step = 2 * self.keep + 1                             # bin per passo
        self.notch = max(1, int(round(cfg["dc_notch_khz"] * 1e3 / self.df)))
        self.i0 = int(math.ceil(cfg["scan_start_mhz"] * 1e6 / self.df))
        self.i1 = int(math.floor(cfg["scan_stop_mhz"] * 1e6 / self.df))
        self.nbins = self.i1 - self.i0 + 1
        self.offsets = (0, self.step // 4)

    def centers(self, parity):
        off = self.offsets[parity]
        c = self.i0 + self.keep - off
        out = []
        while c - self.keep <= self.i1:
            out.append(c)
            c += self.step
        return out

    def freqs(self):
        return (self.i0 + np.arange(self.nbins)) * self.df


def step_spectrum(iq, cfg):
    """Spettro mediato in dBFS (0 dBFS = sinusoide a fondo scala) e kurtosi spettrale."""
    n, m = cfg["fft_size"], cfg["n_frames"]
    iq = iq[: n * m] - np.mean(iq[: n * m])      # toglie la componente continua
    win = np.hanning(n)
    frames = iq.reshape(m, n) * win
    p = np.abs(np.fft.fftshift(np.fft.fft(frames, axis=1), axes=1)) ** 2
    s1 = p.sum(axis=0)
    s2 = (p ** 2).sum(axis=0)
    psd = s1 / m / (win.sum() ** 2)
    sk = (m + 1) / (m - 1) * (m * s2 / np.maximum(s1 ** 2, 1e-30) - 1)
    return 10 * np.log10(np.maximum(psd, 1e-20)), sk


def running_median(x, w):
    h = w // 2
    xp = np.pad(x, h, mode="reflect")
    win = np.lib.stride_tricks.sliding_window_view(xp, w)
    return np.median(win, axis=1)


def spur_mask(f, cfg):
    tol = cfg["spur_tol_khz"] * 1e3
    mask = np.zeros(len(f), dtype=bool)
    for base in cfg["spur_bases_mhz"]:
        b = base * 1e6
        mask |= np.abs(f - np.round(f / b) * b) <= tol
    for x in cfg["spur_extra_mhz"]:
        mask |= np.abs(f - x * 1e6) <= tol
    return mask


def sweep(source, cfg, grid, parity):
    """Una scansione su una griglia. Restituisce indici di bin (0..nbins-1) e misure."""
    n, m = cfg["fft_size"], cfg["n_frames"]
    j = np.arange(n) - grid.mid
    sel = (np.abs(j) <= grid.keep) & (np.abs(j) > grid.notch)
    idx_all, p_all, sk_all = [], [], []
    for c in grid.centers(parity):
        if _stop:
            return None
        iq = source.read(c * grid.df, n * m + n)
        p_db, sk = step_spectrum(iq, cfg)
        gi = c + j[sel] - grid.i0
        ok = (gi >= 0) & (gi < grid.nbins)
        idx_all.append(gi[ok])
        p_all.append(p_db[sel][ok])
        sk_all.append(sk[sel][ok])
    idx = np.concatenate(idx_all)
    p = np.concatenate(p_all)
    sk = np.concatenate(sk_all)
    order = np.argsort(idx)
    idx, p, sk = idx[order], p[order], sk[order]
    f = (grid.i0 + idx) * grid.df

    floor = running_median(p, cfg["floor_window_bins"])
    resid = p - floor
    sigma = 1.4826 * np.median(np.abs(resid - np.median(resid)))
    thr = max(cfg["k_sigma"] * sigma, cfg["min_excess_db"])
    over = resid > thr
    spur = spur_mask(f, cfg)
    sk_dev = cfg["sk_sigma"] * 2.0 / math.sqrt(m)
    band = (f >= cfg["protected_lo_mhz"] * 1e6) & (f <= cfg["protected_hi_mhz"] * 1e6)
    return {
        "idx": idx, "f": f, "excess": resid,
        "rfi": over & ~spur, "imp": (sk - 1.0) > sk_dev,
        "spur_hit": over & spur,
        "floor_band": float(np.median(floor[band])),
    }


def find_events(s):
    """Gruppi di canali RFI contigui in una scansione."""
    ev = []
    sel = np.flatnonzero(s["rfi"])
    if sel.size == 0:
        return ev
    gidx = s["idx"][sel]
    for g in np.split(sel, np.flatnonzero(np.diff(gidx) > 2) + 1):
        k = g[np.argmax(s["excess"][g])]
        ev.append({"freq_mhz": round(float(s["f"][k]) / 1e6, 4),
                   "excess_db": round(float(s["excess"][k]), 1),
                   "impulsive": bool(s["imp"][g].mean() > 0.5)})
    return ev


class Accumulator:
    """Statistiche per canale su un periodo di rapporto (memoria costante)."""

    def __init__(self, grid):
        nb = grid.nbins
        self.start = datetime.now(timezone.utc)
        self.n = 0
        self.valid = np.zeros(nb)
        self.rfi = np.zeros(nb)
        self.imp = np.zeros(nb)
        self.max_excess = np.full(nb, -np.inf)
        self.spur_hits = np.zeros(nb)
        self.spur_excess = np.full(nb, -np.inf)
        self.floor_band = []
        self.events_band = 0

    def add(self, s, cfg):
        i = s["idx"]
        self.n += 1
        self.valid[i] += 1
        self.rfi[i] += s["rfi"]
        self.imp[i] += s["imp"] & s["rfi"]
        self.max_excess[i] = np.maximum(self.max_excess[i], np.where(s["rfi"], s["excess"], -np.inf))
        self.spur_hits[i] += s["spur_hit"]
        self.spur_excess[i] = np.maximum(self.spur_excess[i], np.where(s["spur_hit"], s["excess"], -np.inf))
        self.floor_band.append(s["floor_band"])
        lo, hi = cfg["protected_lo_mhz"], cfg["protected_hi_mhz"]
        self.events_band += sum(1 for e in find_events(s) if lo <= e["freq_mhz"] <= hi)


# ---------------------------------------------------------------------------
# Indice di qualita'
# ---------------------------------------------------------------------------
def quality_index(occ_band, occ_hi, noise_rise_db, band_signals, hi_signals):
    """
    Indice di qualita' del sito 0-100 (versione 4).

    Si parte da 100 e si tolgono punti per cinque termini:
      1. occupazione della banda 1400-1427 MHz: 2 punti per ogni %
      2. occupazione della finestra H I (+-500 kHz): 3 punti per ogni %
      3. aumento del rumore di fondo oltre 0,5 dB: 4 punti per dB
      4. segnali in banda fuori dalla finestra H I: per ciascuno
         0,1 punti per dB sopra il fondo x frazione di tempo presente;
         in totale al massimo 10 punti
      5. segnali nella finestra H I: per ciascuno
         2 punti per dB sopra il fondo (al massimo 20) x frazione di tempo presente;
         in totale al massimo 40 punti
    band_signals e hi_signals sono liste di (eccesso_dB, frazione_di_tempo 0-1).
    Restituisce (indice, dettaglio dei punti tolti).
    """
    pen = {
        "band_occupancy": 2.0 * occ_band,
        "hi_occupancy": 3.0 * occ_hi,
        "noise_rise": 4.0 * max(0.0, noise_rise_db - 0.5),
        "band_signals": min(10.0, sum(0.1 * max(0.0, e) * p for e, p in band_signals)),
        "hi_signals": min(40.0, sum(min(20.0, 2.0 * max(0.0, e)) * p for e, p in hi_signals)),
    }
    q = max(0.0, min(100.0, 100.0 - sum(pen.values())))
    return q, {k: round(v, 1) for k, v in pen.items()}


def quality_class(q):
    return "A" if q >= 90 else "B" if q >= 75 else "C" if q >= 50 else "D"


def signal_groups(occ, sel, min_occ):
    """Gruppi di canali contigui (entro sel) presenti almeno min_occ % del tempo."""
    idx = np.flatnonzero((occ >= min_occ) & sel)
    if idx.size == 0:
        return []
    return np.split(idx, np.flatnonzero(np.diff(idx) > 2) + 1)


def build_report(acc, cfg, grid, state, gain, simulated=False):
    f = grid.freqs()
    occ = np.where(acc.valid > 0, acc.rfi / np.maximum(acc.valid, 1) * 100.0, 0.0)
    band = (f >= cfg["protected_lo_mhz"] * 1e6) & (f <= cfg["protected_hi_mhz"] * 1e6)
    hi = np.abs(f - cfg["hi_line_mhz"] * 1e6) <= cfg["hi_window_khz"] * 1e3 / 2
    adj = ~band

    floor_band = float(np.median(acc.floor_band))
    hist = [h for h in state.get("floor_hist", []) if time.time() - h[0] < 7 * 86400]
    hist.append([time.time(), floor_band])
    state["floor_hist"] = hist
    noise_rise = floor_band - min(h[1] for h in hist)

    occ_band = float(occ[band].mean())
    occ_hi = float(occ[hi].mean())

    band_sig, hi_sig, n_persist_band, n_persist_hi = [], [], 0, 0
    for g in signal_groups(occ, band, cfg["signal_min_occ_pct"]):
        e = acc.max_excess[g]
        e = float(e[np.isfinite(e)].max()) if np.isfinite(e).any() else 0.0
        p = float(occ[g].max()) / 100.0
        if hi[g].any():
            hi_sig.append((e, p))
            n_persist_hi += p >= 0.5
        else:
            band_sig.append((e, p))
        n_persist_band += p >= 0.5

    q, breakdown = quality_index(occ_band, occ_hi, noise_rise, band_sig, hi_sig)

    # segnali principali: prima in banda, poi per occupazione e intensita'
    top, used = [], []
    for k in np.lexsort((-acc.max_excess, -occ, ~band)):
        if occ[k] <= 0 or len(top) >= cfg["top_n"]:
            break
        near = np.abs(f - f[k]) < 25e3
        peak = np.flatnonzero(near)[np.argmax(acc.max_excess[near])]
        if any(abs(f[k] - u) < 50e3 or abs(f[peak] - u) < 50e3 for u in used):
            continue
        used.append(f[peak])
        top.append({"freq_mhz": round(float(f[peak]) / 1e6, 4),
                    "occupancy_pct": round(float(occ[k]), 1),
                    "max_excess_db": round(float(acc.max_excess[peak]), 1),
                    "in_protected_band": bool(band[k])})

    spurs = []
    hit = np.flatnonzero(acc.spur_hits > 0)
    if hit.size:
        for g in np.split(hit, np.flatnonzero(np.diff(hit) > 2) + 1):
            k = g[np.argmax(acc.spur_excess[g])]
            spurs.append({"freq_mhz": round(float(f[k]) / 1e6, 4),
                          "occupancy_pct": round(float((acc.spur_hits[g] / np.maximum(acc.valid[g], 1)).max() * 100), 1),
                          "max_excess_db": round(float(acc.spur_excess[k]), 1)})

    def mx(sel):
        v = acc.max_excess[sel]
        return float(v.max()) if np.isfinite(v).any() else 0.0

    imp_pct = float(acc.imp[band].sum() / max(acc.rfi[band].sum(), 1) * 100)

    report = {
        "schema": "argh.rfi.report/1",
        "station_id": cfg["station_id"],
        "location": {"lat": cfg["latitude"], "lon": cfg["longitude"], "alt_m": cfg["altitude_m"]},
        "period_start": acc.start.isoformat(timespec="seconds"),
        "period_end": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "sweeps": acc.n,
        "band_mhz": [cfg["protected_lo_mhz"], cfg["protected_hi_mhz"]],
        "metrics": {
            "quality_index": round(q, 1),
            "quality_class": quality_class(q),
            "occupancy_protected_pct": round(occ_band, 3),
            "occupancy_hi_window_pct": round(occ_hi, 3),
            "occupancy_adjacent_pct": round(float(occ[adj].mean()), 3),
            "noise_floor_dbfs": round(floor_band, 2),
            "noise_rise_db": round(noise_rise, 2),
            "rfi_events_protected": acc.events_band,
            "persistent_signals_protected": int(n_persist_band),
            "persistent_signals_hi_window": int(n_persist_hi),
            "impulsive_pct": round(imp_pct, 1),
            "max_excess_protected_db": round(mx(band), 1),
            "max_excess_adjacent_db": round(mx(adj), 1),
        },
        "top_signals": top,
        "instrument_spurs": spurs,
        "config": {
            "sdr": "rtl-sdr",
            "gain_db": gain,
            "resolution_khz": round(grid.df / 1e3, 2),
            "antenna": cfg["antenna"],
            "threshold_k_sigma": cfg["k_sigma"],
            "script_version": SCRIPT_VERSION,
        },
        "host": host_health(),
    }
    if cfg["send_breakdown"]:
        report["quality_breakdown"] = breakdown
    if simulated:
        report["simulated"] = True
    return report


def host_health():
    h = {"hostname": socket.gethostname()}
    try:
        h["cpu_temp_c"] = round(int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000, 1)
    except Exception:
        pass
    try:
        h["uptime_h"] = round(float(Path("/proc/uptime").read_text().split()[0]) / 3600, 1)
    except Exception:
        pass
    return h


# ---------------------------------------------------------------------------
# Invio e salvataggio
# ---------------------------------------------------------------------------
DELIVERED, RETRY, REJECTED = "delivered", "retry", "rejected"


def post_report(report, cfg):
    """DELIVERED, RETRY (errore temporaneo) o REJECTED (errore definitivo)."""
    if requests is None:
        log.error("Modulo 'requests' non installato")
        return RETRY
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if cfg["api_key"]:
        headers["Authorization"] = "Bearer " + cfg["api_key"]
    try:
        r = requests.post(cfg["api_url"], json=report, headers=headers,
                          timeout=cfg["api_timeout_s"], allow_redirects=False)
    except Exception as e:
        log.warning("Invio fallito: %s", e)
        return RETRY
    body = r.text[:300]
    is_json = "json" in r.headers.get("Content-Type", "")
    if (200 <= r.status_code < 300 and is_json) or r.status_code == 409:
        if any(w in body.lower() for w in ("invalid", "non valido", "error")):
            log.warning("API: rapporto accettato ma segnalato: %s", body)
        return DELIVERED
    log.warning("API ha risposto %s (%s): %s", r.status_code, r.headers.get("Content-Type", "?"), body)
    if r.status_code in (400, 413, 422):
        return REJECTED
    return RETRY


def deliver(report, cfg, send=True):
    d = cfg["data_dir"]
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "reports.jsonl", "a") as fh:
        fh.write(json.dumps(report) + "\n")
    if not send:
        return
    queue = d / "queue.jsonl"
    pending = []
    if queue.exists():
        pending = [json.loads(line) for line in queue.read_text().splitlines() if line.strip()]
        pending = [r for r in pending if not r.get("simulated")]
    pending.append(report)
    left, sent, rejected = [], 0, []
    for rep in pending:
        if left:
            left.append(rep)
            continue
        res = post_report(rep, cfg)
        if res == DELIVERED:
            sent += 1
        elif res == REJECTED:
            rejected.append(rep)
        else:
            left.append(rep)
    if rejected:
        with open(d / "rejected.jsonl", "a") as fh:
            for rep in rejected:
                fh.write(json.dumps(rep) + "\n")
        log.error("%d rapporti rifiutati dall'API, salvati in rejected.jsonl", len(rejected))
    if left:
        queue.write_text("".join(json.dumps(r) + "\n" for r in left[-500:]))
        log.warning("%d rapporti in coda per il prossimo tentativo", len(left))
    elif queue.exists():
        queue.unlink()
    log.info("Inviati %d rapporti", sent)


def load_state(cfg):
    try:
        return json.loads((cfg["data_dir"] / "state.json").read_text())
    except Exception:
        return {}


def save_state(cfg, state):
    cfg["data_dir"].mkdir(parents=True, exist_ok=True)
    (cfg["data_dir"] / "state.json").write_text(json.dumps(state))


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="A.R.G.H. monitor RFI 1420 MHz (v%d)" % SCRIPT_VERSION)
    ap.add_argument("--once", action="store_true", help="un solo rapporto, poi esce")
    ap.add_argument("--simulate", action="store_true", help="dati simulati, senza RTL-SDR (non invia mai)")
    ap.add_argument("--no-send", action="store_true", help="non inviare all'API, salva solo in locale")
    ap.add_argument("--interval", type=int, help="periodo di rapporto in secondi (default 1800)")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()

    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    cfg = dict(CONFIG)
    if a.interval:
        cfg["report_interval_s"] = a.interval
    send = not (a.no_send or a.simulate)
    if a.simulate:
        cfg["data_dir"] = cfg["data_dir"] / "simulate"
    if send and not cfg["api_key"]:
        log.warning("ARGH_API_KEY non impostata: l'API rispondera' 401 e i rapporti resteranno in coda")
    if cfg["latitude"] == 0.0 and cfg["longitude"] == 0.0:
        log.warning("Coordinate 0,0: carica argh.env (ARGH_LAT, ARGH_LON)")

    grid = Grid(cfg)
    source = SimSource(cfg, seed=1) if a.simulate else RtlSource(cfg)
    log.info("Stazione %s, v%d, %d/%d passi per griglia, rapporto ogni %d s%s",
             cfg["station_id"], SCRIPT_VERSION, len(grid.centers(0)), len(grid.centers(1)),
             cfg["report_interval_s"], " (simulazione, nessun invio)" if a.simulate else "")
    state = load_state(cfg)
    parity = 0
    try:
        while not _stop:
            acc = Accumulator(grid)
            t_end = time.time() + cfg["report_interval_s"]
            while time.time() < t_end and not _stop:
                s = sweep(source, cfg, grid, parity)
                parity ^= 1
                if s is not None:
                    acc.add(s, cfg)
                if a.simulate and a.once and acc.n >= 6:
                    break
            if acc.n < 2:
                continue
            report = build_report(acc, cfg, grid, state, source.gain, simulated=a.simulate)
            save_state(cfg, state)
            m = report["metrics"]
            log.info("Qualita' %s (%s) | occ. banda %.2f%% | occ. H I %.2f%% | fondo %.1f dBFS | "
                     "spurie note %d | punti tolti %s",
                     m["quality_index"], m["quality_class"], m["occupancy_protected_pct"],
                     m["occupancy_hi_window_pct"], m["noise_floor_dbfs"],
                     len(report["instrument_spurs"]), report.get("quality_breakdown", ""))
            deliver(report, cfg, send=send)
            if a.once:
                print(json.dumps(report, indent=2))
                break
    finally:
        source.close()


if __name__ == "__main__":
    main()

# ---------------------------------------------------------------------------
# Servizio systemd: /etc/systemd/system/argh-rfi.service
#
# [Unit]
# Description=A.R.G.H. monitor RFI 1420 MHz
# After=network-online.target
# Wants=network-online.target
#
# [Service]
# Type=simple
# User=admin
# WorkingDirectory=/home/admin/argh-rfi
# EnvironmentFile=/home/admin/argh-rfi/argh.env
# Environment=PYTHONUNBUFFERED=1
# ExecStart=/home/admin/argh-rfi/venv/bin/python argh_rfi_monitor.py
# Restart=always
# RestartSec=30
#
# [Install]
# WantedBy=multi-user.target
#
# File argh.env (chmod 600):
#   ARGH_STATION_ID="argh-rfi-01"
#   ARGH_LAT="44.666"
#   ARGH_LON="10.4788"
#   ARGH_ALT="121"
#   ARGH_ANTENNA="COCO 4 el. verticale"
#   ARGH_GAIN="40.2"
#   ARGH_API_KEY="..."
# ---------------------------------------------------------------------------
