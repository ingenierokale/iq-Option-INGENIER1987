# -*- coding: utf-8 -*-
# pyright: reportMissingTypeStubs=false
"""
================================================================================
🤖 BOT INGENIER1987 · HYBRID LSTM M1 (EMA + MACD + STOCH + ADX + IA LSTM)
================================================================================
✅ PARES + VELAS "FORMA CORRECTA" (tomado de tu BOT v5):
   - Pares: get_all_init_v2 -> actives -> name + enabled + not is_suspended
   - Velas: get_candles(pair, tf, n, endtime=server_ts-1) -> DF limpio open/close/high/low
✅ Conexión PRO:
   - check_connect + reconnect + backoff
   - keepalive thread (ping + reconnect)
✅ Selector pares: AUTO(JSON) / SCAN (seguro) / MANUAL
✅ Preflight velas
✅ Entrada SOLO inicio de vela (0-2s) con server_timestamp
✅ Resultados: check_win_v3 + fallback get_position_details
✅ Licencia Google Sheets (Service Account): IQ_ID -> CORREO bloqueado
✅ IA LSTM:
   - secuencia 60 velas (default)
   - features: close, ema20, ema50, macd_hist, stoch_k, stoch_d
   - umbral prob 0.65
✅ Sin martingala:
   - FIJO o ESCALERA (solo reinvierte ganancia)
✅ Logs CSV
================================================================================
"""

from __future__ import annotations

import csv
import getpass
import html
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import requests

from iqoptionapi.stable_api import IQ_Option  # type: ignore

# Silencia spam root
logging.getLogger().setLevel(logging.WARNING)

# =============================================================================
# TZ
# =============================================================================
BOGOTA_TZ = timezone(timedelta(hours=-5))


def now_bogota_str() -> str:
    return datetime.now(BOGOTA_TZ).strftime("%Y-%m-%d %H:%M:%S")


def safe_float(x: Any, default: float = 0.0) -> float:
    try:
        return float(x)
    except Exception:
        return default


def clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def normalize_symbol(name: str) -> str:
    # Igual que tu bot v5: saca prefijo de "name" si viene con puntos
    s = str(name).strip()
    s = s.split(".")[-1].strip()
    s = s.replace("/", "").replace(" ", "")
    return s


def is_valid_symbol(sym: str) -> bool:
    return bool(re.search(r"[A-Za-z]", str(sym)))


# =============================================================================
# LICENSE CONFIG (Sheets Service Account)
# =============================================================================

LICENSE_REQUIRED = str(os.getenv("LICENSE_REQUIRED", "1")).strip().lower() not in (
    "0",
    "false",
    "no",
)

DEFAULT_SHEET_ID = "1snBVBoBxHwV7LrPU9eFE6DvNhHR4UdMux7AS4HiT3KY"
GOOGLE_SHEETS_ID = os.getenv(
    "GOOGLE_SHEETS_ID", os.getenv("GOOGLE_SHEET_ID", DEFAULT_SHEET_ID)
).strip()

SERVICE_ACCOUNT_JSON = os.getenv("SERVICE_ACCOUNT_JSON", "service_account.json").strip()
LICENSE_SHEET_NAME = os.getenv("LICENSE_SHEET_NAME", "LICENCIAS").strip()


class LicenseError(Exception):
    pass


