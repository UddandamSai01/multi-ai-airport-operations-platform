import time
import httpx

from datetime import datetime, timezone
from threading import Lock

from app.tools.airport_lookup import lookup_airport


# --------------------------------------------------
# 1. CONFIGURATION
# --------------------------------------------------

CACHE_TTL_SECONDS = 300
RATE_LIMIT_COOLDOWN_SECONDS = 60
MAX_RETRIES = 2
REQUEST_TIMEOUT = 15.0

_weather_cache = {}
_cache_lock = Lock()
_provider_request_lock = Lock()

_open_meteo_cooldown_until = 0.0


# --------------------------------------------------
# 2. COMMON WEATHER RESPONSE FORMAT
# --------------------------------------------------

def _build_weather_response(code, airport, current, source):

    return {
        "success": True,
        "airport_code": code,
        "airport_name": airport["name"],
        "latitude": airport["latitude"],
        "longitude": airport["longitude"],
        "observation_time": current.get("time"),
        "retrieved_at": datetime.now(
            timezone.utc
        ).isoformat(),
        "temperature_c": current.get("temperature_c"),
        "humidity_percent": current.get("humidity_percent"),
        "precipitation_mm": current.get("precipitation_mm"),
        "rain_mm": current.get("rain_mm"),
        "weather_code": current.get("weather_code"),
        "cloud_cover_percent": current.get("cloud_cover_percent"),
        "wind_speed_kmh": current.get("wind_speed_kmh"),
        "wind_gusts_kmh": current.get("wind_gusts_kmh"),
        "visibility_m": current.get("visibility_m"),
        "source": source,
    }


# --------------------------------------------------
# 3. OPEN-METEO ONLY PROVIDER
# --------------------------------------------------

def _fetch_from_open_meteo(code, airport):
    # Serialize provider requests and recheck cooldown after waiting.
    with _provider_request_lock:
        with _cache_lock:
            if time.monotonic() < _open_meteo_cooldown_until:
                return None

        return _request_open_meteo(code, airport)


def _request_open_meteo(code, airport):

    global _open_meteo_cooldown_until

    url = "https://api.open-meteo.com/v1/forecast"

    params = {
        "latitude": airport["latitude"],
        "longitude": airport["longitude"],
        "current": (
            "temperature_2m,"
            "relative_humidity_2m,"
            "precipitation,"
            "rain,"
            "weather_code,"
            "cloud_cover,"
            "wind_speed_10m,"
            "wind_gusts_10m,"
            "visibility"
        ),
        "timezone": "UTC",
        "forecast_days": 1,
    }

    retry_status_codes = {500, 502, 503, 504}

    for attempt in range(MAX_RETRIES):

        try:
            with httpx.Client(timeout=REQUEST_TIMEOUT) as client:

                response = client.get(url, params=params)

                # HTTP 429: stop immediately and activate cooldown.
                if response.status_code == 429:
                    with _cache_lock:
                        _open_meteo_cooldown_until = (
                            time.monotonic()
                            + RATE_LIMIT_COOLDOWN_SECONDS
                        )
                    return None

                # Retry temporary server errors only.
                if response.status_code in retry_status_codes:
                    if attempt < MAX_RETRIES - 1:
                        time.sleep(2 ** attempt)
                        continue
                    return None

                response.raise_for_status()
                payload = response.json()

            current = payload.get("current")

            if not isinstance(current, dict):
                return None

            weather = {
                "time": current.get("time"),
                "temperature_c": current.get("temperature_2m"),
                "humidity_percent": current.get(
                    "relative_humidity_2m"
                ),
                "precipitation_mm": current.get("precipitation"),
                "rain_mm": current.get("rain"),
                "weather_code": current.get("weather_code"),
                "cloud_cover_percent": current.get("cloud_cover"),
                "wind_speed_kmh": current.get("wind_speed_10m"),
                "wind_gusts_kmh": current.get("wind_gusts_10m"),
                "visibility_m": current.get("visibility"),
            }

            return _build_weather_response(
                code, airport, weather, "Open-Meteo"
            )

        except (httpx.HTTPError, ValueError, TypeError, KeyError):

            if attempt < MAX_RETRIES - 1:
                time.sleep(2 ** attempt)

    return None


# --------------------------------------------------
# 4. MAIN WEATHER DATA TOOL
# --------------------------------------------------

def get_weather_data(airport_code: str) -> dict:

    airport = lookup_airport(airport_code)

    if not airport["success"]:
        return {
            "success": False,
            "reason": airport["reason"],
        }

    code = airport["airport_code"]

    # Check existing cache.
    with _cache_lock:
        cached_entry = _weather_cache.get(code)

    if cached_entry is not None:

        age = time.monotonic() - cached_entry["cached_at"]

        if age < CACHE_TTL_SECONDS:
            return {
                **cached_entry["data"],
                "cached": True,
                "stale": False,
            }

    # Open-Meteo is the only provider.
    result = _fetch_from_open_meteo(code, airport)

    # Store successful Open-Meteo response.
    if result is not None:

        with _cache_lock:
            _weather_cache[code] = {
                "data": result,
                "cached_at": time.monotonic(),
            }

        return {
            **result,
            "cached": False,
            "stale": False,
        }

    # Use previously retrieved data if available.
    if cached_entry is not None:

        return {
            **cached_entry["data"],
            "success": True,
            "cached": True,
            "stale": True,
            "warning": (
                "Open-Meteo is unavailable or temporarily "
                "rate-limited. Showing previously retrieved "
                "weather data. This information may be outdated."
            ),
        }

    # No provider response or cached data is available.
    return {
        "success": False,
        "airport_code": code,
        "reason": (
            "Weather data is currently unavailable from Open-Meteo."
        ),
        "cached": False,
        "stale": False,
    }
