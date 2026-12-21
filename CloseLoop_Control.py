"""
Requirements: pip install bleak numpy scipy matplotlib xlsxwriter
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import ctypes
import dataclasses
import itertools
import logging
import math
import os
import queue
import signal
import struct
import subprocess
import sys
import threading
import time
from array import array
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from logging.handlers import QueueHandler, QueueListener
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Tuple

import numpy as np
import xlsxwriter
from bleak import BleakClient, BleakScanner
from scipy.signal import butter, filtfilt, find_peaks

# ============================================================
# ★ Run mode
# ============================================================
STARTUP_WAIT_S = 4.0       # at start: pump off, wait this long, zero the pressure sensor, then inflate
AUTO_START = True          # True = inflate automatically after start-up (zeroing); False = wait for the start command
RUN_HOURS = 0.0            # total run time (hours); 0 = run until Ctrl+C or quit
AUTO_RESTART_S = 60.0      # after a non-manual stop (device safety shut-off, data interruption, device reset, start
                           # pressure not reached...) re-inflate after this long; 0 = never; never after off
AUTO_RESTART_MAX = 3       # at most this many auto re-inflations within 30 min; then stay deflated until start

INFLATE_TIMEOUT_S = 45.0   # start pressure not reached this long after inflating began -> deflate (slower with a leak)
DEFLATED_MMHG = 5.0        # below this after deflation = "fully deflated" (only used to log the deflation time)
AUTO_ZERO = True           # also re-zero before each later inflation (pump off >= 30 s, stable); always at start

P_START_MMHG = 90.0        # starting pressure
P_STEP_MMHG = 5.0          # pressure increase per step
STEP_INTERVAL_S = 20.0      # evaluation interval (minimum time between two steps)
P_MAX_MMHG = 140.0         # maximum pressure; <= DEV_TARGET_MAX; a lower device limit is detected; command: pmax 130
SETTLE_S = 5               # after each step, wait this long (pressure settling) before evaluating
REACH_TOL_MMHG = 3.0       # starting pressure reached when the 0.5 s mean is within starting pressure ± this value

SQI_RANGE = (0.85, 1.00)        # SQI range of a good beat (command: sqi 0.7 1)
SQI_GOOD_PCT = 85.0             # required good-% (command: pct 95)
BEAT_HR_RANGE = (40.0, 180.0)   # heart-rate range, bpm (command: hr 40 180)
BEAT_INT_TOL_PCT = 20.0         # interval tolerance, % (command: int 30)
BEAT_AMP_RANGE = (0.8, 1.3)     # amplitude range, x the interval's median amplitude (command: amp 0.5 2)

SEGMENT_MIN = 30.0         # length of each file (min); 30 min ≈ 180,000 rows ≈ 7 MB; at most 150 min (Excel limit)
                           # files are also split during inflation; consecutive files are fully continuous
SAVE_CSV = False           # True = also save each file as CSV (>10x faster than xlsx to read with Python / MATLAB)

BLE_NAME = "SPO2_HR_RR"    # BLE name of the device (containing this text is enough; case-insensitive)
BLE_ADDRESS = None         # None = find by name or service UUID; else connect only to this address
                           # (e.g. "AA:BB:CC:DD:EE:FF"; on macOS a system-assigned UUID, shown in the log)
SERVICE_UUID = "0000ffe0-0000-1000-8000-00805f9b34fb"     # else find the device by its advertised service UUID
DATA_CHAR_UUID = "0000ffe1-0000-1000-8000-00805f9b34fb"   # data notifications (one 20-byte frame per sample)
CTRL_CHAR_UUID = "0000ffe2-0000-1000-8000-00805f9b34fb"   # control commands (written as text: "t90", "off", "zero")
BLE_SCAN_TIMEOUT_S = 10.0  # maximum duration of each scan
BLE_CONNECT_TIMEOUT_S = 15.0


FS = 100.0                     # device sampling rate (Hz)
DEV_TARGET_MAX = 140.0         # upper bound for the maximum pressure; a lower device limit is detected while running
FIRST_DATA_TIMEOUT_S = 60.0    # at start, wait at most this long (BLE scan, connection, first data frame)
BLE_RETRY_S = 2.0              # retry after this long when the device is not found or the BLE link drops
BLE_WRITE_TIMEOUT_S = 1.0      # time to wait for the device to acknowledge a control command
SQI_PREROLL_S = 3.0            # extra 3 s of data before each evaluation (filter start-up, template)
LIVE_SQI_S = 5.0               # the live SQI uses the latest this many seconds of data (updated every second)
CMD_ACK_TIMEOUT_S = 1.0        # time to wait for the device to carry out a command; resent after that
DATA_STALL_S = 3.0             # no data for longer than this = data interruption
DEFLATE_WATCH_S = 60.0         # watch the pressure for at most this long after deflation (to log the deflation time)
AUTO_ZERO_MIN_OFF_S = 30.0     # re-zero only after the pump has been off at least this long
AUTO_ZERO_MAX_STD = 1.0        # zero only if the 5 s pressure SD is below this (mmHg)
AUTO_ZERO_MAX_ABS = 15.0       # the device only accepts a zero offset within ±15 mmHg
ANCHOR_INTERVAL_S = 10.0       # interval between PC clock anchors (follows the PC's network time sync)
CLOCK_JUMP_S = 1.0             # new file when the PC clock jumps by more than this (resume from sleep, clock changed)
STATUS_ACTIVE_S = 10.0         # interval of the console status line while inflated (s) (plus one line per evaluation)
STATUS_REST_S = 10.0           # interval of the console status line while not inflated (s)

IR_DISPLAY_SECONDS = 4         # IR plot window (s)
P_DISPLAY_MINUTES = 2          # pressure plot window (min)
PLOT_UPDATE_MS = 300

MODE_NAMES = {0: "OFF", 1: "MANUAL", 2: "PID"}
FAULT_NAMES = {
    0: "",
    1: "user command",
    2: "over-pressure",
    3: "pressure sensor fault",
    4: "I2C write failed",
    5: "target not reached at max voltage (leak?)",
    6: "BLE disconnected",
    7: "MP8859 error",
}
PHASE_NAMES = ("rest", "inflate", "hold", "deflate", "adjust")
PHASE_CODE = {name: i for i, name in enumerate(PHASE_NAMES)}
ACTIVE_STATES = ("inflate_cmd", "inflate", "control", "deflate_cmd")
DATA_HEADERS = ["Timestamp", "t_s", "Pressure_mmHg", "Target_mmHg", "IR", "RED", "Phase", "Cycle"]


# ============================================================
# Data frames (BLE notifications, 20 bytes, little-endian)
# ============================================================
FRAME_FMT = "<IIIhhHBB"        # ts ms, IR, RED, pressure x10, target x10, pump V x100, flags, seq number (0-255)
FRAME_SIZE = struct.calcsize(FRAME_FMT)


class Sample(NamedTuple):
    dev_ms: int       # device timestamp (ms)
    seq: int          # sample number (the wrapping 0-255 frame number unwrapped by timestamp; a gap = lost samples)
    ir: int
    red: int
    pressure: float   # measured pressure, mmHg (unfiltered, includes the pulse)
    target: float     # target pressure, mmHg (0 outside PID mode)
    vout: float       # pump voltage, V
    mode: int         # 0 OFF / 1 MANUAL / 2 PID
    fault: int        # last shut-off reason
    t_recv: float     # time this frame was received (time.perf_counter)


# ============================================================
# Signal quality: SQI values (fixed algorithm) + quality standard (adjustable decision rules)
# ============================================================
class Beat(NamedTuple):
    t_start: float       # device time (s)
    t_end: float
    dur_s: float         # beat duration (s)
    hr: float            # 60 / duration (bpm)
    int_dev_pct: float   # deviation of the interval from the interval median (%)
    amp_ratio: float     # amplitude / median amplitude of the interval
    sqi: float           # SQI value: correlation with the median waveform of the other beats of the interval (-1..1)
    overlap_s: float     # time counted in this evaluation (s)


@dataclass
class SqiAnalysis:
    """Per-beat analysis of one interval (no decision thresholds)"""
    beats: List[Beat]
    eval_s: float = 0.0               # evaluated time (an unfinished last beat is left out)
    hr: float = float("nan")          # heart rate of the interval (from the median beat duration)
    pi_pct: float = float("nan")      # perfusion index = median beat amplitude / DC x 100%
    sqi_median: float = float("nan")
    sqi_min: float = float("nan")
    note: str = ""


@dataclass
class QualityStandard:
    """
    Quality standard: what counts as a "good beat" and the good-% required.
    Only used for decisions; not used in computing the SQI values
    """
    sqi_lo: float = SQI_RANGE[0]
    sqi_hi: float = SQI_RANGE[1]
    good_pct: float = SQI_GOOD_PCT
    hr_min: float = BEAT_HR_RANGE[0]
    hr_max: float = BEAT_HR_RANGE[1]
    int_tol_pct: float = BEAT_INT_TOL_PCT
    amp_lo: float = BEAT_AMP_RANGE[0]
    amp_hi: float = BEAT_AMP_RANGE[1]

    def check(self) -> Optional[str]:
        if not -1.0 <= self.sqi_lo < self.sqi_hi <= 1.0:
            return "the SQI range must satisfy -1 <= low < high <= 1"
        if not 0 < self.good_pct <= 100:
            return "the required good-% must be within 0-100%"
        if not 20 <= self.hr_min < self.hr_max <= 250:
            return "the heart-rate range must satisfy 20 <= low < high <= 250 bpm"
        if not 1 <= self.int_tol_pct <= 100:
            return "the interval tolerance must be within 1-100%"
        if not 0 < self.amp_lo < 1 < self.amp_hi <= 20:
            return "the amplitude range must satisfy 0 < low < 1 < high <= 20"
        return None

    def beat_ok(self, b: Beat) -> bool:
        return (self.sqi_lo <= b.sqi <= self.sqi_hi and self.hr_min <= b.hr <= self.hr_max
                and abs(b.int_dev_pct) <= self.int_tol_pct and self.amp_lo <= b.amp_ratio <= self.amp_hi)

    def judge(self, a: SqiAnalysis) -> Tuple[float, int, List[bool]]:
        """Judge an analysis with this standard: returns (good-%, number of good beats, good flag of every beat)"""
        flags = [self.beat_ok(b) for b in a.beats]
        if a.eval_s < 1.0:
            return 0.0, sum(flags), flags
        cov = sum(b.overlap_s for b, ok in zip(a.beats, flags) if ok)
        return 100.0 * min(1.0, cov / a.eval_s), sum(flags), flags

    def describe(self) -> str:
        return (f"SQI range {self.sqi_lo:g}-{self.sqi_hi:g}, required good-% >= {self.good_pct:g}%; "
                f"HR {self.hr_min:g}-{self.hr_max:g} bpm, interval tolerance +-{self.int_tol_pct:g}%, "
                f"amplitude {self.amp_lo:g}-{self.amp_hi:g}x median")

    def rules_text(self) -> str:
        return (f"HR {self.hr_min:g}-{self.hr_max:g} bpm, interval +-{self.int_tol_pct:g}%, "
                f"amplitude {self.amp_lo:g}-{self.amp_hi:g}x median")

    def text_en(self) -> str:
        return f"SQI {self.sqi_lo:g}-{self.sqi_hi:g}, good >= {self.good_pct:g}%, {self.rules_text()}"

    def short(self) -> str:
        return f"std: SQI {self.sqi_lo:g}-{self.sqi_hi:g}, need {self.good_pct:g}%"


class BeatSqi:
    """
    Per-beat SQI of the IR data in [t_start, t_end] (device ms):
      * 0.5-5 Hz band-pass; beats found adaptively from the heart rate (valley to valley)
      * SQI value of a beat = correlation between the beat (resampled to 64 points) and the median waveform of
        the other beats of the interval (leave-one-out; with fewer than 3 beats in the interval, the template
        is completed with the nearest earlier beats)
      * also gives every beat's heart rate, interval deviation and amplitude ratio, and the evaluated time.
        Whether a beat is good is decided by QualityStandard
    """

    def __init__(self, fs: float = FS, preroll_s: float = SQI_PREROLL_S, shape_n: int = 64):
        self.fs = fs
        self.preroll_s = preroll_s
        self.shape_n = shape_n
        self.b, self.a = butter(2, (0.5, 5.0), btype="bandpass", fs=fs)

    def analyze(self, t_ms, ir, t_start_ms: float, t_end_ms: float, settle_s: float = 0.0) -> SqiAnalysis:
        res = SqiAnalysis([])
        t_ms = np.asarray(t_ms, dtype=float)
        ir = np.asarray(ir, dtype=float)
        m = (t_ms >= t_start_ms - self.preroll_s * 1000.0) & (t_ms <= t_end_ms)
        if m.sum() < self.fs * 2:
            res.note = "no data"
            return res
        ts, xs = t_ms[m] / 1000.0, ir[m]
        tu = np.arange(ts[0], ts[-1], 1.0 / self.fs)
        if len(tu) < self.fs * 2:
            res.note = "no data"
            return res
        x = np.interp(tu, ts, xs)
        dc = float(np.mean(x))
        if float(np.std(x)) < 1e-9:
            res.note = "flat signal"
            return res
        xf = filtfilt(self.b, self.a, x - dc)
        n = len(xf)
        nfft = 4 * n
        spec = np.abs(np.fft.rfft(xf * np.hanning(n), nfft)) ** 2
        f = np.fft.rfftfreq(nfft, 1.0 / self.fs)
        band = (f >= 0.7) & (f <= 3.5)
        f0 = float(f[band][np.argmax(spec[band])])
        valleys, _ = find_peaks(-xf, distance=max(1, int(0.6 * self.fs / f0)), prominence=0.3 * float(np.std(xf)))
        ta = t_start_ms / 1000.0 + settle_s
        tb = t_end_ms / 1000.0
        if ta >= tb - 0.5:
            res.note = "interval too short"
            return res
        res.eval_s = tb - ta
        if len(valleys) < 2:
            res.note = "no beats"
            return res
        spans = [(valleys[i], valleys[i + 1]) for i in range(len(valleys) - 1)]
        st = np.array([tu[a] for a, _ in spans])
        en = np.array([tu[b] for _, b in spans])
        idx = np.flatnonzero((en > ta) & (st < tb))
        if len(idx) == 0:
            res.note = "no beats"
            return res
        pool = list(idx)                       # template: this interval's beats (+ nearest earlier ones if < 3)
        k = int(idx[0]) - 1
        while len(pool) < 3 and k >= 0:
            pool.insert(0, k)
            k -= 1
        shapes, amps, durs = {}, {}, {}
        for i in pool:
            a, b = spans[i]
            seg = xf[a:b + 1]
            sh = np.interp(np.linspace(0, len(seg) - 1, self.shape_n), np.arange(len(seg)), seg)
            sd = float(sh.std())
            shapes[i] = (sh - sh.mean()) / sd if sd > 0 else np.zeros(self.shape_n)
            amps[i] = float(seg.max() - seg.min())
            durs[i] = (b - a) / self.fs
        med_amp = float(np.median([amps[i] for i in idx]))
        med_dur = float(np.median([durs[i] for i in idx]))
        last_v = float(tu[valleys[-1]])
        tb_eff = last_v if (last_v < tb and tb - last_v <= 1.5 * med_dur) else tb   # unfinished last beat left out
        beats = []
        for i in idx:
            others = [shapes[j] for j in pool if j != i]
            c = float("nan")
            if others:
                tmpl = np.median(np.vstack(others), axis=0)
                tsd = float(tmpl.std())
                c = float(np.dot(shapes[i], (tmpl - tmpl.mean()) / tsd) / self.shape_n) if tsd > 0 else 0.0
            d = durs[i]
            beats.append(Beat(float(st[i]), float(en[i]), d, 60.0 / d, 100.0 * (d - med_dur) / med_dur,
                              amps[i] / med_amp if med_amp > 0 else float("nan"), c,
                              max(0.0, min(float(en[i]), tb_eff) - max(float(st[i]), ta))))
        res.beats = beats
        res.eval_s = float(max(tb_eff - ta, 0.0))
        res.hr = 60.0 / med_dur
        res.pi_pct = 100.0 * med_amp / dc if dc > 0 else float("nan")
        sq = [b.sqi for b in beats if np.isfinite(b.sqi)]
        if sq:
            res.sqi_median = float(np.median(sq))
            res.sqi_min = float(np.min(sq))
        if res.eval_s < 1.0:
            res.note = "too few complete beats"
        return res


# ============================================================
# Time: device clock -> PC clock
# ============================================================
def wall_minus_perf() -> float:
    """
    Accurate estimate of time.time() - time.perf_counter().
    On Windows, older Python versions resolve time.time() to only ~15.6 ms; sampling it at the moment it
    ticks gives an error < 0.1 ms.
    """
    t0 = time.time()
    deadline = time.perf_counter() + 0.05
    while True:
        p = time.perf_counter()
        t = time.time()
        if t != t0 or p > deadline:
            return t - p


class ClockFit(NamedTuple):
    """Device time -> local perf_counter: perf = dev_s + a + b * (dev_s - x0)"""
    a: float
    b: float          # crystal frequency difference between the two sides (e.g. 40 ppm = 4e-5)
    x0: float
    full: bool        # True = this segment was long enough to fit the frequency difference from its own data


def fit_device_clock(dev_s: np.ndarray, recv: np.ndarray, prior: Optional[ClockFit] = None,
                     continues: bool = False) -> ClockFit:
    """
    Take the minimum of (receive time - device time) in every 10 s (the frame with the shortest transfer
    delay) and fit a line to these points that follows the lower envelope (a delay cannot be negative); this
    also corrects the crystal frequency difference between the two sides (of the order of 0.1 s per hour in
    long recordings). With too little data (< 20 s), the frequency difference of the previous file is used;
    if this segment directly follows the previous one, the previous line is kept so that time stays
    continuous across files.
    """
    off = recv - dev_s
    x0 = float(dev_s[0])
    blk = np.floor((dev_s - x0) / 10.0).astype(np.int64)
    order = np.lexsort((off, blk))                          # sort by block, then by off
    first = np.ones(len(order), dtype=bool)
    first[1:] = blk[order][1:] != blk[order][:-1]
    idx = order[first]                                      # the point with the smallest off in each 10 s block
    x, y = dev_s[idx] - x0, off[idx]
    if len(idx) >= 3 and x.max() - x.min() >= 20.0:
        keep = np.ones(len(x), dtype=bool)
        for _ in range(3):
            A = np.vstack([np.ones(int(keep.sum())), x[keep]]).T
            (a, b), *_ = np.linalg.lstsq(A, y[keep], rcond=None)
            new_keep = (y - (a + b * x)) <= 0.002              # drop blocks with a larger delay
            if new_keep.sum() < 3 or (new_keep == keep).all():
                break
            keep = new_keep
        if abs(b) <= 1e-3:                                     # > 1000 ppm is implausible: treat as short data below
            a += min(0.0, float(np.min(y - (a + b * x))))
            return ClockFit(float(a), float(b), x0, True)
    b = prior.b if prior is not None else 0.0
    a = float(np.min(off - b * (dev_s - x0)))
    if continues and prior is not None:
        a_prev = prior.a + prior.b * (x0 - prior.x0)           # previous segment's line extrapolated to this one
        if a - 0.005 <= a_prev <= a + 0.0005:                   # keep it if it fits (no negative delay, small gap)
            a = a_prev
    return ClockFit(a, b, x0, False)


def map_dev_to_wall(fit: ClockFit, dev_ms, anchor_perf: np.ndarray, anchor_wmp: np.ndarray) -> np.ndarray:
    """
    Device time (ms) -> PC clock (Unix seconds, to the millisecond).
    perf_counter -> PC clock is interpolated between anchors, following the PC's network time sync
    """
    dev_s = np.asarray(dev_ms, dtype=np.float64) / 1000.0
    perf_est = dev_s + fit.a + fit.b * (dev_s - fit.x0)
    return np.round(perf_est + np.interp(perf_est, anchor_perf, anchor_wmp), 3)


def device_to_wall(dev_ms: np.ndarray, recv: np.ndarray, anchor_perf: np.ndarray, anchor_wmp: np.ndarray,
                   prior: Optional[ClockFit] = None, continues: bool = False) -> Tuple[np.ndarray, ClockFit]:
    """
    Convert device timestamps to the PC clock. The spacing between samples comes entirely from the device
    clock, so relative times are exact; the absolute error depends on the BLE transfer delay (aligned to the
    frame with the shortest delay in every 10 s) and on the PC clock itself.
    """
    fit = fit_device_clock(np.asarray(dev_ms, dtype=np.float64) / 1000.0, recv, prior, continues)
    return map_dev_to_wall(fit, dev_ms, anchor_perf, anchor_wmp), fit


def utc_offset_s(ts: float) -> float:
    return datetime.fromtimestamp(ts).astimezone().utcoffset().total_seconds()


def excel_serial(wall: np.ndarray) -> np.ndarray:
    """Unix seconds -> Excel date serial numbers (local time); faster than building a datetime per row"""
    off0, off1 = utc_offset_s(float(wall[0])), utc_offset_s(float(wall[-1]))
    if off0 == off1:
        local = wall + off0
    else:                                                       # a daylight-saving change within this segment
        local = wall + np.array([utc_offset_s(float(w)) for w in wall])
    return local / 86400.0 + 25569.0


def clock_after(sec: float) -> str:
    return datetime.fromtimestamp(time.time() + max(0.0, sec)).strftime("%H:%M:%S")


def mmss(sec: float) -> str:
    m, s = divmod(int(max(0.0, sec)), 60)
    return f"{m:02d}:{s:02d}"


def rnd(x, nd: int):
    """Round; None / NaN -> None (left blank in Excel)"""
    if x is None:
        return None
    x = float(x)
    return round(x, nd) if np.isfinite(x) else None


# ============================================================
# BLE link: a background thread runs the BLE event loop; scan -> connect -> subscribe to data notifications;
# reconnects automatically after a drop
# ============================================================
class BleLink:
    def __init__(self, name: str, address: Optional[str], log: logging.Logger):
        self.name = name or ""
        self.address = address            # given address, or that of the first device connected
        self.log = log
        self.samples: "queue.Queue[Sample]" = queue.Queue()
        self.stop_event = threading.Event()
        self.connected = threading.Event()
        self.bad_frames = 0               # data frames with a wrong length
        self.reconnects = 0
        self.device_desc = ""             # the connected device: "name (address)"
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._client: Optional[BleakClient] = None
        self._thread: Optional[threading.Thread] = None
        self._ever_connected = False
        self._last8: Optional[int] = None     # seq number and timestamp of the previous frame (unwrapping)
        self._last_ms: Optional[int] = None
        self._seq = 0

    def start(self):
        self._thread = threading.Thread(target=self._run, name="ble", daemon=True)
        self._thread.start()

    def close(self):
        self.stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=10.0)

    def describe_target(self) -> str:
        if self.address:
            return f"address {self.address}"
        return f"name containing \"{self.name}\", or service {SERVICE_UUID}"

    def send(self, cmd: str) -> bool:
        """
        Write a control command (with response). True = received by the device;
        False when not connected, timed out or failed
        """
        loop, client = self._loop, self._client
        if loop is None or client is None or not self.connected.is_set():
            return False
        try:
            fut = asyncio.run_coroutine_threadsafe(
                client.write_gatt_char(CTRL_CHAR_UUID, cmd.encode("ascii"), response=True), loop)
            fut.result(timeout=BLE_WRITE_TIMEOUT_S)
            return True
        except Exception as e:            # timeout, BLE disconnected, event loop ended, ...
            try:
                fut.cancel()
            except Exception:
                pass
            self.log.debug("BLE write failed (%s): %r", cmd, e)
            return False

    # ---------------- BLE thread ----------------
    def _run(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._main())
        except Exception:
            self.log.exception("error in the BLE thread")
        finally:
            self._loop = None
            try:
                rest = [t for t in asyncio.all_tasks(loop) if not t.done()]
                for t in rest:
                    t.cancel()
                loop.run_until_complete(asyncio.gather(*rest, return_exceptions=True))
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                pass
            loop.close()

    async def _sleep(self, sec: float):
        t_end = time.monotonic() + sec
        while not self.stop_event.is_set() and time.monotonic() < t_end:
            await asyncio.sleep(0.1)

    async def _main(self):
        fails = 0
        while not self.stop_event.is_set():
            dev = await self._scan(fails)
            if dev is not None and not self.stop_event.is_set():
                fails = 0 if await self._session(dev) else fails + 1
            elif dev is None:
                fails += 1
            await self._sleep(BLE_RETRY_S)

    async def _scan(self, fails: int):
        """Return as soon as the target device is seen (without waiting for the whole scan); None if not found"""
        seen: Dict[str, str] = {}
        found: List = []
        want_addr = (self.address or "").lower()
        want_name = self.name.lower()
        want_uuid = SERVICE_UUID.lower()

        def on_adv(dev, adv):
            name = adv.local_name or dev.name or ""
            seen[dev.address] = name
            if found:
                return
            if want_addr:
                hit = dev.address.lower() == want_addr
            else:
                hit = bool(want_name) and want_name in name.lower()
                hit = hit or want_uuid in [str(u).lower() for u in (adv.service_uuids or [])]
            if hit:
                found.append(dev)

        loud = fails == 0 or fails % 10 == 0          # when the device is never found, report only every 10th time
        if loud and not self._ever_connected:
            self.log.info("Scanning for the device over BLE (%s) ...", self.describe_target())
        try:
            async with BleakScanner(detection_callback=on_adv):
                t_end = time.monotonic() + BLE_SCAN_TIMEOUT_S
                while not found and not self.stop_event.is_set() and time.monotonic() < t_end:
                    await asyncio.sleep(0.1)
        except Exception as e:
            if loud:
                self.log.error("BLE scan failed (%s). Check that Bluetooth is on and that the terminal / Python "
                               "running this program may use Bluetooth", e)
            return None
        if found:
            return found[0]
        if loud and not self.stop_event.is_set():
            named = sorted({f"{n} ({a})" for a, n in seen.items() if n})
            self.log.warning("Device not found within %g s (%s). Named BLE devices nearby: %s. Still searching ...",
                             BLE_SCAN_TIMEOUT_S, self.describe_target(), ", ".join(named[:15]) or "none")
        return None

    async def _session(self, dev) -> bool:
        """
        Connect and subscribe to data notifications; stay connected until the BLE link drops or the program
        ends. Returns False if connecting failed
        """
        loop = asyncio.get_running_loop()
        lost = asyncio.Event()
        client = BleakClient(dev, disconnected_callback=lambda _c: loop.call_soon_threadsafe(lost.set),
                             timeout=BLE_CONNECT_TIMEOUT_S)
        try:
            await client.connect()
            await client.start_notify(DATA_CHAR_UUID, self._on_notify)
        except Exception as e:
            self.log.warning("Could not connect to the device %s: %s", dev.address, e)
            try:
                await client.disconnect()
            except Exception:
                pass
            return False
        self._client = client
        self.device_desc = f"{dev.name or self.name} ({dev.address})"
        if not self.address:
            self.address = dev.address
        if self._ever_connected:
            self.reconnects += 1
            self.log.warning("BLE reconnected: %s", self.device_desc)
        else:
            self.log.info("BLE connected: %s", self.device_desc)
        self._ever_connected = True
        self.connected.set()
        try:
            while not self.stop_event.is_set() and not lost.is_set():
                await asyncio.sleep(0.1)
        finally:
            self.connected.clear()
            self._client = None
            if lost.is_set():
                self.log.error("BLE link lost (the device switches the pump off by itself); reconnecting ...")
            else:                                     # program exit: disconnect
                try:
                    await asyncio.wait_for(client.disconnect(), 5.0)
                except Exception:
                    pass
        return True

    def _on_notify(self, _char, data: bytearray):
        t_recv = time.perf_counter()
        if len(data) != FRAME_SIZE:
            self.bad_frames += 1
            return
        ts, ir, red, p10, t10, v100, flags, seq8 = struct.unpack(FRAME_FMT, bytes(data))
        if self._last_ms is None or ts + 1000 < self._last_ms:      # first frame, or device reset (time went back)
            self._seq = 0
        else:
            # the frame number has only 8 bits: estimate from the timestamps how many samples passed and unwrap it
            # into a continuous number (also across BLE drops)
            d8 = (seq8 - self._last8) & 0xFF
            n_exp = (ts - self._last_ms) * FS / 1000.0
            delta = d8 + 256 * max(0, int(round((n_exp - d8) / 256.0)))
            if delta == 0:
                return                                            # the same frame received twice
            self._seq += delta
        self._last8, self._last_ms = seq8, ts
        self.samples.put(Sample(ts, self._seq, ir, red, p10 / 10.0, t10 / 10.0, v100 / 100.0,
                                flags & 0x03, (flags >> 4) & 0x0F, t_recv))


# ============================================================
# Run parameters / records / display buffers
# ============================================================
@dataclass
class Config:
    p_start: float
    p_step: float
    step_s: float
    p_max: float
    settle_s: float
    std: QualityStandard           # quality standard at start (commands change Monitor.std)
    auto_start: bool
    auto_restart_s: float
    run_s: float
    reach_tol: float
    inflate_timeout_s: float
    auto_zero: bool
    segment_s: float
    save_csv: bool
    startup_wait_s: float
    ble_name: str
    ble_address: Optional[str]


class SegmentRecord:
    """
    One segment of the continuous recording (one output file).
    Also written to journal.csv in real time as a backup
    """

    JOURNAL_HEADER = ["dev_ms", "seq", "recv_unix_s", "pressure_mmHg", "ir", "red",
                      "target_mmHg", "vout_V", "mode", "fault", "phase", "cycle"]

    def __init__(self, idx: int, seg_dir: Path, continues: bool = False):
        self.idx = idx
        self.continues = continues     # directly continues the previous segment (same power-up, no PC clock jump)
        self.start_wall = time.time()
        self.t0 = time.perf_counter()
        self.name = f"seg_{idx:03d}_{datetime.fromtimestamp(self.start_wall):%Y%m%d-%H%M%S}"
        self.dev_ms = array("q")
        self.recv = array("d")
        self.seq = array("q")
        self.p = array("d")
        self.tgt = array("d")          # target pressure (NaN while the pump is off)
        self.ir = array("q")
        self.red = array("q")
        self.phase = array("b")
        self.cycle = array("q")
        self.anchor_perf = array("d")
        self.anchor_wmp = array("d")
        self.last_anchor = 0.0
        self.zero_gap = 0              # samples the device did not send while zeroing (not counted as missing)
        self.note = ""
        self.journal_path = seg_dir / f"{self.name}.journal.csv"
        self.journal_error: Optional[str] = None      # a failing backup (e.g. disk full) does not stop recording
        self.journal_warned = False
        self._jf = None
        self._jw = None
        try:
            self._jf = open(self.journal_path, "w", newline="", encoding="utf-8")
            self._jw = csv.writer(self._jf)
            self._jw.writerow(self.JOURNAL_HEADER)
        except OSError as e:
            self.journal_error = str(e)
            self._jw = None
        self.add_anchor()

    def add_anchor(self):
        wmp = wall_minus_perf()
        self.anchor_perf.append(time.perf_counter())
        self.anchor_wmp.append(wmp)
        self.last_anchor = self.anchor_perf[-1]

    def add(self, s: Sample, phase: int, cycle: int):
        self.dev_ms.append(s.dev_ms)
        self.recv.append(s.t_recv)
        self.seq.append(s.seq)
        self.p.append(s.pressure)
        self.tgt.append(s.target if s.mode == 2 else float("nan"))
        self.ir.append(s.ir)
        self.red.append(s.red)
        self.phase.append(phase)
        self.cycle.append(cycle)
        if self._jw is not None:
            try:
                self._jw.writerow([s.dev_ms, s.seq, f"{self.anchor_wmp[-1] + s.t_recv:.3f}", f"{s.pressure:.1f}",
                                   s.ir, s.red, f"{s.target:.1f}", f"{s.vout:.2f}", s.mode, s.fault,
                                   PHASE_NAMES[phase], cycle or ""])
            except (OSError, ValueError) as e:
                self.journal_error = str(e)
                self._jw = None

    def flush(self):
        try:
            if self._jf is not None:
                self._jf.flush()
        except (OSError, ValueError) as e:
            self.journal_error = str(e)
            self._jw = None

    def close_journal(self):
        try:
            if self._jf is not None:
                self._jf.close()
        except Exception:
            pass


class CycleRecord:
    """
    One inflation (inflation start -> deflation).
    Only statistics and event times are kept; the raw data are in the segment files
    """

    def __init__(self, idx: int, p_start: float):
        self.idx = idx
        self.p_start = p_start
        self.level = p_start                    # current target pressure
        self.max_level = p_start
        self.n_steps = 0                        # number of steps
        self.files: List[str] = []              # data files this inflation spans
        self.events: Dict[str, Tuple[str, int, float]] = {}   # name -> (data file, device time ms, estimated PC time)
        self.baseline: Optional[float] = None   # mean pressure over 1 s before inflation
        self.zero_corr: Optional[float] = None  # zero correction before this inflation (reading before zeroing)
        self.end_reason = ""
        self.status = "running"
        self.n = 0                              # number of samples
        self.missing = 0                        # number of missing samples
        self.last_dev: Optional[int] = None
        self._last_seq: Optional[int] = None
        self.ctrl = [0, 0.0, 0.0]               # SQI control (adjust + hold): count, sum, sum of squares of pressure
        self.hold = [0, 0.0, 0.0]               # hold phase only
        self.n_eval = 0                         # number of evaluations
        self.n_good = 0                         # number of good evaluations
        self.pct_w = 0.0                        # good-% x evaluated time (for the weighted mean)
        self.eval_w = 0.0
        self.sqi_meds: List[float] = []
        self.hrs: List[float] = []
        self.low_warned = False                 # "measured pressure well below target" already reported

    def add(self, s: Sample, phase: str, fname: str):
        if not self.files or self.files[-1] != fname:
            self.files.append(fname)
        self.n += 1
        if self._last_seq is not None and s.seq > self._last_seq + 1:
            self.missing += s.seq - self._last_seq - 1
        self._last_seq = s.seq
        self.last_dev = s.dev_ms
        if phase in ("adjust", "hold"):
            for acc in ((self.ctrl, self.hold) if phase == "hold" else (self.ctrl,)):
                acc[0] += 1
                acc[1] += s.pressure
                acc[2] += s.pressure * s.pressure

    def add_eval(self, pct: float, a: SqiAnalysis, good: bool):
        self.n_good += int(good)
        self.pct_w += pct * a.eval_s
        self.eval_w += a.eval_s
        if np.isfinite(a.sqi_median):
            self.sqi_meds.append(a.sqi_median)
        if np.isfinite(a.hr):
            self.hrs.append(a.hr)

    @staticmethod
    def _mean_sd(acc) -> Tuple[Optional[float], Optional[float]]:
        n, s1, s2 = acc
        if n == 0:
            return None, None
        m = s1 / n
        return round(m, 2), round(math.sqrt(max(0.0, s2 / n - m * m)), 2)

    def row(self) -> dict:
        """
        One row of the cycles sheet in summary.xlsx (times are estimates at first; the Writer converts them to
        exact times once the data file has been saved)
        """
        r = {k: None for k in CYCLE_HEADERS}
        r.update(Cycle=self.idx, First_file=self.files[0] if self.files else None,
                 Last_file=self.files[-1] if self.files else None, Status=self.status,
                 End_reason=self.end_reason or None, Start_mmHg=self.p_start, Final_target_mmHg=self.level,
                 Max_target_mmHg=self.max_level, Steps=self.n_steps, Evaluations=self.n_eval,
                 Good_evaluations=self.n_good,
                 Good_pct_mean=round(self.pct_w / self.eval_w, 1) if self.eval_w > 0 else None,
                 SQI_median=round(float(np.median(self.sqi_meds)), 3) if self.sqi_meds else None,
                 HR_median=round(float(np.median(self.hrs)), 1) if self.hrs else None,
                 Hold_min=round(self.hold[0] / FS / 60.0, 2), Baseline_mmHg=rnd(self.baseline, 1),
                 Zero_corr_mmHg=rnd(self.zero_corr, 2), Samples=self.n, Missing_samples=self.missing)
        r["P_mean"], r["P_std"] = self._mean_sd(self.ctrl)
        r["Hold_P_mean"], r["Hold_P_std"] = self._mean_sd(self.hold)
        for key, (_, _, wall) in self.events.items():
            r[key] = round(wall, 3)
        dev = {key: d for key, (_, d, _) in self.events.items()}
        end = dev.get("Deflate_start", self.last_dev)
        d0, dr, dg = dev.get("Inflate_start"), dev.get("Start_reached"), dev.get("First_good")
        stop = dr if dr is not None else end
        if d0 is not None and stop is not None:
            r["Inflate_s"] = round((stop - d0) / 1000.0, 3)
        if dr is not None and dg is not None:
            r["Time_to_good_s"] = round((dg - dr) / 1000.0, 3)
        if dr is not None and end is not None:
            r["Control_min"] = round((end - dr) / 60000.0, 2)
        r["_events"] = {key: (fname, d) for key, (fname, d, _) in self.events.items()}
        return r

    def summary_text(self) -> str:
        txt = (f"{self.p_start:g} -> {self.level:g} mmHg ({self.n_steps} steps), "
               f"{self.n_eval} evaluations ({self.n_good} good")
        if self.eval_w > 0:
            txt += f", mean good-% {self.pct_w / self.eval_w:.0f}%"
        if self.sqi_meds:
            txt += f", median SQI {float(np.median(self.sqi_meds)):.2f}"
        return txt + ")"


class DisplayState:
    """Display data written by the monitor thread and read by the plot thread"""

    def __init__(self):
        self.lock = threading.Lock()
        n_ir = int(FS * (IR_DISPLAY_SECONDS + 1))
        n_p = int(10 * 60 * P_DISPLAY_MINUTES) + 10       # pressure decimated to 10 Hz for display
        self.t_ir = deque(maxlen=n_ir)
        self.ir = deque(maxlen=n_ir)
        self.t_p = deque(maxlen=n_p)
        self.p = deque(maxlen=n_p)
        self.tg = deque(maxlen=n_p)
        self.t0_ms: Optional[int] = None
        self.last_ms: Optional[int] = None
        self.info_text = "starting ..."
        self.sqi_text = "SQI: --"
        self.msg_text = "type a command (help, off, start, sqi 0.6, pct 80 ...) and press Enter"
        self.p_max = P_MAX_MMHG
        self._dec = 0

    def add(self, s: Sample):
        with self.lock:
            if self.t0_ms is None or (self.last_ms is not None and s.dev_ms + 1000 < self.last_ms):
                self.t0_ms = s.dev_ms
                for d in (self.t_ir, self.ir, self.t_p, self.p, self.tg):
                    d.clear()
            self.last_ms = s.dev_ms
            t = (s.dev_ms - self.t0_ms) / 1000.0
            self.t_ir.append(t)
            self.ir.append(s.ir)
            self._dec += 1
            if self._dec >= 10:
                self._dec = 0
                self.t_p.append(t)
                self.p.append(s.pressure)
                self.tg.append(s.target if s.mode == 2 else np.nan)

    def set_text(self, info: str, sqi: str):
        with self.lock:
            self.info_text = info
            self.sqi_text = sqi

    def set_msg(self, msg: str):
        with self.lock:
            self.msg_text = msg


# ============================================================
# Saving: continuous segment files + summary.xlsx (background thread, does not affect control) + real-time CSV logs
# ============================================================
CYCLE_HEADERS = [
    "Cycle", "First_file", "Last_file", "Status", "End_reason",
    "Inflate_start", "Start_reached", "First_good", "Max_set", "Deflate_start",
    "Inflate_s", "Time_to_good_s", "Control_min",
    "Start_mmHg", "Final_target_mmHg", "Max_target_mmHg", "Steps", "Evaluations", "Good_evaluations",
    "Good_pct_mean", "SQI_median", "HR_median",
    "P_mean", "P_std", "Hold_P_mean", "Hold_P_std", "Hold_min",
    "Baseline_mmHg", "Zero_corr_mmHg", "Samples", "Missing_samples", "Deflate_s", "Deflate_note",
]
STEP_HEADERS = ["Cycle", "Eval", "Time", "Phase", "Target_mmHg", "P_mean", "P_std", "Vout_V", "Settle_s",
                "Evaluated_s", "Beats", "Good_beats", "Good_pct", "SQI_median", "SQI_min", "HR_bpm", "PI_pct",
                "Std_SQI_lo", "Std_SQI_hi", "Std_good_pct", "Std_beat_rules", "Decision", "New_target_mmHg", "Note"]
BEAT_HEADERS = ["Cycle", "Eval", "Beat_end_time", "Dev_end_ms", "Duration_s", "HR_bpm", "Int_dev_pct",
                "Amp_ratio", "SQI", "Overlap_s", "Good"]
COMMAND_HEADERS = ["Time", "Source", "Command", "Result"]
SEGMENT_HEADERS = ["Segment", "File", "Start", "End", "Duration_min", "Rows", "Missing_samples",
                   "Zero_pause_samples", "Cycles", "Note"]
DATETIME_COLS = {"Inflate_start", "Start_reached", "First_good", "Max_set", "Deflate_start", "Start", "End", "Time"}
DT_FORMAT = "yyyy-mm-dd hh:mm:ss.000"


class CsvLog:
    """
    CSV log written in real time (flushed after every write).
    A write failure is reported once and does not affect recording or control
    """

    def __init__(self, path: Path, headers: List[str], log: logging.Logger):
        self.path = path
        self.log = log
        self._f = None
        self._w = None
        try:
            self._f = open(path, "w", newline="", encoding="utf-8")
            self._w = csv.writer(self._f)
            self._w.writerow(headers)
            self._f.flush()
        except OSError as e:
            self._fail(e)

    def _fail(self, e: Exception):
        self.log.warning("Writing %s failed (%s; disk full?); this file is no longer written. "
                         "Recording and control are not affected", self.path.name, e)
        self._w = None

    def write(self, rows):
        if self._w is None:
            return
        try:
            self._w.writerows(rows)
            self._f.flush()
        except (OSError, ValueError) as e:
            self._fail(e)

    def close(self):
        try:
            if self._f is not None:
                self._f.close()
        except Exception:
            pass


class Writer(threading.Thread):
    def __init__(self, out_dir: Path, cfg: Config, log: logging.Logger):
        super().__init__(name="writer", daemon=True)
        self.out_dir = out_dir
        self.seg_dir = out_dir / "segments"
        self.seg_dir.mkdir(parents=True, exist_ok=True)
        self.summary_path = out_dir / "summary.xlsx"
        self.cfg = cfg
        self.log = log
        self.jobs: "queue.Queue" = queue.Queue()
        self.cycles: Dict[int, dict] = {}
        self.steps: Dict[int, dict] = {}         # one row per evaluation; key = cycle * 1000000 + evaluation
        self.commands: Dict[int, dict] = {}
        self.segments: Dict[int, dict] = {}
        self.dev_info: Dict[str, object] = {}    # BLE device, device's max target, ... (set by the monitor thread)
        self.session_start = time.time()
        self.session_end: Optional[float] = None
        self.last_fit: Optional[ClockFit] = None
        # time mapping of every data file (so that times in summary match the data files' timestamps exactly)
        self.seg_maps: Dict[str, Tuple[ClockFit, np.ndarray, np.ndarray, int, int]] = {}

    def submit_cycle(self, row: dict):
        self.jobs.put(("cycle", row))

    def submit_step(self, row: dict):
        self.jobs.put(("step", row))

    def submit_command(self, row: dict):
        self.jobs.put(("command", row))

    def submit_segment(self, seg: SegmentRecord):
        self.jobs.put(("segment", seg))

    def update_deflate(self, idx: int, secs: Optional[float], note: Optional[str]):
        self.jobs.put(("deflate", idx, secs, note))

    def update_last_file(self, idx: int, fname: str):
        self.jobs.put(("lastfile", idx, fname))

    def close(self):
        self.jobs.put(None)
        self.join(timeout=600)

    def run(self):
        while True:
            job = self.jobs.get()
            if job is None:
                break
            try:
                kind = job[0]
                if kind == "cycle":
                    row = job[1]
                    old = self.cycles.get(row["Cycle"])
                    if old is not None:                       # deflation time is filled in by update_deflate
                        row["Deflate_s"] = row["Deflate_s"] if row["Deflate_s"] is not None else old.get("Deflate_s")
                        row["Deflate_note"] = row["Deflate_note"] or old.get("Deflate_note")
                    self._apply_times(row)
                    self.cycles[row["Cycle"]] = row
                    if row["Status"] != "running":
                        self._write_summary()
                elif kind == "step":
                    row = job[1]
                    self._apply_times(row)
                    self.steps[row["Cycle"] * 1000000 + row["Eval"]] = row
                elif kind == "command":
                    self.commands[len(self.commands) + 1] = job[1]
                elif kind == "segment":
                    self._save_segment(job[1])
                elif kind == "lastfile":             # deflation data went into the next file
                    _, idx, fname = job
                    if idx in self.cycles:
                        self.cycles[idx]["Last_file"] = fname
                elif kind == "deflate":
                    _, idx, secs, note = job
                    if idx in self.cycles:
                        self.cycles[idx]["Deflate_s"] = secs
                        self.cycles[idx]["Deflate_note"] = note
                        self._write_summary()
            except Exception:
                self.log.exception("error while saving data")
        self.session_end = time.time()
        try:
            self._write_summary()
        except Exception:
            self.log.exception("error while saving summary.xlsx")

    # ---------------- time mapping ----------------
    def _map(self, fname: str, dev: int) -> Optional[float]:
        m = self.seg_maps.get(fname)
        if m is None:
            return None
        fit, a_perf, a_wmp, dev_first, dev_last = m
        if not dev_first <= dev <= dev_last + 20:
            return None
        return float(map_dev_to_wall(fit, [dev], a_perf, a_wmp)[0])

    def _apply_times(self, row: dict):
        """
        Recompute event times with the time mapping of their data file (once it has been saved), so that they
        match the data file's timestamps exactly
        """
        for key, (fname, dev) in row.get("_events", {}).items():
            w = self._map(fname, dev)
            if w is not None:
                row[key] = w
        if "_file" in row:
            w = self._map(row["_file"], row["_dev"])
            if w is not None:
                row["Time"] = w

    # ---------------- continuous recording segments ----------------
    def _save_segment(self, seg: SegmentRecord):
        n = len(seg.dev_ms)
        if n == 0:
            self._remove(seg.journal_path)
            return
        t_start = time.perf_counter()
        path = self.seg_dir / f"{seg.name}.xlsx"
        dev = np.frombuffer(seg.dev_ms, dtype=np.int64)
        recv = np.frombuffer(seg.recv, dtype=np.float64)
        a_perf = np.array(seg.anchor_perf, dtype=np.float64)
        a_wmp = np.array(seg.anchor_wmp, dtype=np.float64)
        wall, fit = device_to_wall(dev, recv, a_perf, a_wmp, self.last_fit, seg.continues)
        self.last_fit = fit
        self.seg_maps[path.name] = (fit, a_perf, a_wmp, int(dev[0]), int(dev[-1]))
        t_s = np.round(wall - self.session_start, 3)
        p = np.round(np.frombuffer(seg.p, dtype=np.float64), 1)
        tgt = np.round(np.frombuffer(seg.tgt, dtype=np.float64), 1)
        ir = np.frombuffer(seg.ir, dtype=np.int64)
        red = np.frombuffer(seg.red, dtype=np.int64)
        ph = np.frombuffer(seg.phase, dtype=np.int8)
        cyc = np.frombuffer(seg.cycle, dtype=np.int64)
        seq = np.frombuffer(seg.seq, dtype=np.int64)
        gaps = int(np.clip(np.diff(seq) - 1, 0, None).sum()) if n > 1 else 0
        missing = max(0, gaps - seg.zero_gap)          # the zeroing pause is not counted as missing

        self._write_segment_xlsx(path, wall, t_s, p, tgt, ir, red, ph, cyc)
        if self.cfg.save_csv:
            self._write_segment_csv(self.seg_dir / f"{seg.name}.csv", wall, t_s, p, tgt, ir, red, ph, cyc)
        self._remove(seg.journal_path)

        cycles = sorted(set(int(c) for c in np.unique(cyc) if c > 0))
        self.segments[seg.idx] = {
            "Segment": seg.idx, "File": path.name, "Start": float(wall[0]), "End": float(wall[-1]),
            "Duration_min": round((wall[-1] - wall[0]) / 60.0, 2), "Rows": n, "Missing_samples": missing,
            "Zero_pause_samples": min(seg.zero_gap, gaps),
            "Cycles": (f"{cycles[0]}-{cycles[-1]}" if len(cycles) > 1 else str(cycles[0])) if cycles else None,
            "Note": seg.note or None,
        }
        for row in self.cycles.values():
            self._apply_times(row)
        rows = [r for r in self.steps.values() if r.get("_file") == path.name and dev[0] <= r["_dev"] <= dev[-1] + 20]
        if rows:
            for r, wt in zip(rows, map_dev_to_wall(fit, [r["_dev"] for r in rows], a_perf, a_wmp)):
                r["Time"] = float(wt)
        self._write_summary()
        self.log.info("Segment %d saved: %s (%d rows, %.1f min, %d samples missing, took %.1f s)",
                      seg.idx, path.name, n, (wall[-1] - wall[0]) / 60.0, missing, time.perf_counter() - t_start)

    def _write_segment_xlsx(self, path: Path, wall, t_s, p, tgt, ir, red, ph, cyc):
        tmp = path.with_name(path.stem + ".partial.xlsx")
        wb = xlsxwriter.Workbook(str(tmp), {"constant_memory": True})
        f_head = wb.add_format({"bold": True})
        f_dt = wb.add_format({"num_format": DT_FORMAT})
        f_t = wb.add_format({"num_format": "0.000"})
        f_p = wb.add_format({"num_format": "0.0"})
        ws = wb.add_worksheet("data")
        ws.set_column(0, 0, 25)
        ws.set_column(1, 7, 13)
        ws.freeze_panes(1, 0)
        ws.write_row(0, 0, DATA_HEADERS, f_head)
        wn, wst = ws.write_number, ws.write_string
        serial_dt = excel_serial(wall)
        r = 1
        for rows in self._chunks(serial_dt, t_s, p, tgt, ir, red, ph, cyc):
            for d, t, pp, tg, a, b, phase, c in rows:
                wn(r, 0, d, f_dt)
                wn(r, 1, t, f_t)
                wn(r, 2, pp, f_p)
                if tg == tg:                         # blank while the pump is off (NaN)
                    wn(r, 3, tg, f_p)
                wn(r, 4, a)
                wn(r, 5, b)
                wst(r, 6, PHASE_NAMES[phase])
                if c:
                    wn(r, 7, c)
                r += 1
        wb.close()
        os.replace(tmp, path)

    def _write_segment_csv(self, path: Path, wall, t_s, p, tgt, ir, red, ph, cyc):
        tmp = path.with_name(path.stem + ".partial.csv")
        with open(tmp, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(DATA_HEADERS)
            for rows in self._chunks(wall, t_s, p, tgt, ir, red, ph, cyc):
                w.writerows([datetime.fromtimestamp(wt).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3], f"{t:.3f}",
                             f"{pp:.1f}", f"{tg:.1f}" if tg == tg else "", a, b, PHASE_NAMES[phase], c or ""]
                            for wt, t, pp, tg, a, b, phase, c in rows)
        os.replace(tmp, path)

    @staticmethod
    def _chunks(*cols, size: int = 500):
        """
        Write files in blocks: pause 1 ms after every 500 rows (~20 ms) to give the CPU to the BLE receiving and
        pressure control threads. (A Python thread writing many small blocks can hold the interpreter for a long
        time; without yielding, the receiving thread could be stalled for hundreds of ms)
        """
        n = len(cols[0])
        for i in range(0, n, size):
            yield zip(*(c[i:i + size].tolist() for c in cols))
            time.sleep(0.001)

    def _remove(self, path: Path):
        try:
            path.unlink()
        except OSError:
            pass

    # ---------------- summary.xlsx ----------------
    @staticmethod
    def _write_cell(ws, r: int, col: int, key: str, v, f_dt):
        if v is None:
            return
        if key in DATETIME_COLS:
            ws.write_datetime(r, col, datetime.fromtimestamp(v), f_dt)
        elif isinstance(v, (int, float, np.integer, np.floating)):
            ws.write_number(r, col, float(v))
        else:
            ws.write_string(r, col, str(v))

    def _write_table(self, wb, name: str, headers: List[str], rows: Dict[int, dict], f_head, f_dt, link_cols=()):
        ws = wb.add_worksheet(name)
        ws.freeze_panes(1, 1)
        ws.set_row(0, 30)
        for col, key in enumerate(headers):
            wide = 24 if key in DATETIME_COLS else (30 if key in ("File", "First_file", "Last_file", "Note",
                                                                   "End_reason", "Result", "Std_beat_rules") else 12)
            ws.set_column(col, col, wide)
        ws.write_row(0, 0, headers, f_head)
        for r, idx in enumerate(sorted(rows), start=1):
            row = rows[idx]
            for col, key in enumerate(headers):
                v = row.get(key)
                if key in link_cols and v:
                    ws.write_url(r, col, "external:segments/" + v, string=v)
                else:
                    self._write_cell(ws, r, col, key, v, f_dt)
            if r % 200 == 0:
                time.sleep(0.001)            # give the CPU to the BLE receiving thread (see _chunks)
        if rows:
            ws.autofilter(0, 0, len(rows), len(headers) - 1)

    def _session_rows(self) -> List[Tuple[str, object]]:
        c = self.cfg
        dev = self.dev_info
        return [
            ("Session_start", self.session_start),
            ("Session_end", self.session_end),
            ("Link", "BLE"),
            ("BLE_device", dev.get("ble_device")),
            ("Device_max_target_mmHg", dev.get("max_target")),
            ("Startup", "pump off, wait Startup_wait_s to vent, zero the pressure sensor, then inflate"),
            ("Startup_wait_s", c.startup_wait_s),
            ("Control", "SQI closed loop: inflate to P_start; every Step_interval_s judge the interval with the quality "
                        "standard: Good_pct < required -> target + P_step (up to P_max); Good_pct >= required -> stop "
                        "increasing (resume when it drops again). The pressure never decreases and is held until the "
                        "'off' command or program exit (auto re-inflation after non-manual stops, see Auto_restart_s)."),
            ("P_start_mmHg", c.p_start),
            ("P_step_mmHg", c.p_step),
            ("Step_interval_s", c.step_s),
            ("P_max_mmHg", c.p_max),
            ("P_max_effective_mmHg", dev.get("p_max_eff")),
            ("Settle_s", c.settle_s),
            ("SQI_value", "one per beat: correlation of the beat (IR, 0.5-5 Hz band-pass, resampled to 64 points) with "
                          "the median shape of the other beats of the same evaluation; -1..1; computed the same way "
                          "whatever the quality standard"),
            ("Quality_standard_at_start", c.std.text_en()),
            ("Quality_standard_changes", "see the commands sheet; every sqi_steps row lists the standard it was judged "
                                         "with (Std_* columns); sqi_beats.csv has every beat's SQI and features so "
                                         "any other standard can be applied afterwards"),
            ("Good_pct", "share of the evaluated time covered by good beats; time without detected beats counts as "
                         "not good; an unfinished last beat is left out"),
            ("Auto_start", "yes" if c.auto_start else "no"),
            ("Auto_restart_s", c.auto_restart_s),
            ("Auto_restart_max_per_30min", AUTO_RESTART_MAX),
            ("Run_hours", c.run_s / 3600.0),
            ("Segment_min", c.segment_s / 60.0),
            ("Save_csv", "yes" if c.save_csv else "no"),
            ("Reach_tol_mmHg", c.reach_tol),
            ("Inflate_timeout_s", c.inflate_timeout_s),
            ("Auto_zero", ("yes" if c.auto_zero else "no") + " (re-zero before each later inflation; always zeroed at start)"),
            ("Phase_values", "rest / inflate (to P_start) / adjust (just reached P_start or stepped, evaluating) / "
                             "hold (good, or at P_max) / deflate. Cycle = n-th inflation, blank while not inflating; "
                             "Target_mmHg is blank while the pump is off"),
            ("Cycle_times", "Start_reached = P_start reached; First_good = end of the first good evaluation; "
                            "Max_set = P_max commanded; Deflate_start = pump off. Status 'running' = row written "
                            "while the inflation was still going on"),
            ("Vout_V", "sqi_steps: mean pump drive voltage during the evaluated part of the interval (8-17 V)"),
            ("Missing_note", "Missing_samples = samples lost in BLE transfer (incl. disconnections); "
                             "Zero_pause_samples = ~0.5 s pause while the device re-zeroes the pressure sensor"),
            ("Timestamp_note", "PC local time. Sample spacing comes from the device clock (1 ms resolution), "
                               "corrected for clock-rate difference; absolute accuracy is limited by the BLE "
                               "transfer latency (aligned to the fastest frame of every 10 s)."),
        ]

    def _write_summary(self):
        tmp = self.out_dir / "summary.partial.xlsx"
        wb = xlsxwriter.Workbook(str(tmp))
        f_head = wb.add_format({"bold": True, "text_wrap": True, "valign": "top"})
        f_dt = wb.add_format({"num_format": DT_FORMAT})
        self._write_table(wb, "cycles", CYCLE_HEADERS, self.cycles, f_head, f_dt, ("First_file", "Last_file"))
        self._write_table(wb, "sqi_steps", STEP_HEADERS, self.steps, f_head, f_dt)
        self._write_table(wb, "commands", COMMAND_HEADERS, self.commands, f_head, f_dt)
        self._write_table(wb, "segments", SEGMENT_HEADERS, self.segments, f_head, f_dt, ("File",))
        si = wb.add_worksheet("session")
        si.set_column(0, 0, 28)
        si.set_column(1, 1, 60)
        for r, (k, v) in enumerate(self._session_rows()):
            si.write_string(r, 0, k, f_head)
            if v is None:
                continue
            if k in ("Session_start", "Session_end"):
                si.write_datetime(r, 1, datetime.fromtimestamp(v), f_dt)
            elif isinstance(v, (int, float)):
                si.write_number(r, 1, v)
            else:
                si.write_string(r, 1, str(v))
        wb.close()
        try:
            os.replace(tmp, self.summary_path)
        except PermissionError:
            self.log.warning("summary.xlsx is in use by another program (open in Excel?) and was not updated this time; "
                             "it is updated again once it is closed")
            self._remove(tmp)


# ============================================================
# Monitor thread: SQI closed-loop pressure control + manual commands + continuous recording
#   rest -> inflate_cmd -> inflate (to the starting pressure) -> control (judged with the quality standard
#   every STEP_INTERVAL_S, + P_STEP_MMHG when not good; held) -> off command / program exit / safety shut-off
#   by the device -> deflate_cmd -> deflating -> rest
# ============================================================
HELP_TEXT = """Commands (case-insensitive, press Enter to run):
  off | stop               deflate and stop inflating (until start)
  start | on               start inflating from the starting pressure (SQI closed-loop control)
  sqi <low> [<high>]       SQI range of a good beat, e.g. sqi 0.6   or   sqi 0.6 1
  pct <percent>            required good-%, e.g. pct 80
  hr <low> <high>          heart-rate range of a good beat (bpm), e.g. hr 40 180
  int <percent>            interval tolerance of a good beat, e.g. int 30
  amp <low> <high>         amplitude range of a good beat (x the interval's median amplitude), e.g. amp 0.5 2
  default                  restore the quality standard set at the top of the program
  pmax <mmHg>              maximum pressure, e.g. pmax 130 (a higher current target is lowered to it at once)
  std | status             show the current status and quality standard
  quit | exit              deflate, save and exit
Changing the quality standard does not change the SQI values, only what counts as good;
it applies from the next evaluation on."""

CMD_ALIASES = {"stop": "off", "deflate": "off", "放气": "off", "停止": "off",
               "on": "start", "go": "start", "加压": "start", "开始": "start",
               "exit": "quit", "退出": "quit", "结束": "quit",
               "?": "help", "？": "help", "h": "help", "帮助": "help",
               "status": "std", "show": "std", "标准": "std", "状态": "std"}


def fmt_wall(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


class Monitor(threading.Thread):
    def __init__(self, link: BleLink, cfg: Config, writer: Writer, display: DisplayState,
                 out_dir: Path, log: logging.Logger):
        super().__init__(name="monitor", daemon=True)
        self.link = link
        self.cfg = cfg
        self.writer = writer
        self.display = display
        self.log = log
        self.seg_dir = out_dir / "segments"
        self.stop_requested = threading.Event()
        self.cmd_q: "queue.Queue" = queue.Queue()      # (source, command) from console and plot input box
        self.failed: Optional[str] = None
        self.std = dataclasses.replace(cfg.std)        # current quality standard (changeable with commands)
        self.beat_sqi = BeatSqi(FS)
        self.steps_csv = CsvLog(out_dir / "sqi_steps.csv", STEP_HEADERS, log)
        self.beats_csv = CsvLog(out_dir / "sqi_beats.csv", BEAT_HEADERS, log)

        self.p_recent: deque = deque(maxlen=int(FS * 5))      # pressure of the last 5 s
        self.ctrl_buf: deque = deque(maxlen=int(FS * 30))     # last 30 s of (device ms, IR, pressure, pump voltage)
        self.live: Optional[SqiAnalysis] = None               # live SQI (last LIVE_SQI_S s, updated every second)
        self.live_pct = float("nan")
        self.last: Optional[Sample] = None
        self.last_rx = time.perf_counter()
        self.missing = 0
        self.zeroing = False
        self.bad_seen = 0
        self.stall_logged = False

        self.segment: Optional[SegmentRecord] = None
        self.seg_no = 0
        self.next_continues = False
        self.off_min: Optional[float] = None     # minimum of (receive time - device time) within this segment

        self.state = "init"
        self.state_t0 = 0.0
        self.cmd_tries = 0
        self.cycle: Optional[CycleRecord] = None
        self.cycle_no = 0
        self.deflate_idx = 0
        self.end_at: Optional[float] = None
        self.stopping = False
        self.stop_reason = ""
        self.off_restart = False                 # re-inflate automatically after this deflation (non-manual stop)
        self.auto_restart_at: Optional[float] = None
        self.restart_times: List[float] = []
        self.pump_off_since: Optional[float] = None
        self.stray_since: Optional[float] = None
        self.pending_zero: Optional[float] = None
        self.last_status = 0.0
        self.last_print = 0.0

        # SQI closed-loop control
        self.ctrl_phase = "adjust"       # adjust = just reached P_start or stepped up; hold = last evaluation good
        self.int_dev0 = 0                # start of the current evaluation interval (device time ms)
        self.int_settle = 0.0            # time at the start of the current interval left out of the evaluation (s)
        self.pend_level: Optional[float] = None   # target pressure sent but not yet carried out by the device
        self.pend_t = 0.0
        self.pend_tries = 0
        self.pend_acked = False          # the device acknowledged this target command (BLE write response)
        self.last_eval: Optional[Tuple[float, SqiAnalysis]] = None
        self.last_step_row: Optional[dict] = None
        self.dev_max: Optional[float] = None      # maximum target limited by the device (detected while running)
        self.p_max_eff = cfg.p_max                # maximum pressure actually used

    # ---------------- main loop ----------------
    def run(self):
        try:
            if self._startup():
                while True:
                    self._drain()
                    now = time.perf_counter()
                    self._process_commands(now)
                    if self.stop_requested.is_set() and not self.stopping:
                        self._begin_stop("stop requested")
                    if self.end_at is not None and now >= self.end_at and not self.stopping:
                        self._begin_stop(f"run time of {self.cfg.run_s / 3600:g} h reached")
                    if not self._step(now):
                        break
                    self._segment_housekeeping(now)
                    self._status(now)
                    time.sleep(0.02)
        except Exception:
            self.log.exception("error in the monitor thread")
            self.failed = self.failed or "error in the monitor thread, see session.log"
        finally:
            self._shutdown()

    def _begin_stop(self, why: str):
        self.stopping = True
        self.stop_reason = why
        self.auto_restart_at = None
        self.log.info("Stopping (%s): deflating, saving and exiting", why)

    def _startup(self) -> bool:
        self.log.info("Waiting for the BLE connection and device data (at most %g s) ...", FIRST_DATA_TIMEOUT_S)
        t0 = time.perf_counter()
        while self.last is None:
            if self.stop_requested.is_set():
                return False
            if time.perf_counter() - t0 > FIRST_DATA_TIMEOUT_S:
                self.failed = (f"No data from the device within {FIRST_DATA_TIMEOUT_S:g} s. Check: is the device "
                               "powered and advertising; is the BLE name / address right (BLE_NAME / BLE_ADDRESS, or "
                               "--ble-name / --ble-address); is Bluetooth on, and may the terminal / Python running "
                               "this program use it; is the device connected to a phone or another program")
                return False
            self._drain()
            time.sleep(0.05)
        self.log.info("Device data received (pump mode %s); continuous recording started",
                      MODE_NAMES.get(self.last.mode, self.last.mode))
        self.writer.dev_info = {"ble_device": self.link.device_desc, "max_target": None, "p_max_eff": self.p_max_eff}

        # start-up: pump off -> wait STARTUP_WAIT_S -> zero the pressure sensor -> start inflating
        cfg = self.cfg
        self.log.info("Pump off; waiting %g s to vent, then zeroing the pressure sensor", cfg.startup_wait_s)
        self._send("off")
        self._wait(cfg.startup_wait_s)
        if self.stop_requested.is_set():
            return False
        self.pending_zero = self._do_zero(startup=True)
        if self.stop_requested.is_set():
            return False

        now = time.perf_counter()
        self.end_at = now + cfg.run_s if cfg.run_s > 0 else None
        self._set_state("rest", now)
        self.log.info("SQI closed loop: inflate to %g mmHg, then evaluate every %g s; not good -> +%g mmHg (at most "
                      "%g mmHg), good -> stop increasing; the pressure is held until off or program exit",
                      cfg.p_start, cfg.step_s, cfg.p_step, self.p_max_eff)
        self.log.info("Quality standard: %s", self.std.describe())
        self.log.info("Commands can be typed while running (Enter to run): off / start / sqi 0.6 1 / pct 80 / std / "
                      "quit; type help for the full list")
        if cfg.auto_start:
            self._start_cycle(now, "auto start")
        else:
            self.log.info("Type start to start inflating")
        return True

    # ---------------- commands ----------------
    def _process_commands(self, now: float):
        while True:
            try:
                src, text = self.cmd_q.get_nowait()
            except queue.Empty:
                return
            try:
                self._handle_command(src, text.strip(), time.perf_counter())
            except Exception:
                self.log.exception("error while running the command '%s'", text)

    def _handle_command(self, src: str, text: str, now: float):
        if not text:
            return
        parts = text.replace("，", " ").replace(",", " ").split()
        cmd = CMD_ALIASES.get(parts[0].lower(), parts[0].lower())
        args = [a.rstrip("%％") for a in parts[1:]]
        try:
            if cmd == "off":
                msg, short = self._cmd_off(now)
            elif cmd == "start":
                msg, short = self._cmd_start(now)
            elif cmd in ("sqi", "pct", "hr", "int", "amp", "default"):
                msg, short = self._cmd_std(cmd, args)
            elif cmd == "pmax":
                msg, short = self._cmd_pmax(args, now)
            elif cmd == "std":
                msg, short = self._status_text(now), "status printed in the console"
            elif cmd == "quit":
                self.stop_requested.set()
                msg, short = "Deflating, saving and exiting ...", "quitting: deflate and save"
            elif cmd == "help":
                msg, short = HELP_TEXT, "command list printed in the console"
            else:
                msg, short = "Unknown command (type help for the list)", f"unknown command '{parts[0]}' (type help)"
        except (ValueError, IndexError):
            msg, short = "Bad arguments (type help for the usage)", "bad arguments (type help)"
        self.log.info("Command '%s': %s", text, msg)
        self.display.set_msg(f"> {text}:  {short}")
        self.writer.submit_command({"Time": time.time(), "Source": src, "Command": text,
                                    "Result": msg.splitlines()[0]})

    def _cmd_off(self, now: float) -> Tuple[str, str]:
        self.auto_restart_at = None
        c = self.cycle
        if c is not None and self.state in ("inflate_cmd", "inflate", "control"):
            self._request_off(now, "manual deflation (off)", restart=False)
            return f"Deflating: inflation {c.idx} ended. Type start to inflate again", "deflating; type start to inflate again"
        if c is not None:
            self.off_restart = False
            return "Deflating", "deflating"
        self._send("off")
        return "Not inflating (any pending automatic re-inflation was cancelled)", "not inflating"

    def _cmd_start(self, now: float) -> Tuple[str, str]:
        if self.stopping:
            return "The program is exiting; cannot start inflating", "program is stopping"
        if self.cycle is not None:
            return f"Already inflating (inflation {self.cycle.idx})", "already inflating"
        if now - self.last_rx > DATA_STALL_S:
            return "No data from the device; cannot inflate now", "no data from the device"
        if self.state == "deflating":
            self.writer.update_deflate(self.deflate_idx, None, "re-inflated before fully deflated")
        self._start_cycle(now, "start command")
        return f"Inflation {self.cycle.idx} started (starting pressure {self.cfg.p_start:g} mmHg)", "inflating"

    def _cmd_std(self, cmd: str, args: List[str]) -> Tuple[str, str]:
        new = dataclasses.replace(self.std)
        if cmd == "sqi":
            if len(args) not in (1, 2):
                raise ValueError
            new.sqi_lo = float(args[0])
            if len(args) == 2:
                new.sqi_hi = float(args[1])
        elif cmd == "pct":
            if len(args) != 1:
                raise ValueError
            new.good_pct = float(args[0])
        elif cmd == "hr":
            if len(args) != 2:
                raise ValueError
            new.hr_min, new.hr_max = float(args[0]), float(args[1])
        elif cmd == "int":
            if len(args) != 1:
                raise ValueError
            new.int_tol_pct = float(args[0])
        elif cmd == "amp":
            if len(args) != 2:
                raise ValueError
            new.amp_lo, new.amp_hi = float(args[0]), float(args[1])
        else:                                      # default
            if args:
                raise ValueError
            new = dataclasses.replace(self.cfg.std)
        err = new.check()
        if err:
            return f"Not changed: {err}. Current standard: {self.std.describe()}", "not changed (see console)"
        self.std = new
        return (f"Quality standard changed to: {new.describe()} (applies from the next evaluation; "
                f"SQI values are computed as before)",
                f"standard now {new.short()[5:]}")

    def _cmd_pmax(self, args: List[str], now: float) -> Tuple[str, str]:
        if len(args) != 1:
            raise ValueError
        v = float(args[0])
        hi = self.dev_max if self.dev_max is not None else DEV_TARGET_MAX
        if not self.cfg.p_start <= v <= hi:
            return (f"Not changed: the maximum pressure must be within {self.cfg.p_start:g}-{hi:g} mmHg",
                    "not changed (see console)")
        self.p_max_eff = v
        c = self.cycle
        if c is not None and self.state == "control" and c.level > v + 0.05:
            c.level = v
            self.pend_acked = self._send(f"t{v:g}")
            self.pend_level, self.pend_t, self.pend_tries = v, now, 1
            self.ctrl_phase = "adjust"
            if self.last is not None:
                self.int_dev0 = self.last.dev_ms
            self.int_settle = self.cfg.settle_s
            return (f"Maximum pressure set to {v:g} mmHg; current target lowered to {v:g} mmHg",
                    f"max pressure {v:g} mmHg (target lowered)")
        return f"Maximum pressure set to {v:g} mmHg", f"max pressure {v:g} mmHg"

    def _status_text(self, now: float) -> str:
        lines = [f"Status: {self._phase_text(now)}"]
        s = self.last
        if s is not None:
            lines.append(f"Pressure {self._mean_p(1.0):.1f} mmHg, target {s.target:.1f} mmHg ({MODE_NAMES.get(s.mode, '?')}), "
                         f"pump voltage {s.vout:.2f} V; maximum pressure {self.p_max_eff:g} mmHg")
        if self.last_eval is not None:
            pct, a = self.last_eval
            med = f"{a.sqi_median:.3f}" if np.isfinite(a.sqi_median) else "--"
            lines.append(f"Last evaluation: median SQI {med}, good-% {pct:.0f}%")
        lines.append(f"Quality standard: {self.std.describe()}")
        return "\n".join(lines)

    # ---------------- data ----------------
    def _drain(self):
        while True:
            try:
                s = self.link.samples.get_nowait()
            except queue.Empty:
                return
            self._on_sample(s)

    def _on_sample(self, s: Sample):
        now = time.perf_counter()
        gap = 0
        if self.last is not None:
            if s.dev_ms + 1000 < self.last.dev_ms:
                self._on_device_reset(now)
            elif s.seq > self.last.seq + 1:
                gap = s.seq - self.last.seq - 1
                if not self.zeroing:
                    self.missing += gap
        # receive time - device time: normally varies only with the transfer delay; a sudden drop means the PC clock
        # stopped for a while (resume from sleep)
        off = s.t_recv - s.dev_ms / 1000.0
        if self.segment is not None and self.off_min is not None and off < self.off_min - CLOCK_JUMP_S:
            self.log.warning("PC clock vs device clock jumped by %.1f s (resume from sleep?); starting a new file",
                             off - self.off_min)
            self._close_segment("PC clock jump, new file", final_anchor=False)
        if self.stall_logged:
            self.stall_logged = False
            self.log.info("Data resumed")
        self.last = s
        self.last_rx = now
        self.p_recent.append(s.pressure)
        self.ctrl_buf.append((s.dev_ms, s.ir, s.pressure, s.vout))
        self.display.add(s)
        if s.mode == 0:
            if self.pump_off_since is None:
                self.pump_off_since = now
        else:
            self.pump_off_since = None
        if self.segment is None:
            self._new_segment()
        elif gap and self.zeroing:
            self.segment.zero_gap += gap
        phase, cyc = self._update_cycle(s, now)
        self.segment.add(s, PHASE_CODE[phase], cyc)
        self.off_min = off if self.off_min is None else min(self.off_min, off)

    def _update_cycle(self, s: Sample, now: float) -> Tuple[str, int]:
        """Advance the inflation state; return the phase and inflation number of this sample"""
        c = self.cycle
        st = self.state
        if c is None:
            return ("deflate", self.deflate_idx) if st == "deflating" else ("rest", 0)
        fname = self.segment.name + ".xlsx"
        if st == "inflate_cmd":
            if s.mode == 2 and abs(s.target - c.level) < 0.05:     # the device carried out the inflate command
                self._set_state("inflate", now)
                self._event("Inflate_start", s)
                self.log.info("Inflation %d: inflating", c.idx)
                c.add(s, "inflate", fname)
                return "inflate", c.idx
            return "rest", 0
        if st not in ("inflate", "control", "deflate_cmd"):
            return "rest", 0
        if s.mode != 2:                                            # the device switched the pump off = deflation
            restart = self.off_restart
            if st != "deflate_cmd":
                reason = FAULT_NAMES.get(s.fault) or f"fault {s.fault}"
                c.end_reason = f"pump switched off by the device: {reason}"
                self.log.warning("Inflation %d: the device switched the pump off (%s)", c.idx, reason)
                restart = True
            self._event("Deflate_start", s)
            self._finish_cycle(now, watch_deflate=True, restart=restart)
            return "deflate", c.idx
        if st == "inflate" and abs(self._mean_p(0.5) - c.p_start) <= self.cfg.reach_tol:
            self._event("Start_reached", s)
            self._enter_control(s, now)
        elif self.pend_level is not None and abs(s.target - self.pend_level) < 0.05:
            self.pend_level = None                                 # the device carried out the new target
        phase = self.ctrl_phase if "Start_reached" in c.events else "inflate"
        c.add(s, phase, fname)
        return phase, c.idx

    def _event(self, key: str, s: Sample):
        c = self.cycle
        if c is not None and key not in c.events and self.segment is not None:
            c.events[key] = (self.segment.name + ".xlsx", int(s.dev_ms), self._wall_est(s.dev_ms))

    def _wall_est(self, dev_ms: float) -> float:
        """
        Estimate the PC time from the device time (error of a few ms; times in summary are converted to exact
        values once the data file has been saved)
        """
        seg = self.segment
        if seg is not None and self.off_min is not None:
            return seg.anchor_wmp[-1] + self.off_min + dev_ms / 1000.0
        return time.time()

    def _enter_control(self, s: Sample, now: float):
        c = self.cycle
        self._set_state("control", now)
        self.ctrl_phase = "adjust"
        self.int_dev0 = s.dev_ms
        self.int_settle = self.cfg.settle_s
        self.log.info("Inflation %d: starting pressure %g mmHg reached (in %.1f s); SQI control starts",
                      c.idx, c.p_start, (s.dev_ms - c.events["Inflate_start"][1]) / 1000.0
                      if "Inflate_start" in c.events else 0.0)

    def _on_device_reset(self, now: float):
        self.log.warning("Device reset detected (timestamp went back); the pump is off after a reset")
        if self.cycle is not None:
            c = self.cycle
            restart = (self.state != "deflate_cmd" or self.off_restart) and not self.stopping
            c.end_reason = c.end_reason or "device reset"
            self._finish_cycle(now, watch_deflate=False, restart=restart)
        elif self.state == "deflating":
            self.writer.update_deflate(self.deflate_idx, None, "device reset during deflation")
            self._set_state("rest", now)
        self._close_segment("new file after a device reset", continuous=False)       # clock not continuous: new file
        self.ctrl_buf.clear()
        self.p_recent.clear()
        self.pump_off_since = None

    # ---------------- segment files ----------------
    def _new_segment(self):
        self.seg_no += 1
        self.segment = SegmentRecord(self.seg_no, self.seg_dir, continues=self.next_continues)
        self.off_min = None
        self.log.info("Recording segment %d: %s.xlsx", self.seg_no, self.segment.name)
        if self.state == "deflating" and self.cycle is None and self.deflate_idx:
            self.writer.update_last_file(self.deflate_idx, self.segment.name + ".xlsx")

    def _close_segment(self, note: str, final_anchor: bool = True, continuous: bool = True):
        """continuous=False: the next segment's clock does not continue this one (device reset, PC clock jump)"""
        seg, self.segment = self.segment, None
        self.next_continues = continuous and final_anchor
        if seg is None:
            return
        if final_anchor:            # not after a PC clock jump (later anchors don't apply here)
            seg.add_anchor()
        seg.note = note
        seg.close_journal()
        self.writer.submit_segment(seg)
        self.log.info("Segment %d ended (%s), %d samples; saving in the background ...", seg.idx, note, len(seg.dev_ms))

    def _segment_housekeeping(self, now: float):
        seg = self.segment
        if seg is None:
            return
        jump = (time.time() - time.perf_counter()) - seg.anchor_wmp[-1]
        if abs(jump) > CLOCK_JUMP_S:
            self.log.warning("PC clock jumped by %+.1f s (resume from sleep, or system time changed); starting a new file", jump)
            self._close_segment("PC clock jump, new file", final_anchor=False)
            return
        if now - seg.last_anchor >= ANCHOR_INTERVAL_S:
            seg.add_anchor()
        if now - seg.t0 >= self.cfg.segment_s:
            if self.cycle is not None:
                self.writer.submit_cycle(self.cycle.row())       # a running inflation goes into summary too
            self._close_segment("scheduled split" if self.cycle is None else "scheduled split (during inflation, data continuous)")

    # ---------------- state machine ----------------
    def _step(self, now: float) -> bool:
        st = self.state
        stalled = now - self.last_rx > DATA_STALL_S
        c = self.cycle

        if st in ACTIVE_STATES and c is not None:
            if stalled:
                restart = (st != "deflate_cmd" or self.off_restart) and not self.stopping
                c.end_reason = c.end_reason or "data interrupted (BLE link problem?)"
                self.log.error("Inflation %d: no data for %g s; ending this inflation and sending the deflate command",
                               c.idx, DATA_STALL_S)
                self._send("off")
                self._finish_cycle(now, watch_deflate=False, restart=restart)
            elif self.stopping and st != "deflate_cmd":
                self._request_off(now, f"program exit ({self.stop_reason})", restart=False)
            elif st == "inflate_cmd" and now - self.state_t0 > CMD_ACK_TIMEOUT_S:
                if self.cmd_tries < 3:
                    self.cmd_tries += 1
                    self.log.warning("Inflation %d: no response to the inflate command; resending (attempt %d)",
                                     c.idx, self.cmd_tries)
                    self._send(f"t{c.level:g}")
                    self.state_t0 = now
                else:
                    self.log.error("Inflation %d: no response to the inflate command; giving up this inflation", c.idx)
                    self._request_off(now, "no response to the inflate command", restart=True)
            elif st == "inflate" and now - self.state_t0 > self.cfg.inflate_timeout_s:
                self.log.warning("Inflation %d: starting pressure not reached within %g s "
                                 "(%g mmHg wanted, %.1f mmHg now); deflating",
                                 c.idx, self.cfg.inflate_timeout_s, c.p_start, self._mean_p(0.5))
                self._request_off(now, f"starting pressure not reached within {self.cfg.inflate_timeout_s:g} s", restart=True)
            elif st == "control":
                self._ctrl_tick(now)
            elif st == "deflate_cmd" and now - self.state_t0 > CMD_ACK_TIMEOUT_S:
                if self.cmd_tries < 5:
                    self.cmd_tries += 1
                    self.log.warning("Inflation %d: deflation not confirmed by the device; resending off (attempt %d)",
                                     c.idx, self.cmd_tries)
                    self._send("off")
                    self.state_t0 = now
                else:
                    c.end_reason = (c.end_reason + "; " if c.end_reason else "") + "deflate command not confirmed by the device"
                    self.log.error("Inflation %d: the device did not confirm the deflate command after several "
                                   "attempts - check the device!", c.idx)
                    self._finish_cycle(now, watch_deflate=True, restart=False)
            return True

        if st == "deflating":
            if self.stopping:
                return False
            pm = self._mean_p(0.5)
            if not stalled and len(self.p_recent) >= 50 and pm < DEFLATED_MMHG:
                secs = now - self.state_t0
                self.writer.update_deflate(self.deflate_idx, round(secs, 1), None)
                self.log.info("Inflation %d: fully deflated (took %.1f s to fall below %g mmHg)",
                              self.deflate_idx, secs, DEFLATED_MMHG)
                self._set_state("rest", now)
            elif now - self.state_t0 > DEFLATE_WATCH_S:
                self.writer.update_deflate(self.deflate_idx, None, f"after {DEFLATE_WATCH_S:g} s still {pm:.1f} mmHg")
                self.log.warning("Inflation %d: %g s after deflation the pressure is still %.1f mmHg; "
                                 "may not fully deflate",
                                 self.deflate_idx, DEFLATE_WATCH_S, pm)
                self._set_state("rest", now)
            elif self.auto_restart_at is not None and now >= self.auto_restart_at and not stalled:
                self.writer.update_deflate(self.deflate_idx, None, "re-inflated before fully deflated")
                self.auto_restart_at = None
                self._start_cycle(now, "automatic re-inflation")
            return True

        if st == "rest":
            if self.stopping:
                return False
            if stalled:
                return True
            # the pump should not be on while not inflating
            if self.last is not None and self.last.mode != 0:
                if self.stray_since is None:
                    self.stray_since = now
                elif now - self.stray_since > 2.0:
                    self.log.warning("Pump on while not inflating (mode %s); sending the deflate command",
                                     MODE_NAMES.get(self.last.mode))
                    self._send("off")
                    self.stray_since = now
            else:
                self.stray_since = None
            if self.auto_restart_at is not None and now >= self.auto_restart_at:
                self.auto_restart_at = None
                self._start_cycle(now, "automatic re-inflation")
            return True
        return True

    def _start_cycle(self, now: float, why: str):
        if self.segment is None:
            self._new_segment()
        if (self.cfg.auto_zero and self.pending_zero is None and self.pump_off_since is not None
                and now - self.pump_off_since >= AUTO_ZERO_MIN_OFF_S):
            self.pending_zero = self._do_zero()           
            now = time.perf_counter()
        self.cycle_no += 1
        c = CycleRecord(self.cycle_no, self.cfg.p_start)
        c.baseline = self._mean_p(1.0)
        c.zero_corr, self.pending_zero = self.pending_zero, None
        self.cycle = c
        self.auto_restart_at = None
        self.cmd_tries = 1
        self.pend_level = None
        self.last_eval = None
        self.ctrl_phase = "adjust"
        self.off_restart = False
        self._send(f"t{c.level:g}")
        self._set_state("inflate_cmd", now)
        self.writer.submit_cycle(c.row())
        self.log.info("Inflation %d (%s): inflate command sent -> starting pressure %g mmHg (pressure before: %.1f mmHg)",
                      c.idx, why, c.level, c.baseline)

    def _request_off(self, now: float, reason: str, restart: bool):
        c = self.cycle
        if c is not None and not c.end_reason:
            c.end_reason = reason
        self.off_restart = restart
        self._send("off")
        self.cmd_tries = 1
        self._set_state("deflate_cmd", now)

    def _finish_cycle(self, now: float, watch_deflate: bool, restart: bool):
        c = self.cycle
        self.cycle = None
        c.status = "ended"
        c.end_reason = c.end_reason or "ended"
        self.writer.submit_cycle(c.row())
        self.deflate_idx = c.idx
        self.pend_level = None
        self.log.info("Inflation %d ended (%s): %s", c.idx, c.end_reason, c.summary_text())
        self._set_state("deflating" if watch_deflate else "rest", now)
        if restart:
            self._schedule_restart(now)

    def _schedule_restart(self, now: float):
        if self.stopping or self.cfg.auto_restart_s <= 0:
            return
        self.restart_times = [t for t in self.restart_times if now - t < 1800.0]
        if len(self.restart_times) >= AUTO_RESTART_MAX:
            self.log.warning("Already re-inflated automatically %d times within 30 min; no more automatic re-inflation "
                             "(type start when needed)", AUTO_RESTART_MAX)
            return
        self.restart_times.append(now)
        self.auto_restart_at = now + self.cfg.auto_restart_s
        self.log.info("Re-inflating automatically in %g s (no. %d within 30 min; type off to cancel)",
                      self.cfg.auto_restart_s, len(self.restart_times))

    def _set_state(self, st: str, now: float):
        self.state = st
        self.state_t0 = now

    # ---------------- SQI closed-loop control ----------------
    def _ctrl_tick(self, now: float):
        c = self.cycle
        # target commands: wait for the device to carry them out; resend after a timeout.
        # the device acknowledged the command but the target in the data stays lower -> the device limits the maximum
        # target; use that as the maximum pressure
        if self.pend_level is not None and now - self.pend_t > CMD_ACK_TIMEOUT_S:
            s = self.last
            if self.pend_acked and s is not None and s.mode == 2 and s.target < self.pend_level - 0.05:
                self._dev_clamped(s.target)
            elif self.pend_tries < 3:
                self.pend_tries += 1
                self.log.warning("Inflation %d: the device did not carry out the new target; resending t%g (attempt %d)",
                                 c.idx, self.pend_level, self.pend_tries)
                self.pend_acked = self._send(f"t{self.pend_level:g}") or self.pend_acked
                self.pend_t = now
            else:
                self.log.error("Inflation %d: no response to the target command t%g after several attempts; "
                               "deflating", c.idx, self.pend_level)
                self._request_off(now, "no response to the target command", restart=True)
                return
        # evaluate every STEP_INTERVAL_S
        if self.last is not None and self.last.dev_ms - self.int_dev0 >= self.cfg.step_s * 1000.0:
            self._ctrl_evaluate(now)

    def _ctrl_evaluate(self, now: float):
        c = self.cycle
        cfg = self.cfg
        std = self.std
        t0, t1 = self.int_dev0, self.last.dev_ms
        if len(self.ctrl_buf) < FS:            # should not happen (the buffer always holds the last 30 s)
            self.int_dev0 = t1
            return
        buf = np.asarray(self.ctrl_buf, dtype=float)
        a = self.beat_sqi.analyze(buf[:, 0], buf[:, 1], t0, t1, settle_s=self.int_settle)
        pct, n_good, flags = std.judge(a)
        m = (buf[:, 0] >= t0 + self.int_settle * 1000.0) & (buf[:, 0] <= t1)
        pm = float(buf[m, 2].mean()) if m.any() else float("nan")
        psd = float(buf[m, 2].std()) if m.any() else float("nan")
        vm = float(buf[m, 3].mean()) if m.any() else float("nan")
        level = c.level
        was_hold = self.ctrl_phase == "hold"
        good = pct >= std.good_pct
        new_level = None
        if good:
            decision = "stop (good)"
            act = f">= {std.good_pct:g}% -> stop increasing, hold {level:g} mmHg"
        elif level < self.p_max_eff - 0.05:
            new_level = min(level + cfg.p_step, self.p_max_eff)
            decision = "step up"
            act = (f"< {std.good_pct:g}% -> " + ("signal worse, inflating again" if was_hold else "step up")
                   + f" to {new_level:g} mmHg")
        else:
            decision = "stop (max)"
            act = f"< {std.good_pct:g}%, already at the maximum pressure {level:g} mmHg -> hold"
        notes = [a.note] if a.note else []
        if np.isfinite(pm) and abs(pm - level) > 5.0:
            notes.append(f"pressure off target ({pm - level:+.1f} mmHg)")
        if self.pend_level is not None:
            notes.append("previous step not confirmed by the device")
        c.n_eval += 1
        ev = c.n_eval
        row = {
            "Cycle": c.idx, "Eval": ev, "Time": self._wall_est(t1), "_file": self.segment.name + ".xlsx",
            "_dev": int(t1), "Phase": self.ctrl_phase, "Target_mmHg": level, "P_mean": rnd(pm, 2),
            "P_std": rnd(psd, 2), "Vout_V": rnd(vm, 2), "Settle_s": self.int_settle, "Evaluated_s": rnd(a.eval_s, 2),
            "Beats": len(a.beats), "Good_beats": n_good, "Good_pct": rnd(pct, 1), "SQI_median": rnd(a.sqi_median, 3),
            "SQI_min": rnd(a.sqi_min, 3), "HR_bpm": rnd(a.hr, 1), "PI_pct": rnd(a.pi_pct, 3),
            "Std_SQI_lo": std.sqi_lo, "Std_SQI_hi": std.sqi_hi, "Std_good_pct": std.good_pct,
            "Std_beat_rules": std.rules_text(), "Decision": decision, "New_target_mmHg": new_level,
            "Note": "; ".join(notes) or None,
        }
        self.writer.submit_step(row)
        self.last_step_row = row
        self.steps_csv.write([[fmt_wall(row["Time"]) if k == "Time" else ("" if row[k] is None else row[k])
                               for k in STEP_HEADERS]])
        self.beats_csv.write([[c.idx, ev, fmt_wall(self._wall_est(b.t_end * 1000.0)), int(round(b.t_end * 1000.0)),
                               round(b.dur_s, 3), round(b.hr, 1), round(b.int_dev_pct, 1),
                               "" if rnd(b.amp_ratio, 3) is None else rnd(b.amp_ratio, 3),
                               "" if rnd(b.sqi, 4) is None else rnd(b.sqi, 4), round(b.overlap_s, 3), int(ok)]
                              for b, ok in zip(a.beats, flags)])
        c.add_eval(pct, a, good)
        self.last_eval = (pct, a)
        if was_hold and np.isfinite(pm) and level - pm > 5.0 and not c.low_warned:
            c.low_warned = True
            self.log.warning("Inflation %d: target %g mmHg but only %.1f mmHg measured (pump voltage %.1f V) - the air path "
                             "may leak too much (leak hole too large, or a leak / tubing); higher targets "
                             "cannot be reached",
                             c.idx, level, pm, vm)
        extra = ""
        if good and "First_good" not in c.events:
            self._event("First_good", self.last)
            extra = " (first good evaluation)"
        # the next evaluation interval starts here
        self.int_dev0 = t1
        if new_level is not None:
            self.pend_acked = self._send(f"t{new_level:g}")
            self.pend_level, self.pend_t, self.pend_tries = new_level, now, 1
            c.level = new_level
            c.max_level = max(c.max_level, new_level)
            c.n_steps += 1
            if new_level >= self.p_max_eff - 0.05 and "Max_set" not in c.events:
                self._event("Max_set", self.last)
            self.ctrl_phase = "adjust"
            self.int_settle = cfg.settle_s
        else:
            self.ctrl_phase = "hold"
            self.int_settle = 0.0
        med = f"{a.sqi_median:.3f}" if np.isfinite(a.sqi_median) else "--"
        self.log.info("Inflation %d evaluation %d: target %g mmHg, measured %.1f±%.1f, %d beats (%d good), median SQI %s, "
                      "good %.0f%%%s %s%s", c.idx, ev, level, pm, psd, len(a.beats), n_good, med, pct,
                      f" ({a.note})" if a.note else "", act, extra)

    def _dev_clamped(self, value: float):
        """The device limited the target to a lower value (the maximum target the device allows)"""
        c = self.cycle
        self.log.warning("The device limited the target to %g mmHg (its maximum allowed target). Maximum pressure for this "
                         "run set to %g mmHg; to reach %g mmHg, raise the maximum target in the device program",
                         value, value, self.cfg.p_max)
        self.dev_max = self.p_max_eff = value
        self.writer.dev_info = dict(self.writer.dev_info, max_target=value, p_max_eff=value)
        c.level = value
        c.max_level = value
        if "Max_set" not in c.events:
            self._event("Max_set", self.last)
        row = self.last_step_row
        if row is not None and row["Cycle"] == c.idx:
            note = "; ".join(x for x in (row["Note"], f"device limited the target to {value:g}") if x)
            self.last_step_row = dict(row, New_target_mmHg=value, Note=note)
            self.writer.submit_step(self.last_step_row)
        self.pend_level = None

    # ---------------- zeroing ----------------
    def _zero_check(self) -> Tuple[bool, str, float]:
        if len(self.p_recent) < int(FS * 5 * 0.8):
            return False, "not enough data", float("nan")
        v = np.asarray(self.p_recent, dtype=float)
        m, sd = float(v.mean()), float(v.std())
        if self.last is None or self.last.mode != 0:
            return False, "pump not off", m
        if sd > AUTO_ZERO_MAX_STD:
            return False, f"pressure not stable (5 s SD {sd:.1f} mmHg)", m
        if abs(m) > AUTO_ZERO_MAX_ABS:
            return False, f"reading too far from zero ({m:.1f} mmHg)", m
        return True, "", m

    def _do_zero(self, startup: bool = False) -> Optional[float]:
        """
        Zero the pressure sensor: with the pump off, the device takes the current reading as zero (~0.5 s, no
        data sent meanwhile). startup=True (start-up sequence): always zero, only warn if the reading does not
        meet the conditions; before later inflations, zeroing is skipped if the reading does not meet them
        """
        ok, why, m = self._zero_check()
        if not ok:
            if not startup:
                self.log.warning("Zeroing skipped: %s", why)
                return None
            self.log.warning("Check before zeroing: %s (zeroing anyway)", why)
        self.zeroing = True            # ~0.5 s without data from the device; not counted as missing
        try:
            self._send("zero")
            self._wait(1.5)
            self.p_recent.clear()
            self._wait(0.6)
        finally:
            self.zeroing = False
        after = self._mean_p(0.5)
        self.log.info("Zeroing: reading %+.2f mmHg before, %+.2f mmHg after", m, after)
        if np.isfinite(after) and abs(after) > 3.0:
            self.log.warning("Reading still %+.1f mmHg after zeroing: the device may not have accepted it (pump not off, "
                             "not fully deflate, or the offset beyond what the device allows)", after)
        return m if np.isfinite(m) else None

    # ---------------- utilities ----------------
    def _wait(self, sec: float):
        t_end = time.perf_counter() + sec
        while time.perf_counter() < t_end and not self.stop_requested.is_set():
            self._drain()
            self._segment_housekeeping(time.perf_counter())
            time.sleep(0.05)

    def _mean_p(self, sec: float) -> float:
        n = len(self.p_recent)
        if n == 0:
            return float("nan")
        k = min(n, max(1, int(FS * sec)))
        return float(np.mean(list(itertools.islice(self.p_recent, n - k, n))))

    def _send(self, cmd: str) -> bool:
        ok = self.link.send(cmd)
        self.log.debug("-> device: %s%s", cmd, "" if ok else " (BLE not connected or write failed)")
        return ok

    def _phase_text(self, now: float) -> str:
        st = self.state
        c = self.cycle
        if st == "init":
            return "STARTING"
        if st == "rest":
            if self.auto_restart_at is not None:
                return f"REST  auto re-inflate in {max(0.0, self.auto_restart_at - now):3.0f}s"
            return "REST  (type start)"
        if st in ("inflate_cmd", "inflate") and c is not None:
            return f"C{c.idx} INFLATE->{c.p_start:g} {now - self.state_t0:4.1f}s"
        if st == "control" and c is not None:
            txt = f"C{c.idx} {self.ctrl_phase.upper()} {c.level:g}"
            if self.last_eval is not None:
                txt += f" Q{self.last_eval[0]:3.0f}%"
            return txt
        if st == "deflate_cmd" and c is not None:
            return f"C{c.idx} DEFLATE"
        return f"C{self.deflate_idx} DEFLATING {now - self.state_t0:3.0f}s"

    def _status(self, now: float):
        if now - self.last_status < 1.0:
            return
        self.last_status = now
        seg = self.segment
        if seg is not None:
            seg.flush()
            if seg.journal_error and not seg.journal_warned:
                seg.journal_warned = True
                self.log.warning("Writing the backup file %s failed (%s; disk full?). Recording and pressure control continue; "
                                 "the data are kept in memory and the xlsx is still saved at the end of the segment",
                                 seg.journal_path.name, seg.journal_error)
        if len(self.ctrl_buf) >= FS * 3:
            buf = np.asarray(self.ctrl_buf, dtype=float)
            t1 = buf[-1, 0]
            self.live = self.beat_sqi.analyze(buf[:, 0], buf[:, 1], t1 - LIVE_SQI_S * 1000.0, t1)
            self.live_pct = self.std.judge(self.live)[0]
        a = self.live
        if a is not None and a.beats and np.isfinite(a.sqi_median):
            q = f"SQI {a.sqi_median:4.2f}  good {self.live_pct:3.0f}%  HR {a.hr:5.1f}  PI {a.pi_pct:4.2f}%"
            title = f"SQI {a.sqi_median:.2f} | good {self.live_pct:.0f}%"
        else:
            note = (a.note or "too few beats") if a is not None else "waiting for data"
            q = f"SQI --  ({note})"
            title = "SQI --"
        phase = self._phase_text(now)
        s = self.last
        p = self._mean_p(1.0)
        if s is not None:
            tgt = f"{s.target:5.1f}" if s.mode == 2 else "  -- "
            mode = MODE_NAMES.get(s.mode, "?")
            info = f"P {p:6.1f} mmHg  T {tgt}\nV {s.vout:5.2f} V  {mode}\n{phase}"
            line = f"{phase} | P {p:6.1f}/{tgt} mmHg  V {s.vout:5.2f} {mode:<3} | {q}"
        else:
            info = line = f"{phase} | waiting for data"
        self.display.set_text(info, title)

        if now - self.last_rx > DATA_STALL_S and not self.stall_logged:
            self.stall_logged = True
            self.log.warning("No data for more than %g s (BLE link?)", DATA_STALL_S)
        interval = STATUS_ACTIVE_S if self.state in ACTIVE_STATES else STATUS_REST_S
        if now - self.last_print >= interval:
            self.last_print = now
            bad = self.link.bad_frames - self.bad_seen
            self.bad_seen = self.link.bad_frames
            extra = f" | miss {self.missing}" + (f" bad {bad}" if bad else "")
            self.missing = 0
            self.log.info("%s%s", line, extra)

    def _shutdown(self):
        try:
            if self.cycle is not None:
                c = self.cycle
                c.end_reason = c.end_reason or (f"program exit ({self.stop_reason})" if self.stop_reason else "program exit")
                self.off_restart = False
                self._send("off")
                self._set_state("deflate_cmd", time.perf_counter())
                t_end = time.perf_counter() + 2.0
                while self.cycle is not None and time.perf_counter() < t_end:
                    self._drain()
                    time.sleep(0.02)
                if self.cycle is not None:
                    self._finish_cycle(time.perf_counter(), watch_deflate=False, restart=False)
            self._send("off")
            self._wait_quiet(0.3)              # also record the frames after the pump is off
        except Exception:
            self.log.exception("error while stopping")
        finally:
            self.steps_csv.close()
            self.beats_csv.close()
            self._close_segment("program exit")

    def _wait_quiet(self, sec: float):
        t_end = time.perf_counter() + sec
        while time.perf_counter() < t_end:
            self._drain()
            time.sleep(0.02)


# ============================================================
# Live plot: IR on top, pressure below (with target and maximum lines); command box at the bottom
# ============================================================
class LivePlot:
    def __init__(self, display: DisplayState, cmd_q: Optional["queue.Queue"] = None):
        import matplotlib.pyplot as plt
        from matplotlib.animation import FuncAnimation

        self.d = display
        self.cmd_q = cmd_q
        self.fig, (self.ax_ir, self.ax_p) = plt.subplots(
            2, 1, figsize=(12, 8.6), gridspec_kw={"height_ratios": [2, 1]}
        )
        try:
            self.fig.canvas.manager.set_window_title("PPG + pressure monitor (SQI control)")
        except Exception:
            pass
        self.line_ir, = self.ax_ir.plot([], [], lw=1.5, color="royalblue")
        self.ax_ir.set_title("Live IR Signal", fontsize=16, fontweight="bold")
        self.ax_ir.set_ylabel("IR", fontsize=14, fontweight="bold")
        self.ax_ir.set_xlabel("Time (s)")
        self.ax_ir.grid(True)

        self.line_p, = self.ax_p.plot([], [], lw=1.2, color="darkorange", label="pressure")
        self.line_tg, = self.ax_p.plot([], [], lw=1.2, ls="--", color="gray", label="target")
        self.ax_p.axhline(display.p_max, lw=1.0, ls=":", color="red", label="max")
        self.ax_p.set_xlabel("Time (min)", fontsize=14, fontweight="bold")
        self.ax_p.set_ylabel("Pressure (mmHg)", fontsize=14, fontweight="bold")
        self.ax_p.grid(True)
        self.ax_p.legend(loc="upper left")
        self.info = self.ax_p.text(
            0.99, 0.04, "", transform=self.ax_p.transAxes, ha="right", va="bottom",
            multialignment="left", fontsize=11, family="monospace",
            bbox=dict(facecolor="white", edgecolor="black", boxstyle="round,pad=0.4"),
        )
        self.fig.tight_layout(rect=(0, 0.07, 1, 1))
        # command box: click it, type a command and press Enter (same as typing in the console)
        self.msg = self.fig.text(0.56, 0.033, "", ha="left", va="center", fontsize=10, color="dimgray")
        self.box = None
        self._busy = False
        if cmd_q is not None:
            try:
                from matplotlib.widgets import TextBox
                self.box = TextBox(self.fig.add_axes([0.1, 0.012, 0.44, 0.042]), "Command ")
                self.box.on_submit(self._submit)
            except Exception:
                self.box = None
        self.anim = FuncAnimation(self.fig, self.update, interval=PLOT_UPDATE_MS, cache_frame_data=False)

    def _submit(self, text: str):
        text = text.strip()
        if not text or self._busy:
            return
        self._busy = True
        try:
            self.cmd_q.put(("plot", text))
            self.box.set_val("")              # clear (set_val triggers submit again; empty text is ignored)
        finally:
            self._busy = False

    def update(self, _frame):
        d = self.d
        with d.lock:
            t_ir = np.asarray(d.t_ir, dtype=float)
            ir = np.asarray(d.ir, dtype=float)
            t_p = np.asarray(d.t_p, dtype=float)
            p = np.asarray(d.p, dtype=float)
            tg = np.asarray(d.tg, dtype=float)
            info, sqi, msg = d.info_text, d.sqi_text, d.msg_text
        artists = (self.line_ir, self.line_p, self.line_tg, self.info, self.msg)
        self.info.set_text(info)
        self.msg.set_text(msg)
        if len(t_ir) == 0:
            return artists

        tmax = t_ir[-1]
        m = t_ir >= tmax - IR_DISPLAY_SECONDS
        self.line_ir.set_data(t_ir[m], ir[m])
        self.ax_ir.set_xlim(max(0.0, tmax - IR_DISPLAY_SECONDS), max(tmax, IR_DISPLAY_SECONDS))
        lo, hi = float(ir[m].min()), float(ir[m].max())
        margin = max((hi - lo) * 0.05, 50.0)
        self.ax_ir.set_ylim(lo - margin, hi + margin)
        self.ax_ir.set_title(f"Live IR    {sqi}", fontsize=15, fontweight="bold")

        if len(t_p):
            tm = t_p / 60.0
            self.line_p.set_data(tm, p)
            self.line_tg.set_data(tm, tg)
            self.ax_p.set_xlim(max(0.0, tm[-1] - P_DISPLAY_MINUTES), max(tm[-1], P_DISPLAY_MINUTES))
            self.ax_p.set_ylim(min(0.0, float(np.nanmin(p)) - 5.0), max(d.p_max + 10.0, float(np.nanmax(p)) + 10.0))
        return artists


def run_plot(display: DisplayState, monitor: Monitor, log: logging.Logger):
    try:
        import matplotlib.pyplot as plt
    except ImportError:
        log.warning("matplotlib is not installed; no live plot")
        return
    plt.ion()
    plot = LivePlot(display, monitor.cmd_q)
    plt.show(block=False)
    while monitor.is_alive():
        if not plt.fignum_exists(plot.fig.number):
            log.info("Plot window closed; monitoring continues in the background. Type commands in the console; "
                     "Ctrl+C or quit to exit")
            return
        plt.pause(0.2)
    plt.close("all")


# ============================================================
# Keep the PC awake
# ============================================================
class KeepAwake:
    """
    Keep the PC from sleeping during long recordings (Windows / macOS).
    Note: closing the laptop lid may still put it to sleep; in the power settings set the lid action to
    "do nothing" and keep the laptop plugged in.
    """

    def __init__(self, log: logging.Logger):
        self.log = log
        self.proc: Optional[subprocess.Popen] = None
        self.win = False

    def enable(self):
        try:
            if sys.platform == "win32":
                es_continuous, es_system_required = 0x80000000, 0x00000001
                if ctypes.windll.kernel32.SetThreadExecutionState(es_continuous | es_system_required):
                    self.win = True
                    self.log.info("Windows sleep blocked (restored at exit)")
            elif sys.platform == "darwin":
                self.proc = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
                self.log.info("macOS sleep blocked (caffeinate, restored at exit)")
            else:
                self.log.warning("Make sure the computer does not go to sleep (on Linux, run this program with systemd-inhibit)")
        except Exception as e:
            self.log.warning("Could not block sleep (%s); turn off automatic sleep in the system settings", e)

    def disable(self):
        try:
            if self.win:
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
            if self.proc is not None:
                self.proc.terminate()
        except Exception:
            pass


# ============================================================
# Start-up
# ============================================================
def setup_logging(path: Path) -> Tuple[logging.Logger, QueueListener]:
    """
    Log to session.log and to the console. Console output goes through a queue to a separate thread, so
    that even if the console window hangs (e.g. a click puts a Windows console into "select" mode),
    recording and pressure control do not.
    """
    log = logging.getLogger("ppg_monitor")
    log.setLevel(logging.DEBUG)
    log.handlers.clear()
    fh = logging.FileHandler(path, encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(logging.Formatter("%(asctime)s.%(msecs)03d %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S"))
    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(logging.INFO)
    ch.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
    q: "queue.SimpleQueue" = queue.SimpleQueue()
    qh = QueueHandler(q)
    qh.setLevel(logging.INFO)
    listener = QueueListener(q, ch, respect_handler_level=True)
    listener.start()
    log.addHandler(fh)
    log.addHandler(qh)
    return log, listener


def disable_console_quick_edit():
    """
    In the Windows console's "Quick Edit" mode, a mouse click in the window pauses the program's output;
    turn it off while running. Returns a function to call at exit that restores the original setting (so
    console text can be selected and copied with the mouse again).
    """
    if sys.platform != "win32":
        return lambda: None
    try:
        k32 = ctypes.windll.kernel32
        h = k32.GetStdHandle(-10)                       # STD_INPUT_HANDLE
        mode = ctypes.c_uint32()
        if k32.GetConsoleMode(h, ctypes.byref(mode)):
            old = mode.value
            new = (old | 0x0080) & ~0x0040              # ENABLE_EXTENDED_FLAGS, without ENABLE_QUICK_EDIT_MODE
            if new != old and k32.SetConsoleMode(h, new):
                return lambda: k32.SetConsoleMode(h, old)
    except Exception:
        pass
    return lambda: None


def install_stop_signals():
    """Ctrl+C, kill (SIGTERM) and closing the terminal (SIGHUP) all take the same "deflate -> save -> exit" path"""
    def _stop(signum, frame):
        raise KeyboardInterrupt

    try:
        signal.signal(signal.SIGINT, signal.default_int_handler)
    except (ValueError, OSError):
        pass
    for name in ("SIGTERM", "SIGHUP", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            if name == "SIGHUP" and signal.getsignal(sig) == signal.SIG_IGN:
                continue                     # started with nohup: keep running after the terminal is closed
            signal.signal(sig, _stop)
        except (ValueError, OSError):
            pass


def ignore_further_stops(log: logging.Logger):
    """Already stopping: pressing Ctrl+C again only shows a message and does not interrupt saving"""
    def _busy(signum, frame):
        log.info("Deflating and saving data, please wait ...")

    for name in ("SIGINT", "SIGTERM", "SIGHUP", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            if signal.getsignal(sig) != signal.SIG_IGN:
                signal.signal(sig, _busy)
        except (ValueError, OSError):
            pass


def start_console_input(q: "queue.Queue", log: logging.Logger):
    """
    Put commands typed in the console (ended by Enter) in the queue for the monitor thread.
    Read with os.read so that the program never hangs on stdin at exit
    """
    try:
        fd = sys.stdin.fileno()
    except (AttributeError, ValueError, OSError):
        log.info("No console input available (type commands in the Command box of the plot window)")
        return
    enc = getattr(sys.stdin, "encoding", None) or "utf-8"

    def reader():
        buf = b""
        while True:
            try:
                chunk = os.read(fd, 1024)
            except OSError:
                return
            if not chunk:
                return
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                text = line.decode(enc, errors="replace").strip()
                if text:
                    q.put(("console", text))

    threading.Thread(target=reader, name="console-input", daemon=True).start()


def parse_args():
    p = argparse.ArgumentParser(description="BLE PPG + pressure monitor with signal-quality (SQI) based pressure "
                                            "control (V7.2): at start the pump is switched off, the pressure "
                                            "sensor is zeroed after a short wait, then the pressure is raised "
                                            "step by step until the PPG "
                                            "signal meets the quality standard and held until 'off' or exit; the "
                                            "quality standard can be changed while running; continuous recording "
                                            "with automatic file splitting. Type 'help' while running for commands.")
    p.add_argument("--ble-name", default=BLE_NAME, help="BLE name of the device, or part of it (default %(default)s)")
    p.add_argument("--ble-address", default=BLE_ADDRESS,
                   help="BLE address of the device (macOS: the UUID shown in the log); default: find by name / service")
    p.add_argument("--startup-wait", type=float, default=STARTUP_WAIT_S,
                   help="seconds between switching the pump off and zeroing the pressure sensor at start "
                        "(default %(default)s)")
    p.add_argument("--start", type=float, default=P_START_MMHG, help="starting pressure (mmHg)")
    p.add_argument("--step", type=float, default=P_STEP_MMHG, help="pressure increase per step (mmHg)")
    p.add_argument("--interval", type=float, default=STEP_INTERVAL_S, help="evaluation interval (s)")
    p.add_argument("--pmax", type=float, default=P_MAX_MMHG, help="maximum (protection) pressure (mmHg)")
    p.add_argument("--settle", type=float, default=SETTLE_S, help="seconds after each step left out of the evaluation")
    p.add_argument("--sqi", type=float, nargs="+", default=list(SQI_RANGE), metavar="LO",
                   help="SQI range of a good beat: LO [HI] (default %(default)s)")
    p.add_argument("--pct", type=float, default=SQI_GOOD_PCT,
                   help="required %% of each evaluation covered by good beats (default %(default)s)")
    p.add_argument("--hr", type=float, nargs=2, default=list(BEAT_HR_RANGE), metavar=("MIN", "MAX"),
                   help="heart-rate range of a good beat in bpm (default %(default)s)")
    p.add_argument("--int-tol", type=float, default=BEAT_INT_TOL_PCT,
                   help="beat-interval tolerance of a good beat in %% (default %(default)s)")
    p.add_argument("--amp", type=float, nargs=2, default=list(BEAT_AMP_RANGE), metavar=("LO", "HI"),
                   help="amplitude range of a good beat, x median (default %(default)s)")
    p.add_argument("--no-auto-start", action="store_true", help="wait for the 'start' command instead of inflating at once")
    p.add_argument("--auto-restart", type=float, default=AUTO_RESTART_S,
                   help="seconds before re-inflating after a non-manual stop; 0 = never (default %(default)s)")
    p.add_argument("--hours", type=float, default=RUN_HOURS, help="total run time (h); 0 = until Ctrl+C / quit")
    p.add_argument("--segment", type=float, default=SEGMENT_MIN, help="length of each data file (min)")
    p.add_argument("--csv", action="store_true", default=SAVE_CSV, help="also save each data file as CSV")
    p.add_argument("--inflate-timeout", type=float, default=INFLATE_TIMEOUT_S,
                   help="stop if the starting pressure is not reached within this time (s)")
    p.add_argument("--no-auto-zero", action="store_true", help="do not re-zero the pressure sensor before inflating")
    p.add_argument("--no-plot", action="store_true", help="no live plot window (console only)")
    p.add_argument("--out", default="data", help="output folder (default: data)")
    return p.parse_args()


def validate(cfg: Config) -> Optional[str]:
    if not 0 < cfg.p_start <= cfg.p_max <= DEV_TARGET_MAX:
        return f"need 0 < starting pressure <= maximum pressure <= {DEV_TARGET_MAX:g} mmHg"
    if not 0 <= cfg.startup_wait_s <= 60:
        return "the wait before zeroing at start must be within 0-60 s"
    if not 0 < cfg.p_step <= 20:
        return "the pressure step must be within 0-20 mmHg"
    if cfg.step_s < 3.0:
        return "the evaluation interval must be at least 3 s (each evaluation needs a few complete beats)"
    if not 0 <= cfg.settle_s <= cfg.step_s - 2.0:
        return f"the settling time after a step must be within 0-{cfg.step_s - 2.0:g} s (evaluation interval - 2 s)"
    err = cfg.std.check()
    if err:
        return "quality standard: " + err
    if cfg.run_s < 0 or cfg.inflate_timeout_s <= 0:
        return "the run time cannot be negative and the inflation timeout must be above 0"
    if cfg.auto_restart_s != 0 and cfg.auto_restart_s < 10:
        return "the automatic re-inflation delay must be 0 (never) or at least 10 s"
    if not 1.0 * 60 <= cfg.segment_s <= 150.0 * 60:
        return "the length of each file must be within 1-150 min (150 min ≈ 900,000 rows, close to the Excel sheet limit)"
    return None


def main():
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass
    args = parse_args()
    if len(args.sqi) not in (1, 2):
        print("Argument error: --sqi needs 1 or 2 values (low [high])")
        sys.exit(2)
    std = QualityStandard(sqi_lo=args.sqi[0], sqi_hi=args.sqi[1] if len(args.sqi) == 2 else SQI_RANGE[1],
                          good_pct=args.pct, hr_min=args.hr[0], hr_max=args.hr[1], int_tol_pct=args.int_tol,
                          amp_lo=args.amp[0], amp_hi=args.amp[1])
    cfg = Config(p_start=args.start, p_step=args.step, step_s=args.interval, p_max=args.pmax, settle_s=args.settle,
                 std=std, auto_start=AUTO_START and not args.no_auto_start, auto_restart_s=args.auto_restart,
                 run_s=args.hours * 3600.0, reach_tol=REACH_TOL_MMHG, inflate_timeout_s=args.inflate_timeout,
                 auto_zero=AUTO_ZERO and not args.no_auto_zero, segment_s=args.segment * 60.0,
                 save_csv=bool(args.csv), startup_wait_s=args.startup_wait, ble_name=args.ble_name or "",
                 ble_address=args.ble_address or None)
    err = validate(cfg)
    if err:
        print("Argument error: " + err)
        sys.exit(2)

    out_dir = Path(args.out) / f"session_{datetime.now():%Y%m%d_%H%M%S}"
    out_dir.mkdir(parents=True, exist_ok=True)
    restore_console = disable_console_quick_edit()
    log, console = setup_logging(out_dir / "session.log")
    try:
        run(args, cfg, out_dir, log)
    finally:
        console.stop()          # show the log lines not yet printed
        restore_console()


def run(args, cfg: Config, out_dir: Path, log: logging.Logger):
    install_stop_signals()
    link = BleLink(cfg.ble_name, cfg.ble_address, log)
    log.info("BLE: looking for the device (%s); data are saved to %s", link.describe_target(), out_dir.resolve())
    link.start()

    writer = Writer(out_dir, cfg, log)
    writer.start()
    display = DisplayState()
    display.p_max = cfg.p_max
    monitor = Monitor(link, cfg, writer, display, out_dir, log)
    monitor.start()
    start_console_input(monitor.cmd_q, log)
    keep = KeepAwake(log)
    keep.enable()
    try:
        if not args.no_plot:
            try:
                run_plot(display, monitor, log)
            except KeyboardInterrupt:
                raise
            except Exception:
                log.exception("Live plot error; monitoring continues in the background. Type commands in the console; "
                              "Ctrl+C or quit to exit")
        while monitor.is_alive():
            monitor.join(0.5)
    except KeyboardInterrupt:
        log.info("Stopping: deflating and saving data, please wait ...")
    finally:
        ignore_further_stops(log)
        monitor.stop_requested.set()
        while monitor.is_alive():
            try:
                monitor.join(0.5)
            except KeyboardInterrupt:
                pass
        keep.disable()
        writer.close()
        link.close()
        if not args.no_plot:
            try:
                import matplotlib.pyplot as plt
                plt.close("all")
            except Exception:
                pass
        if monitor.failed:
            log.error("%s", monitor.failed)
        log.info("Done. Data saved in %s", out_dir.resolve())


if __name__ == "__main__":
    main()
