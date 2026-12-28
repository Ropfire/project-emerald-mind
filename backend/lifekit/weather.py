"""Unified WeatherService (Open-Meteo 168h + AQI/UV + SQLite cache + wttr/HA fallback + clothing)."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Union
from urllib.parse import quote

import aiosqlite
import httpx

from backend.api.maica import OFFLINE_CITIES_COORDINATES
from backend.storage.sqlite_manager import SQLiteConnectionManager
from backend.tools.weather_and_date import WEATHER_CODES_RU

logger = logging.getLogger("monika.lifekit.weather")


def build_clothing_advice(
    *,
    feels_like_c: Optional[float],
    wind_kmh: Optional[float] = None,
    precip_prob: Optional[float] = None,
    weather_code: int = 0,
    cold_sensitivity: str = "normal",
) -> Dict[str, Any]:
    """Build layered clothing & umbrella advice tailored to player's cold sensitivity."""
    temp = 10.0 if feels_like_c is None else float(feels_like_c)
    sens = (cold_sensitivity or "normal").strip().lower()
    shift = -3.0 if sens == "cold" else (3.0 if sens == "warm" else 0.0)
    adj = temp + shift

    if adj <= -15:
        outfit = "тёплый пуховик или зимняя куртка, термобельё, шарф, шапка и тёплые перчатки"
    elif adj <= -3:
        outfit = "зимняя куртка, свитер, шапка и перчатки"
    elif adj <= 6:
        outfit = "тёплое пальто или демисезонная куртка, кофта и закрытая обувь"
    elif adj <= 14:
        outfit = "лёгкая куртка, ветровка или плотная толстовка"
    elif adj <= 21:
        outfit = "лонгслив, худи или лёгкая рубашка"
    else:
        outfit = "футболка и лёгкая дышащая одежда"

    need_umbrella = bool(
        (precip_prob is not None and precip_prob >= 45)
        or weather_code in (51, 53, 55, 61, 63, 65, 80, 81, 82, 95, 96, 99)
    )
    notes: List[str] = []
    if need_umbrella:
        notes.append("захвати зонт или дождевик")
    if wind_kmh is not None and wind_kmh >= 25:
        notes.append("ветрено, пригодится непродуваемый слой")
    if temp <= 1 and weather_code in (48, 51, 61, 63, 71, 73):
        notes.append("осторожнее — возможен гололёд")

    return {
        "outfit": outfit,
        "need_umbrella": need_umbrella,
        "notes": notes,
        "cold_sensitivity": sens,
    }


