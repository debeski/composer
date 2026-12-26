"""The operations Composer ships: weather, and the Google and Apple sign-in exchange. Data only, in the shape of a declared operation."""

from __future__ import annotations

from typing import Any, Dict, List

#: The weather operations; ``tests/fixtures/relay_weather_ops.json`` is the same list.
WEATHER_OPERATIONS: List[Dict[str, Any]] = [
    {
        "name": "weather.geocode",
        "url": "https://api.openweathermap.org/geo/1.0/direct",
        "params": {
            "q": {
                "type": "string",
                "max": 120,
                "pattern": "^.{2,120}$"
            },
            "limit": {
                "type": "integer",
                "min": 1,
                "max": 10,
                "required": False
            }
        },
        "auth": {
            "placement": "query",
            "name": "appid"
        },
        "response": {
            "type": "json",
            "fields": [
                "[].name",
                "[].state",
                "[].country",
                "[].lat",
                "[].lon"
            ],
            "max_bytes": 131072
        },
        "timeout": 4,
        "rate": {
            "per_minute": 30
        }
    },
    {
        "name": "weather.current",
        "url": "https://api.openweathermap.org/data/2.5/weather",
        "params": {
            "lat": {
                "type": "number",
                "min": -90,
                "max": 90
            },
            "lon": {
                "type": "number",
                "min": -180,
                "max": 180
            },
            "units": {
                "type": "string",
                "max": 8,
                "pattern": "^(metric|imperial|standard)$",
                "required": False
            },
            "lang": {
                "type": "string",
                "max": 8,
                "pattern": "^[a-z]{2}([_-][a-zA-Z]{2,4})?$",
                "required": False
            }
        },
        "auth": {
            "placement": "query",
            "name": "appid"
        },
        "response": {
            "type": "json",
            "fields": [
                "main.temp",
                "main.feels_like",
                "dt",
                "weather.0.id",
                "weather.0.icon",
                "weather.0.description"
            ],
            "max_bytes": 131072
        },
        "timeout": 4,
        "rate": {
            "per_minute": 60
        }
    }
]

_SIGNIN_TOKEN_PARAMS: Dict[str, Any] = {
    "grant_type": {"type": "string", "in": "form", "max": 32, "pattern": "^authorization_code$"},
    "code": {"type": "string", "in": "form", "max": 256, "pattern": "^[A-Za-z0-9._~/+=-]{8,256}$"},
    # PKCE: Google takes it; Apple documents none, so it is optional.
    "code_verifier": {"type": "string", "in": "form", "max": 128, "pattern": "^[A-Za-z0-9._~-]{43,128}$", "required": False},
    "redirect_uri": {
        "type": "string", "in": "form", "max": 256,
        "pattern": "^(https://[a-z0-9.-]+(:[0-9]{1,5})?|http://(localhost|127\\.0\\.0\\.1)(:[0-9]{1,5})?)/[A-Za-z0-9._~/%-]*$",
    },
    "client_id": {"type": "string", "in": "form", "max": 200, "pattern": "^[A-Za-z0-9._-]{1,200}$"},
}
_SIGNIN_KEYS_FIELDS = ["keys.[].kid", "keys.[].kty", "keys.[].alg", "keys.[].use", "keys.[].n", "keys.[].e"]


def _signin_operations(provider: str, token_url: str, keys_url: str) -> List[Dict[str, Any]]:
    return [
        {
            "name": f"signin.{provider}.token",
            "method": "POST",
            "url": token_url,
            "params": _SIGNIN_TOKEN_PARAMS,
            "auth": {"placement": "form", "name": "client_secret"},
            "headers": {"Accept": "application/json"},
            "response": {"type": "json", "fields": ["id_token"], "field_max": 8192, "max_bytes": 65536},
            "timeout": 10,
            "rate": {"per_minute": 120},
        },
        {
            "name": f"signin.{provider}.keys",
            "url": keys_url,
            "headers": {"Accept": "application/json"},
            "response": {"type": "json", "fields": _SIGNIN_KEYS_FIELDS, "max_bytes": 65536},
            "timeout": 10,
            "rate": {"per_minute": 30},
        },
    ]


#: Google and Apple sign-in for DjangoLux public users: the authorization-code
#: exchange (the client secret sealed, sent as the ``client_secret`` form field;
#: only ``id_token`` comes back) and the provider's signing keys.
#: ``tests/fixtures/relay_signin_ops.json`` is the same list.
SIGNIN_OPERATIONS: List[Dict[str, Any]] = [
    *_signin_operations("google", "https://oauth2.googleapis.com/token", "https://www.googleapis.com/oauth2/v3/certs"),
    *_signin_operations("apple", "https://appleid.apple.com/auth/token", "https://appleid.apple.com/auth/keys"),
]

#: Operations Composer itself ships. Same shape as a declared operation and
#: parsed by the same code; they are trusted by being part of this release, so
#: no lock is needed.
BUILTIN_OPERATIONS: List[Dict[str, Any]] = [*WEATHER_OPERATIONS, *SIGNIN_OPERATIONS]