class LicenseManager:
    def __init__(self, required: bool, sheet_id: str, sheet_name: str, service_account_json: str):
        self.required = required
        self.sheet_id = sheet_id
        self.sheet_name = sheet_name
        self.service_account_json = service_account_json

        self._rows_cache: Optional[List[Dict[str, Any]]] = None
        self._cache_ts = 0.0
        self.cache_ttl_sec = 30.0

        self._gspread_ok = True
        try:
            import gspread  # noqa: F401
            from google.oauth2.service_account import Credentials  # noqa: F401
        except Exception:
            self._gspread_ok = False

    def _fetch_rows(self) -> List[Dict[str, Any]]:
        if not self._gspread_ok:
            raise LicenseError("Faltan dependencias: pip install gspread google-auth")
        if not os.path.exists(self.service_account_json):
            raise LicenseError(f"No existe SERVICE_ACCOUNT_JSON: {self.service_account_json}")
        if not self.sheet_id:
            raise LicenseError("GOOGLE_SHEETS_ID vacío")

        now_ts = time.time()
        if self._rows_cache is not None and (now_ts - self._cache_ts) < self.cache_ttl_sec:
            return self._rows_cache

        try:
            import gspread
            from google.oauth2.service_account import Credentials

            scopes = [
                "https://www.googleapis.com/auth/spreadsheets.readonly",
                "https://www.googleapis.com/auth/drive.readonly",
            ]
            creds = Credentials.from_service_account_file(self.service_account_json, scopes=scopes)
            gc = gspread.authorize(creds)

            sh = gc.open_by_key(self.sheet_id)
            ws = sh.worksheet(self.sheet_name)

            rows = ws.get_all_records()
            if not rows:
                raise LicenseError("Hoja de licencias vacía")
            self._rows_cache = rows
            self._cache_ts = now_ts
            return rows
        except Exception as e:
            raise LicenseError(f"No se pudo leer Google Sheet: {e}")

    @staticmethod
    def _parse_expiry(fecha_fin: Any) -> datetime:
        # Soporta ISO y dd/mm/yyyy (tu caso)
        if fecha_fin is None:
            raise LicenseError("FECHA_FIN vacía")

        if isinstance(fecha_fin, datetime):
            return fecha_fin.replace(tzinfo=BOGOTA_TZ)

        if isinstance(fecha_fin, (int, float)):
            base = datetime(1899, 12, 30, tzinfo=BOGOTA_TZ)
            return base + timedelta(days=float(fecha_fin))

        s = str(fecha_fin).strip().replace("T", " ")
        if not s:
            raise LicenseError("FECHA_FIN vacía")

        has_time = bool(re.search(r"\d:\d", s))
        if not has_time:
            s += " 23:59:00"

        fmts = [
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M",
            "%d/%m/%Y %H:%M:%S",
            "%d/%m/%Y %H:%M",
            "%d/%m/%Y",
            "%Y-%m-%d",
        ]
        for fmt in fmts:
            try:
                dt = datetime.strptime(s, fmt)
                return dt.replace(tzinfo=BOGOTA_TZ)
            except Exception:
                continue

        try:
            dt = datetime.fromisoformat(s)
            return dt.replace(tzinfo=BOGOTA_TZ)
        except Exception:
            raise LicenseError(f"FECHA_FIN inválida: {fecha_fin}")

    def validate_and_get_email(self, iq_id: str) -> Tuple[str, str]:
        if not self.required:
            return "", "NO_LICENSE"

        if not iq_id.strip():
            raise LicenseError("LICENSE_REQUIRED=1 pero IQ_ID vacío")

        rows = self._fetch_rows()

        row = None
        for rr in rows:
            if str(rr.get("IQ_ID", "")).strip() == str(iq_id).strip():
                row = rr
                break
        if not row:
            raise LicenseError("IQ_ID no encontrado en licencias")

        estado = str(row.get("ESTADO", "")).strip().upper()
        if estado and estado != "ACTIVO":
            raise LicenseError(f"Licencia no activa (ESTADO={estado})")

        email = str(row.get("CORREO", "")).strip()
        if not email or "@" not in email:
            raise LicenseError("CORREO inválido en licencia")

        exp_dt = self._parse_expiry(row.get("FECHA_FIN"))
        now_dt = datetime.now(BOGOTA_TZ)
        if now_dt >= exp_dt:
            raise LicenseError("Licencia vencida")

        remaining = exp_dt - now_dt
        hrs = int(remaining.total_seconds() // 3600)
        mins = int((remaining.total_seconds() % 3600) // 60)
        expiry_str = f"✅ Licencia OK | Vence en: {hrs}h {mins}m | hasta {exp_dt.strftime('%Y-%m-%d %H:%M:%S %z')}"
        return email, expiry_str


# =============================================================================
# TELEGRAM (simple, opcional)
# =============================================================================
class TelegramNotifier:
    def __init__(self, enabled: bool, token: str, chat_id: str):
        self.enabled = enabled and bool(token) and bool(chat_id)
        self.token = token.strip()
        self.chat_id = chat_id.strip()
        self.last_sent_ts = 0.0
        self.min_interval_sec = 0.9

    def send(self, msg: str) -> None:
        if not self.enabled:
            return
        now_ts = time.time()
        if now_ts - self.last_sent_ts < self.min_interval_sec:
            return
        self.last_sent_ts = now_ts
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": msg,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        try:
            requests.post(url, data=payload, timeout=10)
        except Exception:
            pass


# =============================================================================
# CONFIG
# =============================================================================
@dataclass
class BotConfig:
    timeframe_sec: int = 60
    entry_window_sec: float = 2.0

    # candles
    context_candles: int = 300
    scan_candles: int = 120
    min_df_len: int = 80

    # selection
    max_pairs_default: int = 10
    scan_limit_actives: int = 50  # FIX: no escanear 200

    # strategy
    ema_fast: int = 20
    ema_slow: int = 50
    macd_fast: int = 12
    macd_slow: int = 26
    macd_signal: int = 9
    stoch_k: int = 14
    stoch_d: int = 3
    stoch_smooth: int = 3
    adx_period: int = 14
    adx_min: float = 22.0
    atr_period: int = 14

    # LSTM
    seq_len: int = 60
    horizon_h: int = 1
    prob_trade: float = 0.65
    prob_caution_low: float = 0.65
    prob_caution_high: float = 0.75

    # training
    auto_train_on_start: bool = True
    train_history_candles: int = 8000
    train_epochs: int = 8
    train_batch: int = 64
    retrain_every_new_candles: int = 500
    retrain_window_candles: int = 12000
    retrain_epochs: int = 3

    # money
    base_amount_default: float = 5.0
    caution_amount_mult: float = 0.5
    max_amount_mult: float = 3.0
    reinvest_rate: float = 0.5

    # expirations seguras IQ (evita fallos)
    exp_allowed: Tuple[int, ...] = (1, 2, 3, 5)

    # files
    models_dir: str = "models"
    logs_dir: str = "logs"
    config_pairs_auto: str = "config_pares_auto.json"

    throttle_sec: float = 0.25


CFG = BotConfig()


def ensure_dirs() -> None:
    os.makedirs(CFG.models_dir, exist_ok=True)
    os.makedirs(CFG.logs_dir, exist_ok=True)


# =============================================================================
# IQ CLIENT PRO (forma de tu bot v5)
# =============================================================================
class IQClientPro:
    def __init__(self, email: str, password: str, account_type: str):
        self.email = email
        self.password = password
        self.account_type = account_type

        self.iq = IQ_Option(self.email, self.password)
        self._lock = threading.Lock()
        self._stop = False

    def connect(self, max_tries: int = 6) -> None:
        backoff = 1.0
        for _ in range(max_tries):
            try:
                self.iq.connect()
                if self.is_connected():
                    try:
                        self.iq.change_balance(self.account_type)
                    except Exception:
                        pass
                    try:
                        self.iq.update_ACTIVES_OPCODE()
                    except Exception:
                        pass
                    try:
                        self.iq.get_all_init_v2()
                    except Exception:
                        pass
                    return
            except Exception:
                pass
            time.sleep(backoff)
            backoff = min(10.0, backoff * 1.7)
        raise RuntimeError("❌ No pude conectar a IQ Option.")

    def is_connected(self) -> bool:
        try:
            return bool(self.iq.check_connect())
        except Exception:
            return False

    def reconnect(self) -> None:
        with self._lock:
            try:
                self.iq.connect()
                if self.is_connected():
                    try:
                        self.iq.change_balance(self.account_type)
                    except Exception:
                        pass
            except Exception:
                pass

    def server_ts(self) -> int:
        try:
            return int(self.iq.get_server_timestamp())
        except Exception:
            return int(time.time())

    def start_keepalive(self) -> None:
        def _loop():
            while not self._stop:
                try:
                    if not self.is_connected():
                        self.reconnect()
                    _ = self.server_ts()
                except Exception:
                    pass
                time.sleep(15)

        threading.Thread(target=_loop, daemon=True).start()

    def stop(self) -> None:
        self._stop = True

    # ----------- PARES (FORMA CORRECTA) -----------
    def get_pairs_open(self) -> List[str]:
        """
        TOMA TU MÉTODO:
        update_ACTIVES_OPCODE + get_all_init_v2 + enabled + not suspended + name
        """
        try:
            self.iq.update_ACTIVES_OPCODE()
            init = self.iq.get_all_init_v2()
            pairs: List[str] = []

            for typ in ("turbo", "binary"):
                m = init.get(typ, {})
                act = m.get("actives", {})
                for _, d in act.items():
                    nm = d.get("name")
                    if not nm:
                        continue
                    if d.get("enabled") and (not d.get("is_suspended")):
                        p = normalize_symbol(nm)
                        if is_valid_symbol(p):
                            pairs.append(p)

            # dedupe + sort
            pairs = sorted(list(set(pairs)))
            return pairs
        except Exception:
            return []

    # ----------- VELAS (FORMA CORRECTA) -----------
    def safe_get_candles(
        self,
        pair: str,
        tf: int,
        n: int,
        endtime: int,
        tries: int = 5
    ) -> Optional[pd.DataFrame]:
        """
        Igual al v5:
        - endtime = server_ts-1 para NO tomar vela en formación
        - convierte max/min a high/low
        - retorna DF limpio open/close/high/low (+ from si existe)
        """
        sleeps = [0.15, 0.35, 0.7, 1.2, 2.0]
        for k in range(tries):
            try:
                if not self.is_connected():
                    self.reconnect()

                candles = self.iq.get_candles(pair, tf, n, endtime)
                if not candles or len(candles) < CFG.min_df_len:
                    time.sleep(sleeps[min(k, len(sleeps)-1)])
                    continue

                df = pd.DataFrame(candles)

                # normaliza nombres
                if "max" in df.columns and "high" not in df.columns:
                    df["high"] = df["max"]
                if "min" in df.columns and "low" not in df.columns:
                    df["low"] = df["min"]

                needed = {"open", "close", "high", "low"}
                if not needed.issubset(set(df.columns)):
                    time.sleep(sleeps[min(k, len(sleeps)-1)])
                    continue

                cols = ["open", "close", "high", "low"]
                if "from" in df.columns:
                    cols = ["from"] + cols

                out = df[cols].copy()
                for c in ["open", "close", "high", "low"]:
                    out[c] = out[c].astype(float)
                if "from" in out.columns:
                    out["from"] = out["from"].astype(int)

                return out.reset_index(drop=True)

            except Exception:
                self.reconnect()
                time.sleep(sleeps[min(k, len(sleeps)-1)])

        return None

    # ----------- COMPRA + RESULTADO -----------
    def safe_buy(self, amount: float, pair: str, direction: str, expiration_min: int) -> Tuple[bool, Optional[int]]:
        """
        direction: 'call'/'put'
        expiration_min: 1/2/3/5 (seguro)
        """
        for k in range(2):
            try:
                if not self.is_connected():
                    self.reconnect()

                status, oid = self.iq.buy(float(amount), pair, direction, int(expiration_min))
                if status and oid is not None:
                    return True, int(oid)
            except Exception:
                self.reconnect()
                time.sleep(0.25 * (k + 1))
        return False, None

    def wait_result(self, order_id: int, expiration_min: int) -> Tuple[str, float]:
        timeout = expiration_min * 60 + 40
        t0 = time.time()

        while time.time() - t0 < timeout:
            try:
                res = self.iq.check_win_v3(int(order_id))
                if res is None:
                    time.sleep(1.0)
                    continue
                profit = safe_float(res, 0.0)
                if profit > 0:
                    return "WIN", profit
                if profit < 0:
                    return "LOSS", profit
                if time.time() - t0 > expiration_min * 60:
                    return "DRAW", 0.0
            except Exception:
                time.sleep(1.0)

        # fallback
        try:
            if hasattr(self.iq, "get_position_details"):
                details = self.iq.get_position_details(int(order_id))  # type: ignore
                if isinstance(details, dict):
                    pf = safe_float(details.get("profit"), 0.0)
                    if pf > 0:
                        return "WIN", pf
                    if pf < 0:
                        return "LOSS", pf
        except Exception:
            pass

        return "ERROR", 0.0


# =============================================================================
# INDICATORS
# =============================================================================
def ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False).mean()


def macd_hist(close: pd.Series, fast: int, slow: int, signal: int) -> Tuple[pd.Series, pd.Series, pd.Series]:
    efast = ema(close, fast)
    eslow = ema(close, slow)
    macd_line = efast - eslow
    signal_line = ema(macd_line, signal)
    hist = macd_line - signal_line
    return macd_line, signal_line, hist


def stochastic_kd(high: pd.Series, low: pd.Series, close: pd.Series, k: int, d: int, smooth: int) -> Tuple[pd.Series, pd.Series]:
    ll = low.rolling(window=k, min_periods=k).min()
    hh = high.rolling(window=k, min_periods=k).max()
    denom = (hh - ll).replace(0, np.nan)
    raw_k = 100.0 * (close - ll) / denom
    k_smooth = raw_k.rolling(window=smooth, min_periods=smooth).mean()
    d_line = k_smooth.rolling(window=d, min_periods=d).mean()
    return k_smooth, d_line


def true_range(high: pd.Series, low: pd.Series, close: pd.Series) -> pd.Series:
    prev_close = close.shift(1)
    tr = pd.concat([(high - low).abs(), (high - prev_close).abs(), (low - prev_close).abs()], axis=1).max(axis=1)
    return tr


def atr(high: pd.Series, low: pd.Series, close: pd.Series, period: int) -> pd.Series:
    tr = true_range(high, low, close)
    return tr.rolling(window=period, min_periods=period).mean()


def adx(high: pd.Series, low: pd.Series, close: pd.Series, period: int) -> pd.Series:
    up_move = high.diff()
    down_move = -low.diff()

    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)

    tr = true_range(high, low, close)
    atr_n = tr.rolling(window=period, min_periods=period).mean()

    plus_di = 100.0 * pd.Series(plus_dm, index=high.index).rolling(period, min_periods=period).mean() / atr_n
    minus_di = 100.0 * pd.Series(minus_dm, index=high.index).rolling(period, min_periods=period).mean() / atr_n

    dx = (100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di)).replace([np.inf, -np.inf], np.nan)
    return dx.rolling(window=period, min_periods=period).mean()