class WeatherService:
    """Shared weather/AQI/UV service for LifeKit, Proactive v2, Telegram, and Alice."""

    def __init__(
        self,
        db_path: Union[str, Path],
        *,
        http_client: Optional[httpx.AsyncClient] = None,
        smarthome_provider: Optional[Callable[[], Any]] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db_path = str(Path(db_path).resolve().absolute())
        self._external_client = http_client
        self._smarthome_provider = smarthome_provider
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._manager: Optional[SQLiteConnectionManager] = None
        self._db: Optional[aiosqlite.Connection] = None
        self._init_lock = asyncio.Lock()

    async def initialize(self) -> None:
        async with self._init_lock:
            if self._db is not None:
                return
            mgr = SQLiteConnectionManager.for_path(self.db_path)
            conn = await mgr.acquire()
            self._manager = mgr
            self._db = conn
            async with mgr.write_transaction() as tx:
                await tx.execute(
                    """
                    CREATE TABLE IF NOT EXISTS lifekit_cache (
                        cache_key TEXT PRIMARY KEY,
                        payload_json TEXT NOT NULL,
                        fetched_at TEXT NOT NULL,
                        ttl_seconds INTEGER NOT NULL
                    )
                    """
                )

    async def close(self) -> None:
        if self._manager is not None:
            await self._manager.release()
            self._manager = None
            self._db = None

    async def _ensure_init(self) -> None:
        if self._db is None:
            await self.initialize()

    async def _cache_get(self, key: str, *, allow_stale: bool = False) -> Optional[Dict[str, Any]]:
        await self._ensure_init()
        assert self._db is not None
        cur = await self._db.execute(
            "SELECT payload_json, fetched_at, ttl_seconds FROM lifekit_cache WHERE cache_key = ?",
            (key,),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        try:
            fetched = datetime.fromisoformat(row[1].replace("Z", "+00:00"))
            if fetched.tzinfo is None:
                fetched = fetched.replace(tzinfo=timezone.utc)
            ttl = int(row[2] or 1800)
            age = (self._now_fn() - fetched).total_seconds()
            if not allow_stale and age > ttl:
                return None
            data = json.loads(row[0])
            if isinstance(data, dict):
                data["_cached_at"] = row[1]
                data["_stale"] = age > ttl
            return data
        except Exception:
            return None

    async def _cache_set(self, key: str, payload: Dict[str, Any], ttl_seconds: int) -> None:
        await self._ensure_init()
        assert self._manager is not None
        async with self._manager.write_transaction() as tx:
            await tx.execute(
                """
                INSERT INTO lifekit_cache (cache_key, payload_json, fetched_at, ttl_seconds)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    fetched_at = excluded.fetched_at,
                    ttl_seconds = excluded.ttl_seconds
                """,
                (key, json.dumps(payload, ensure_ascii=False), self._now_fn().isoformat(), int(ttl_seconds)),
            )

    def _resolve_coords(self, city: str) -> Optional[Dict[str, Any]]:
        key = (city or "").split(",")[0].strip().lower()
        if key in OFFLINE_CITIES_COORDINATES:
            return dict(OFFLINE_CITIES_COORDINATES[key])
        return None

    async def _http_get_json(self, url: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if self._external_client is not None:
            resp = await self._external_client.get(url, params=params, timeout=7.0)
            resp.raise_for_status()
            return resp.json()
        async with httpx.AsyncClient(timeout=7.0) as client:
            resp = await client.get(url, params=params)
            resp.raise_for_status()
            return resp.json()

    async def get_forecast_168h(
        self,
        city: str,
        *,
        cold_sensitivity: str = "normal",
        leave_hour: int = 8,
        return_hour: int = 18,
    ) -> Dict[str, Any]:
        """Fetch 168h Open-Meteo forecast + AQI/UV with cache & wttr/HA offline fallback."""
        clean_city = (city or "Москва").strip()
        cache_key = f"weather168:{clean_city.lower()}"
        cached = await self._cache_get(cache_key, allow_stale=False)
        if cached is not None:
            cached["clothing"] = build_clothing_advice(
                feels_like_c=cached.get("feels_like_c"),
                wind_kmh=cached.get("wind_kmh"),
                precip_prob=cached.get("precip_prob"),
                weather_code=int(cached.get("weather_code") or 0),
                cold_sensitivity=cold_sensitivity,
            )
            return cached

        geo = self._resolve_coords(clean_city)
        if geo is None:
            try:
                gdata = await self._http_get_json(
                    "https://geocoding-api.open-meteo.com/v1/search",
                    {"name": clean_city, "count": 1, "language": "ru", "format": "json"},
                )
                r0 = (gdata.get("results") or [None])[0]
                if r0:
                    geo = {
                        "latitude": float(r0["latitude"]),
                        "longitude": float(r0["longitude"]),
                        "name": r0.get("name") or clean_city,
                        "timezone": r0.get("timezone", "auto"),
                    }
            except Exception:
                geo = None

        if geo is not None:
            try:
                fc = await self._http_get_json(
                    "https://api.open-meteo.com/v1/forecast",
                    {
                        "latitude": geo["latitude"],
                        "longitude": geo["longitude"],
                        "current": "temperature_2m,apparent_temperature,weather_code,wind_speed_10m",
                        "hourly": "temperature_2m,apparent_temperature,precipitation_probability,weather_code,wind_speed_10m",
                        "daily": "sunrise,sunset,uv_index_max,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
                        "forecast_days": 7,
                        "timezone": geo.get("timezone") or "auto",
                    },
                )
                aq = {}
                try:
                    aq = await self._http_get_json(
                        "https://air-quality-api.open-meteo.com/v1/air-quality",
                        {
                            "latitude": geo["latitude"],
                            "longitude": geo["longitude"],
                            "current": "european_aqi,us_aqi,pm2_5,pm10,uv_index",
                        },
                    )
                except Exception:
                    aq = {}

                cur = fc.get("current") or {}
                daily = fc.get("daily") or {}
                hourly = fc.get("hourly") or {}
                aq_cur = aq.get("current") or {}

                eu_aqi = aq_cur.get("european_aqi")
                pm25 = aq_cur.get("pm2_5")
                uv = aq_cur.get("uv_index")
                if uv is None and isinstance(daily.get("uv_index_max"), list) and daily["uv_index_max"]:
                    uv = daily["uv_index_max"][0]

                alert_worthy = bool(
                    (eu_aqi is not None and float(eu_aqi) >= 60)
                    or (pm25 is not None and float(pm25) >= 35)
                    or (uv is not None and float(uv) >= 6)
                )

                code = int(cur.get("weather_code", 0) or 0)
                precip_probs = hourly.get("precipitation_probability") or []
                h_temps = hourly.get("temperature_2m") or []
                h_times = hourly.get("time") or []

                commute = self._extract_commute_windows(h_times, h_temps, precip_probs, leave_hour, return_hour)
                result = {
                    "city": geo.get("name") or clean_city,
                    "source": "open-meteo",
                    "temperature_c": cur.get("temperature_2m"),
                    "feels_like_c": cur.get("apparent_temperature"),
                    "wind_kmh": cur.get("wind_speed_10m"),
                    "weather_code": code,
                    "condition": WEATHER_CODES_RU.get(code, "переменная облачность"),
                    "precip_prob": precip_probs[0] if precip_probs else 0,
                    "sunrise_iso": (daily.get("sunrise") or [None])[0],
                    "sunset_iso": (daily.get("sunset") or [None])[0],
                    "aqi": {"european_aqi": eu_aqi, "us_aqi": aq_cur.get("us_aqi"), "pm2_5": pm25, "pm10": aq_cur.get("pm10")},
                    "uv_index": uv,
                    "alert_worthy": alert_worthy,
                    "commute_windows": commute,
                    "daily": daily,
                    "clothing": build_clothing_advice(
                        feels_like_c=cur.get("apparent_temperature"),
                        wind_kmh=cur.get("wind_speed_10m"),
                        precip_prob=precip_probs[0] if precip_probs else 0,
                        weather_code=code,
                        cold_sensitivity=cold_sensitivity,
                    ),
                }
                await self._cache_set(cache_key, result, ttl_seconds=1800)
                return result
            except Exception as exc:
                logger.info("Open-Meteo unavailable for %s: %s", clean_city, exc)

        # Fallback 1: wttr.in
        try:
            wt = await self._http_get_json(f"https://wttr.in/{quote(clean_city, safe='')}", {"format": "j1"})
            cc = (wt.get("current_condition") or [{}])[0]
            temp_c = float(cc.get("temp_C", 0))
            feels_c = float(cc.get("FeelsLikeC", temp_c))
            res = {
                "city": clean_city,
                "source": "wttr.in",
                "temperature_c": temp_c,
                "feels_like_c": feels_c,
                "wind_kmh": float(cc.get("windspeedKmph", 0)),
                "weather_code": 0,
                "condition": (cc.get("weatherDesc") or [{}])[0].get("value", "ясно"),
                "aqi": {},
                "uv_index": float(cc.get("uvIndex", 0) or 0),
                "alert_worthy": False,
                "clothing": build_clothing_advice(feels_like_c=feels_c, cold_sensitivity=cold_sensitivity),
            }
            await self._cache_set(cache_key, res, ttl_seconds=1800)
            return res
        except Exception:
            pass

        # Fallback 2: Home Assistant weather.* entity (local smart-home sensor)
        if self._smarthome_provider is not None:
            try:
                sh = self._smarthome_provider()
                if sh is not None and hasattr(sh, "list_devices"):
                    weather_devs = sh.list_devices(domain="weather") or []
                    if weather_devs:
                        eid = str(weather_devs[0].get("entity_id") or "")
                        state_obj = await sh.get_state(eid) if (eid and hasattr(sh, "get_state")) else {}
                        attrs = (state_obj or {}).get("attributes") or {}
                        raw_temp = attrs.get("temperature")
                        temp_c = float(raw_temp) if raw_temp is not None else None
                        feels_c = float(attrs.get("apparent_temperature", temp_c)) if temp_c is not None else None
                        wind = attrs.get("wind_speed")
                        wind_kmh = float(wind) if wind is not None else None
                        cond = str((state_obj or {}).get("state") or weather_devs[0].get("state") or "переменная облачность")
                        ha_res = {
                            "city": clean_city,
                            "source": "home_assistant",
                            "entity_id": eid,
                            "temperature_c": temp_c,
                            "feels_like_c": feels_c,
                            "wind_kmh": wind_kmh,
                            "weather_code": 0,
                            "condition": cond,
                            "aqi": {},
                            "uv_index": attrs.get("uv_index"),
                            "alert_worthy": False,
                            "clothing": build_clothing_advice(
                                feels_like_c=feels_c,
                                wind_kmh=wind_kmh,
                                cold_sensitivity=cold_sensitivity,
                            ),
                        }
                        await self._cache_set(cache_key, ha_res, ttl_seconds=900)
                        return ha_res
            except Exception as exc:
                logger.debug("Home Assistant weather fallback skipped: %s", exc)

        # Fallback 3: stale SQLite cache
        stale = await self._cache_get(cache_key, allow_stale=True)
        if stale is not None:
            stale["source"] = "offline_cache"
            return stale

        return {
            "city": clean_city,
            "source": "unavailable",
            "error": "Погода временно недоступна офлайн",
            "aqi": {},
            "alert_worthy": False,
        }

    def _extract_commute_windows(
        self,
        times: List[str],
        temps: List[Any],
        precip_probs: List[Any],
        leave_hour: int,
        return_hour: int,
    ) -> Dict[str, Any]:
        leave_str = f"T{max(0, min(23, int(leave_hour))):02d}:00"
        ret_str = f"T{max(0, min(23, int(return_hour))):02d}:00"
        out: Dict[str, Any] = {}
        for idx, t in enumerate(times[:24]):
            if leave_str in str(t):
                out["leave"] = {
                    "time": t,
                    "temp_c": temps[idx] if idx < len(temps) else None,
                    "precip_prob": precip_probs[idx] if idx < len(precip_probs) else None,
                }
            if ret_str in str(t):
                out["return"] = {
                    "time": t,
                    "temp_c": temps[idx] if idx < len(temps) else None,
                    "precip_prob": precip_probs[idx] if idx < len(precip_probs) else None,
                }
        return out