def add_indicators(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    out["close"] = out["close"].astype(float)
    out["high"] = out["high"].astype(float)
    out["low"] = out["low"].astype(float)

    out["ema20"] = ema(out["close"], CFG.ema_fast)
    out["ema50"] = ema(out["close"], CFG.ema_slow)

    _, _, macd_h = macd_hist(out["close"], CFG.macd_fast, CFG.macd_slow, CFG.macd_signal)
    out["macd_hist"] = macd_h

    k_line, d_line = stochastic_kd(out["high"], out["low"], out["close"], CFG.stoch_k, CFG.stoch_d, CFG.stoch_smooth)
    out["stoch_k"] = k_line
    out["stoch_d"] = d_line

    out["adx"] = adx(out["high"], out["low"], out["close"], CFG.adx_period)
    out["atr"] = atr(out["high"], out["low"], out["close"], CFG.atr_period)
    return out


# =============================================================================
# LSTM (TensorFlow/Keras)
# =============================================================================
TF_OK = True
try:
    from tensorflow import keras  # type: ignore
except Exception:
    TF_OK = False


class MinMaxFeatureScaler:
    def __init__(self):
        self.fmin: Optional[np.ndarray] = None
        self.fmax: Optional[np.ndarray] = None
        self.eps = 1e-9

    def fit(self, X: np.ndarray) -> None:
        flat = X.reshape(-1, X.shape[-1])
        self.fmin = np.nanmin(flat, axis=0)
        self.fmax = np.nanmax(flat, axis=0)

    def transform(self, X: np.ndarray) -> np.ndarray:
        if self.fmin is None or self.fmax is None:
            raise RuntimeError("Scaler no entrenado")
        denom = (self.fmax - self.fmin) + self.eps
        return (X - self.fmin) / denom

    def to_dict(self) -> Dict[str, Any]:
        return {"fmin": self.fmin.tolist() if self.fmin is not None else None,
                "fmax": self.fmax.tolist() if self.fmax is not None else None}

    @staticmethod
    def from_dict(d: Dict[str, Any]) -> "MinMaxFeatureScaler":
        s = MinMaxFeatureScaler()
        if d.get("fmin") is not None:
            s.fmin = np.array(d["fmin"], dtype=np.float32)
        if d.get("fmax") is not None:
            s.fmax = np.array(d["fmax"], dtype=np.float32)
        return s


class LSTMModelManager:
    def __init__(self, active: str):
        self.active = active
        self.model_path = os.path.join(CFG.models_dir, f"{active}_lstm.keras")
        self.scaler_path = os.path.join(CFG.models_dir, f"{active}_scaler.json")
        self.lock = threading.Lock()

        self.model = None
        self.scaler = MinMaxFeatureScaler()
        self.loaded = False

        self.new_candles_since_train = 0
        self.retrain_running = False

    def build_model(self, n_features: int) -> Any:
        inp = keras.Input(shape=(CFG.seq_len, n_features))
        x = keras.layers.LSTM(64, return_sequences=True)(inp)
        x = keras.layers.Dropout(0.2)(x)
        x = keras.layers.LSTM(32)(x)
        x = keras.layers.Dropout(0.2)(x)
        x = keras.layers.Dense(16, activation="relu")(x)
        out = keras.layers.Dense(1, activation="sigmoid")(x)
        model = keras.Model(inp, out)
        model.compile(optimizer=keras.optimizers.Adam(learning_rate=1e-3),
                      loss="binary_crossentropy",
                      metrics=["accuracy"])
        return model

    def save(self) -> None:
        if self.model is None:
            return
        self.model.save(self.model_path)
        with open(self.scaler_path, "w", encoding="utf-8") as f:
            json.dump(self.scaler.to_dict(), f, ensure_ascii=False, indent=2)

    def load(self) -> bool:
        if not TF_OK:
            return False
        if not os.path.exists(self.model_path) or not os.path.exists(self.scaler_path):
            return False
        try:
            self.model = keras.models.load_model(self.model_path)
            with open(self.scaler_path, "r", encoding="utf-8") as f:
                self.scaler = MinMaxFeatureScaler.from_dict(json.load(f))
            self.loaded = True
            return True
        except Exception:
            return False

    def _make_dataset(self, df_ind: pd.DataFrame) -> Tuple[np.ndarray, np.ndarray]:
        feat_cols = ["close", "ema20", "ema50", "macd_hist", "stoch_k", "stoch_d"]
        d = df_ind.dropna(subset=feat_cols).reset_index(drop=True)
        if len(d) < CFG.seq_len + CFG.horizon_h + 50:
            raise RuntimeError("Dataset insuficiente para LSTM")

        feats = d[feat_cols].astype(np.float32).values
        closes = d["close"].astype(np.float32).values

        X_list: List[np.ndarray] = []
        y_list: List[float] = []
        H = CFG.horizon_h

        for i in range(CFG.seq_len - 1, len(d) - H):
            seq = feats[i - CFG.seq_len + 1:i + 1]
            c0 = closes[i]
            c1 = closes[i + H]
            if np.isnan(c0) or np.isnan(c1) or c1 == c0:
                continue
            y = 1.0 if c1 > c0 else 0.0
            X_list.append(seq)
            y_list.append(y)

        X = np.array(X_list, dtype=np.float32)
        y = np.array(y_list, dtype=np.float32).reshape(-1, 1)
        if len(X) < 500:
            raise RuntimeError("Muy pocas muestras tras limpieza")
        return X, y

    def train_from_history(self, df_ind: pd.DataFrame, epochs: int, batch: int) -> Dict[str, Any]:
        if not TF_OK:
            raise RuntimeError("TensorFlow/Keras no está instalado")

        X, y = self._make_dataset(df_ind)
        n_features = X.shape[-1]

        n = len(X)
        n_train = int(n * 0.7)
        n_val = int(n * 0.15)

        X_train, y_train = X[:n_train], y[:n_train]
        X_val, y_val = X[n_train:n_train + n_val], y[n_train:n_train + n_val]
        X_test, y_test = X[n_train + n_val:], y[n_train + n_val:]

        self.scaler = MinMaxFeatureScaler()
        self.scaler.fit(X_train)
        X_train_s = self.scaler.transform(X_train)
        X_val_s = self.scaler.transform(X_val)
        X_test_s = self.scaler.transform(X_test)

        self.model = self.build_model(n_features)
        callbacks = [keras.callbacks.EarlyStopping(monitor="val_loss", patience=2, restore_best_weights=True)]

        hist = self.model.fit(
            X_train_s, y_train,
            validation_data=(X_val_s, y_val),
            epochs=epochs,
            batch_size=batch,
            verbose=0,
            callbacks=callbacks
        )
        test = self.model.evaluate(X_test_s, y_test, verbose=0)

        self.loaded = True
        self.new_candles_since_train = 0
        self.save()

        return {
            "train_samples": int(len(X_train)),
            "val_samples": int(len(X_val)),
            "test_samples": int(len(X_test)),
            "history_last": {k: float(v[-1]) for k, v in hist.history.items()},
            "test_loss": float(test[0]),
            "test_acc": float(test[1]) if len(test) > 1 else None,
        }

    def predict_prob_up(self, df_ind: pd.DataFrame) -> float:
        if not self.loaded or self.model is None:
            raise RuntimeError("Modelo no cargado/entrenado")

        feat_cols = ["close", "ema20", "ema50", "macd_hist", "stoch_k", "stoch_d"]
        d = df_ind.dropna(subset=feat_cols)
        if len(d) < CFG.seq_len:
            raise RuntimeError("No hay suficientes velas para inferencia")

        seq = d[feat_cols].astype(np.float32).values[-CFG.seq_len:]
        X = np.expand_dims(seq, axis=0)
        Xs = self.scaler.transform(X)

        with self.lock:
            p = self.model.predict(Xs, verbose=0)
        return clamp(float(p.reshape(-1)[0]), 0.0, 1.0)

    def maybe_schedule_retrain(self, df_ind: pd.DataFrame, logger: "TradeLogger", tg: TelegramNotifier) -> None:
        if not TF_OK or not self.loaded:
            return
        if self.retrain_running:
            return
        if self.new_candles_since_train < CFG.retrain_every_new_candles:
            return

        self.retrain_running = True
        window = df_ind.tail(CFG.retrain_window_candles).copy()

        def run():
            try:
                t0 = time.time()
                m = self.train_from_history(window, epochs=CFG.retrain_epochs, batch=CFG.train_batch)
                dt = time.time() - t0
                msg = f"🧠 <b>Reentreno OK</b> | {html.escape(self.active)} | {dt:.1f}s | test_acc={m.get('test_acc')}"
                tg.send(msg)
                logger.system(msg)
            except Exception as e:
                msg = f"⚠️ <b>Reentreno falló</b> | {html.escape(self.active)} | {html.escape(str(e))}"
                tg.send(msg)
                logger.system(msg)
            finally:
                self.retrain_running = False
                self.new_candles_since_train = 0

        threading.Thread(target=run, daemon=True).start()


# =============================================================================
# STRATEGY LOGIC (HYBRID)
# =============================================================================
def crossed_up(prev_k: float, prev_d: float, k: float, d: float) -> bool:
    return (prev_k <= prev_d) and (k > d)


def crossed_down(prev_k: float, prev_d: float, k: float, d: float) -> bool:
    return (prev_k >= prev_d) and (k < d)


def technical_trigger(df_ind: pd.DataFrame) -> Tuple[str, str]:
    d = df_ind.dropna(subset=["ema20", "ema50", "macd_hist", "stoch_k", "stoch_d", "adx"])
    if len(d) < 5:
        return "NONE", "No hay indicadores suficientes"

    last = d.iloc[-1]
    prev = d.iloc[-2]

    close_v = safe_float(last["close"])
    ema20 = safe_float(last["ema20"])
    ema50 = safe_float(last["ema50"])

    macdh = safe_float(last["macd_hist"])
    macdh_prev = safe_float(prev["macd_hist"])

    k = safe_float(last["stoch_k"])
    dline = safe_float(last["stoch_d"])
    k_prev = safe_float(prev["stoch_k"])
    d_prev = safe_float(prev["stoch_d"])

    adx_v = safe_float(last["adx"])
    if adx_v < CFG.adx_min:
        return "NONE", f"ADX bajo ({adx_v:.1f} < {CFG.adx_min})"

    uptrend = (close_v > ema20) and (ema20 > ema50)
    downtrend = (close_v < ema20) and (ema20 < ema50)

    stoch_up = crossed_up(k_prev, d_prev, k, dline) and (min(k_prev, d_prev, k, dline) < 20.0)
    stoch_dn = crossed_down(k_prev, d_prev, k, dline) and (max(k_prev, d_prev, k, dline) > 80.0)

    macd_up = (macdh_prev <= 0.0 and macdh > 0.0)
    macd_dn = (macdh_prev >= 0.0 and macdh < 0.0)

    if uptrend and (stoch_up or macd_up):
        return "CALL", f"Uptrend + {'StochUp' if stoch_up else 'MACDUp'} | ADX={adx_v:.1f}"
    if downtrend and (stoch_dn or macd_dn):
        return "PUT", f"Downtrend + {'StochDn' if stoch_dn else 'MACDDn'} | ADX={adx_v:.1f}"

    return "NONE", "Sin trigger técnico"


def decide_amount(base_amount: float, prob_used: float, money_mode: str, profit_acc: float) -> float:
    amt = base_amount

    if CFG.prob_caution_low <= prob_used < CFG.prob_caution_high:
        amt = base_amount * CFG.caution_amount_mult

    if money_mode.upper() == "ESCALERA":
        extra = max(0.0, profit_acc) * CFG.reinvest_rate
        amt = base_amount + extra
        amt = min(amt, base_amount * CFG.max_amount_mult)
        if CFG.prob_caution_low <= prob_used < CFG.prob_caution_high:
            amt = max(base_amount * 0.5, amt * CFG.caution_amount_mult)

    return float(max(1.0, round(amt, 2)))


def choose_expiration(df_ind: pd.DataFrame) -> int:
    # mapa sencillo por ATR% pero a expiraciones seguras
    d = df_ind.dropna(subset=["atr", "close"])
    if len(d) < 30:
        return 1
    last = d.iloc[-1]
    atr_v = safe_float(last["atr"], 0.0)
    close_v = safe_float(last["close"], 1.0)
    atr_pct = (atr_v / close_v) * 100.0 if close_v > 0 else 0.0

    if atr_pct >= 0.20:
        return 5
    if atr_pct >= 0.12:
        return 3
    if atr_pct >= 0.08:
        return 2
    return 1


# =============================================================================
# LOGGING
# =============================================================================
class TradeLogger:
    def __init__(self):
        self.trades_path = os.path.join(CFG.logs_dir, f"trades_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv")
        self.system_path = os.path.join(CFG.logs_dir, f"system_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log")
        self._lock = threading.Lock()
        self._init_csv()

    def _init_csv(self) -> None:
        headers = [
            "ts", "pair", "direction", "expiration_min", "amount", "money_mode",
            "trigger_reason",
            "prob_up", "prob_down", "prob_used",
            "ema20", "ema50", "macd_hist", "stoch_k", "stoch_d", "adx", "atr",
            "decision", "decision_reason",
            "order_id", "result", "profit"
        ]
        with open(self.trades_path, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(headers)

    def trade(self, row: Dict[str, Any]) -> None:
        with self._lock:
            with open(self.trades_path, "a", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow([row.get(k, "") for k in [
                    "ts","pair","direction","expiration_min","amount","money_mode",
                    "trigger_reason",
                    "prob_up","prob_down","prob_used",
                    "ema20","ema50","macd_hist","stoch_k","stoch_d","adx","atr",
                    "decision","decision_reason",
                    "order_id","result","profit"
                ]])

    def system(self, msg: str) -> None:
        line = f"[{now_bogota_str()}] {msg}"
        with self._lock:
            with open(self.system_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")


# =============================================================================
# PAIRS: AUTO / SCAN / MANUAL
# =============================================================================
DEFAULT_TOP_REAL = [
    "EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD",
    "USDCHF", "EURJPY", "EURGBP", "GBPJPY", "EURCAD",
]
DEFAULT_TOP_OTC = [
    "EURUSD-OTC", "GBPUSD-OTC", "USDJPY-OTC", "AUDUSD-OTC", "USDCAD-OTC",
    "USDCHF-OTC", "EURJPY-OTC", "EURGBP-OTC", "GBPJPY-OTC", "EURCAD-OTC",
]


def ensure_auto_pairs_file() -> None:
    if os.path.exists(CFG.config_pairs_auto):
        return
    payload = {"REAL": DEFAULT_TOP_REAL, "OTC": DEFAULT_TOP_OTC}
    with open(CFG.config_pairs_auto, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


def scan_pairs_quality(iq: IQClientPro, actives: List[str]) -> List[Tuple[str, float]]:
    """
    SCAN seguro (no tumba conexión):
    - limita 50 activos
    - pide velas con endtime=server_ts-1
    - score por gaps/duplicados si existe 'from'
    """
    ranked: List[Tuple[str, float]] = []
    endt = iq.server_ts() - 1

    actives = [a for a in actives if is_valid_symbol(a)]
    actives = actives[:CFG.scan_limit_actives]

    for a in actives:
        try:
            df = iq.safe_get_candles(a, CFG.timeframe_sec, CFG.scan_candles, endt)
            if df is None or len(df) < int(CFG.scan_candles * 0.8):
                time.sleep(0.35)
                continue

            # si no hay from, score neutro
            if "from" in df.columns:
                ts = df["from"].astype(int).values
                gaps = np.diff(ts)
                ideal = CFG.timeframe_sec
                gap_pen = float(np.mean(np.abs(gaps - ideal))) if len(gaps) else 999.0
                dup_pen = float(pd.Series(ts).duplicated().sum())
                score = 100.0 - (gap_pen * 0.02) - (dup_pen * 2.0)
            else:
                score = 80.0

            ranked.append((a, score))
            time.sleep(0.45)
        except Exception:
            time.sleep(0.6)
            continue

    ranked.sort(key=lambda x: x[1], reverse=True)
    return ranked


def select_pairs_menu(iq: IQClientPro, account_type: str) -> List[str]:
    ensure_auto_pairs_file()
    all_open = iq.get_pairs_open()

    print("\nPares:")
    print("  1) AUTO (Top curado JSON)")
    print("  2) SCAN (seguro por calidad velas)")
    print("  3) MANUAL (por índices)")
    opt = input("👉 Opción [default 1]: ").strip() or "1"

    if opt == "1":
        with open(CFG.config_pairs_auto, "r", encoding="utf-8") as f:
            data = json.load(f)
        key = "OTC" if account_type.upper() == "PRACTICE" else "REAL"
        cand = [normalize_symbol(x) for x in data.get(key, [])]
        pairs = [p for p in cand if p in all_open]
        return pairs[:CFG.max_pairs_default]

    if opt == "2":
        print("🔎 Escaneando calidad de velas (seguro)...")
        ranked = scan_pairs_quality(iq, all_open)
        best = [a for a, _ in ranked[:CFG.max_pairs_default]]
        return best

    print("\nActivos abiertos:")
    for i, a in enumerate(all_open[:80], start=1):
        print(f"  {i:02d}) {a}")
    raw = input("Selecciona (ej: 1,2,5-7) [default 1-5]: ").strip() or "1-5"
    idxs: List[int] = []
    for part in raw.split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-", 1)
            for k in range(int(a), int(b) + 1):
                idxs.append(k)
        else:
            idxs.append(int(part))
    pairs = []
    for k in idxs:
        if 1 <= k <= len(all_open):
            pairs.append(all_open[k - 1])
    return pairs[:CFG.max_pairs_default]


def preflight_pairs(iq: IQClientPro, pairs: List[str]) -> List[str]:
    ok = []
    endt = iq.server_ts() - 1
    for p in pairs:
        df = iq.safe_get_candles(p, CFG.timeframe_sec, CFG.context_candles, endt)
        if df is not None and len(df) >= CFG.min_df_len:
            ok.append(p)
        else:
            pass
        time.sleep(CFG.throttle_sec)
    return ok


# =============================================================================
# TIMING inicio vela
# =============================================================================
def wait_next_candle_open(iq: IQClientPro) -> Tuple[int, float]:
    tf = CFG.timeframe_sec
    while True:
        now_ts = iq.server_ts()
        open_ts = (now_ts // tf) * tf
        sec_in = now_ts - open_ts
        if sec_in <= CFG.entry_window_sec:
            return open_ts, float(sec_in)

        next_open = ((now_ts // tf) + 1) * tf
        sleep_s = max(0.05, (next_open - now_ts) - 0.05)
        time.sleep(sleep_s)


# =============================================================================
# MAIN
# =============================================================================
def main() -> None:
    ensure_dirs()

    print("================================================================================")
    print("🤖 BOT INGENIER1987 · HYBRID LSTM M1 | PARES/VELAS estilo v5 + LSTM")
    print("================================================================================")

    # Telegram opcional
    token = os.getenv("TELEGRAM_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    tg_on = False
    if token and chat_id:
        tg_on = True
    else:
        raw = input("¿Activar Telegram? (s/n) [default n]: ").strip().lower() or "n"
        tg_on = (raw == "s")
        if tg_on:
            token = input("TELEGRAM_TOKEN: ").strip()
            chat_id = input("TELEGRAM_CHAT_ID: ").strip()
    tg = TelegramNotifier(enabled=tg_on, token=token, chat_id=chat_id)

    if not TF_OK:
        print("❌ TensorFlow/Keras no instalado. Instala: pip install tensorflow==2.15.*")
        return

    # License (bloquea correo)
    lic = LicenseManager(
        required=LICENSE_REQUIRED,
        sheet_id=GOOGLE_SHEETS_ID,
        sheet_name=LICENSE_SHEET_NAME,
        service_account_json=SERVICE_ACCOUNT_JSON,
    )

    iq_id = input("IQ_ID: ").strip()
    try:
        email, lic_msg = lic.validate_and_get_email(iq_id)
        print(lic_msg)
        print(f"✅ CORREO BLOQUEADO: {email[:2]}***{email[email.find('@'):]}")
    except Exception as e:
        print(f"❌ Licencia: {e}")
        return

    password = getpass.getpass("Password IQ Option (oculta): ").strip()
    if not password:
        print("❌ Falta password.")
        return

    print("\nCuenta:")
    print("  1) PRACTICE")
    print("  2) REAL")
    opt_acc = input("👉 Opción [default 1]: ").strip() or "1"
    account_type = "REAL" if opt_acc == "2" else "PRACTICE"

    print("\nCapital (sin martingala):")
    print("  1) FIJO")
    print("  2) ESCALERA (solo reinvierte ganancia)")
    opt_money = input("👉 Opción [default 1]: ").strip() or "1"
    money_mode = "ESCALERA" if opt_money == "2" else "FIJO"

    base_amount_in = input(f"Monto [default {CFG.base_amount_default}]: ").strip()
    base_amount = float(base_amount_in) if base_amount_in else CFG.base_amount_default

    # Connect IQ
    iq = IQClientPro(email=email, password=password, account_type=account_type)
    print("\n🔌 Conectando IQ Option...")
    iq.connect(max_tries=6)
    iq.start_keepalive()
    print(f"✅ Conectado | Cuenta: {account_type}")
    tg.send(f"✅ <b>Bot online</b> | Cuenta: {html.escape(account_type)} | {html.escape(now_bogota_str())}")

    # pairs
    pairs = select_pairs_menu(iq, account_type=account_type)
    pairs = [p for p in pairs if is_valid_symbol(p)]
    if not pairs:
        print("❌ No hay pares seleccionados.")
        return

    print("\n🧪 Preflight velas...")
    ok_pairs = preflight_pairs(iq, pairs)
    if not ok_pairs:
        print("❌ Ningún par pasó preflight.")
        return
    print(f"✅ OK ({len(ok_pairs)}): {', '.join(ok_pairs)}")
    tg.send(f"✅ <b>Pares OK</b>: {html.escape(', '.join(ok_pairs))}")

    logger = TradeLogger()

    # modelos
    models: Dict[str, LSTMModelManager] = {}
    print("\n🧠 Modelos LSTM:")
    for p in ok_pairs:
        mm = LSTMModelManager(p)
        if mm.load():
            print(f"  ✅ {p}: cargado")
        else:
            if CFG.auto_train_on_start:
                print(f"  ⏳ {p}: entrenando inicial...")
                endt = iq.server_ts() - 1
                df = iq.safe_get_candles(p, CFG.timeframe_sec, CFG.train_history_candles, endt)
                if df is None:
                    print(f"  ❌ {p}: no pude cargar velas para entrenar")
                else:
                    df_ind = add_indicators(df)
                    try:
                        m = mm.train_from_history(df_ind, epochs=CFG.train_epochs, batch=CFG.train_batch)
                        print(f"  ✅ {p}: train OK | test_acc={m.get('test_acc')}")
                    except Exception as e:
                        print(f"  ❌ {p}: train falló -> {e}")
        models[p] = mm
        time.sleep(CFG.throttle_sec)

    # stats
    profit_total = 0.0
    profit_acc_for_ladder = 0.0
    last_trade_open: Dict[str, int] = {p: -1 for p in ok_pairs}

    print("\n🚀 Loop operativo M1 (entrada 0-2s)...\n")

    while True:
        candle_open_ts, _ = wait_next_candle_open(iq)
        endt = candle_open_ts - 1  # CLAVE: velas cerradas del candle anterior

        for p in ok_pairs:
            if last_trade_open.get(p, -1) == candle_open_ts:
                continue

            mm = models[p]
            if not mm.loaded:
                continue

            df = iq.safe_get_candles(p, CFG.timeframe_sec, CFG.context_candles, endt)
            if df is None or len(df) < CFG.min_df_len:
                time.sleep(CFG.throttle_sec)
                continue

            df_ind = add_indicators(df)

            trig, trig_reason = technical_trigger(df_ind)
            if trig == "NONE":
                mm.new_candles_since_train += 1
                mm.maybe_schedule_retrain(df_ind, logger, tg)
                time.sleep(CFG.throttle_sec)
                continue

            try:
                prob_up = mm.predict_prob_up(df_ind)
            except Exception:
                time.sleep(CFG.throttle_sec)
                continue

            prob_down = 1.0 - prob_up
            prob_used = prob_up if trig == "CALL" else prob_down

            decision = "IGNORE"
            decision_reason = f"prob={prob_used:.2f} < {CFG.prob_trade}"
            if prob_used >= CFG.prob_trade:
                decision = "TRADE"
                decision_reason = f"prob={prob_used:.2f} >= {CFG.prob_trade}"

            dd = df_ind.dropna(subset=["ema20", "ema50", "macd_hist", "stoch_k", "stoch_d", "adx", "atr"])
            if len(dd) < 2:
                time.sleep(CFG.throttle_sec)
                continue
            last = dd.iloc[-1]

            exp_min = choose_expiration(df_ind)
            if exp_min not in CFG.exp_allowed:
                exp_min = 1

            amount = decide_amount(base_amount, prob_used, money_mode, profit_acc_for_ladder)

            row: Dict[str, Any] = {
                "ts": now_bogota_str(),
                "pair": p,
                "direction": trig,
                "expiration_min": exp_min,
                "amount": amount,
                "money_mode": money_mode,
                "trigger_reason": trig_reason,
                "prob_up": round(prob_up, 4),
                "prob_down": round(prob_down, 4),
                "prob_used": round(prob_used, 4),
                "ema20": round(safe_float(last["ema20"]), 6),
                "ema50": round(safe_float(last["ema50"]), 6),
                "macd_hist": round(safe_float(last["macd_hist"]), 6),
                "stoch_k": round(safe_float(last["stoch_k"]), 4),
                "stoch_d": round(safe_float(last["stoch_d"]), 4),
                "adx": round(safe_float(last["adx"]), 4),
                "atr": round(safe_float(last["atr"]), 6),
                "decision": decision,
                "decision_reason": decision_reason,
                "order_id": "",
                "result": "",
                "profit": "",
            }

            if decision != "TRADE":
                logger.trade(row)
                mm.new_candles_since_train += 1
                mm.maybe_schedule_retrain(df_ind, logger, tg)
                time.sleep(CFG.throttle_sec)
                continue

            direction_api = "call" if trig == "CALL" else "put"
            ok, oid = iq.safe_buy(amount, p, direction_api, exp_min)

            # fallback si falla por expiración/mercado:
            if (not ok) and exp_min != 1:
                ok, oid = iq.safe_buy(amount, p, direction_api, 1)
                exp_min = 1
                row["expiration_min"] = 1

            if not ok or oid is None:
                row["decision"] = "FAIL_SEND"
                row["decision_reason"] = "No se pudo enviar orden"
                logger.trade(row)
                tg.send(f"⚠️ <b>Fallo envío</b> | {html.escape(p)} | {html.escape(trig)} | prob={prob_used:.2f}")
                time.sleep(CFG.throttle_sec)
                continue

            last_trade_open[p] = candle_open_ts
            row["order_id"] = int(oid)
            logger.trade(row)

            tg.send(
                f"📌 <b>SEÑAL</b> | {html.escape(p)} | <b>{html.escape(trig)}</b> | "
                f"prob={prob_used:.2f} | exp={exp_min}m | ${amount:.2f}\n"
                f"<i>{html.escape(trig_reason)}</i>"
            )

            # esperar resultado (en hilo para no bloquear)
            def waiter(pair: str, direction_txt: str, oid_int: int, expm: int, probu: float) -> None:
                nonlocal profit_total, profit_acc_for_ladder
                res, pf = iq.wait_result(oid_int, expm)
                profit_total += pf
                profit_acc_for_ladder += max(0.0, pf)

                tg.send(
                    f"✅ <b>RESULTADO</b> | {html.escape(pair)} | {html.escape(direction_txt)} | "
                    f"{html.escape(res)} | profit={pf:.2f} | prob={probu:.2f}"
                )

            threading.Thread(target=waiter, args=(p, trig, int(oid), exp_min, prob_used), daemon=True).start()

            mm.new_candles_since_train += 1
            mm.maybe_schedule_retrain(df_ind, logger, tg)

            time.sleep(CFG.throttle_sec)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n🛑 Detenido por usuario.")
