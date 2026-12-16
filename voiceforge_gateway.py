"""Opt-in, authenticated SageWire Gateway facade for VoiceForge audio auditions.

The existing /tts/speak -> EmberVox contract remains untouched. These endpoints
are intended for the *server-side* VoiceForge application, never its browser JS.
No routes function until private credentials and an upstream are configured.
"""
import hmac
import ipaddress
import json
import math
import os
import threading
from urllib.parse import urlsplit

import requests
from flask import Response, jsonify, request

MAX_REQUEST_BYTES = 12_000
MAX_TEXT_CHARS = 2_200
MAX_AUDIO_BYTES = 30_000_000
MAX_VOICES_BYTES = 128_000
INBOUND_TOKEN_ENV = "SAGEWIRE_VOICEFORGE_CLIENT_TOKEN"
UPSTREAM_TOKEN_ENV = "SAGEWIRE_VOICEFORGE_UPSTREAM_TOKEN"
UPSTREAM_URL_ENV = "SAGEWIRE_VOICEFORGE_UPSTREAM_URL"
ENABLE_ENV = "SAGEWIRE_VOICEFORGE_ENABLED"
_generation_guard = threading.Lock()


def _error(code, message, status):
    return jsonify({"error": {"code": code, "message": message}}), status


def _valid_base_url(raw):
    try:
        p = urlsplit(raw)
        if p.scheme not in ("http", "https") or not p.hostname:
            return False
        if p.username or p.password or p.query or p.fragment or p.path not in ("", "/"):
            return False
        if p.scheme == "http":
            if os.environ.get("SAGEWIRE_VOICEFORGE_ALLOW_PRIVATE_HTTP") != "true":
                return False
            ip = ipaddress.ip_address(p.hostname)
            if not ip.is_private or ip.is_loopback or ip.is_link_local:
                return False
        return True
    except (ValueError, TypeError):
        return False


def _config():
    if os.environ.get(ENABLE_ENV) != "true":
        return None
    a = os.environ.get(INBOUND_TOKEN_ENV, "")
    b = os.environ.get(UPSTREAM_TOKEN_ENV, "")
    base = os.environ.get(UPSTREAM_URL_ENV, "").strip().rstrip("/")
    if len(a) < 32 or len(b) < 32 or hmac.compare_digest(a, b):
        return None
    if not _valid_base_url(base):
        return None
    return a, b, base


def _check_access():
    config = _config()
    if config is None:
        return None, _error("VOICEFORGE_UNAVAILABLE", "VoiceForge Gateway integration is disabled.", 503)
    auth = request.headers.get("Authorization", "")
    scheme, space, supplied = auth.partition(" ")
    if not space or scheme.lower() != "bearer" or not hmac.compare_digest(supplied.strip(), config[0]):
        return None, _error("VOICEFORGE_UNAUTHORIZED", "Service authentication required.", 401)
    return config, None


def _upstream_call(config, endpoint, payload=None):
    # Fixed destinations: callers cannot choose a URL, path, or host.
    method = "POST" if payload is not None else "GET"
    headers = {
        "X-VoiceForge-Token": config[1],
        "Accept": "audio/wav" if payload is not None else "application/json",
    }
    if payload is not None:
        headers["Content-Type"] = "application/json"
    try:
        response = requests.request(
            method,
            config[2] + endpoint,
            headers=headers,
            data=json.dumps(payload, separators=(",", ":")).encode() if payload is not None else None,
            timeout=(5, 120 if payload is not None else 10),
            stream=True,
            allow_redirects=False,
        )
        try:
            if response.status_code != 200:
                return _error("VOICEFORGE_UPSTREAM_ERROR", "VoiceForge backend could not complete the request.", 502)
            cap = MAX_AUDIO_BYTES if payload is not None else MAX_VOICES_BYTES
            parts = []
            size = 0
            for chunk in response.iter_content(chunk_size=65536):
                size += len(chunk)
                if size > cap:
                    return _error("VOICEFORGE_UPSTREAM_TOO_LARGE", "VoiceForge response exceeded its limit.", 502)
                parts.append(chunk)
            data = b"".join(parts)
            if payload is None:
                try:
                    parsed = json.loads(data)
                except (ValueError, UnicodeDecodeError):
                    return _error("VOICEFORGE_UPSTREAM_INVALID", "VoiceForge backend returned invalid data.", 502)
                if not isinstance(parsed, dict) or not isinstance(parsed.get("kokoro"), list) or not isinstance(parsed.get("piper"), list):
                    return _error("VOICEFORGE_UPSTREAM_INVALID", "VoiceForge voice inventory has an unexpected format.", 502)
                out = jsonify(parsed)
            else:
                if not (len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE"):
                    return _error("VOICEFORGE_UPSTREAM_INVALID", "VoiceForge backend did not return WAV audio.", 502)
                out = Response(data, status=200, mimetype="audio/wav")
            out.headers["Cache-Control"] = "no-store"
            out.headers["X-Content-Type-Options"] = "nosniff"
            out.headers["Access-Control-Allow-Origin"] = "https://voice.sagewire.dev"
            return out
        finally:
            response.close()
    except requests.Timeout:
        return _error("VOICEFORGE_UPSTREAM_TIMEOUT", "VoiceForge backend timed out.", 504)
    except requests.RequestException:
        return _error("VOICEFORGE_UPSTREAM_UNREACHABLE", "VoiceForge backend is unavailable.", 502)


def _parse_generate():
    if request.content_length is None or request.content_length > MAX_REQUEST_BYTES or request.content_length <= 0:
        return None, _error("VOICEFORGE_BAD_SIZE", "Invalid audition request size.", 413)
    if request.mimetype != "application/json":
        return None, _error("VOICEFORGE_BAD_CONTENT_TYPE", "Expected JSON.", 415)
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or set(body) - {"engine", "voice", "speed", "text"}:
        return None, _error("VOICEFORGE_INVALID_REQUEST", "Invalid audition parameters.", 400)
    text = body.get("text")
    voice = body.get("voice")
    engine = body.get("engine")
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT_CHARS:
        return None, _error("VOICEFORGE_INVALID_REQUEST", "Audition text must be 1–2200 characters.", 422)
    if engine not in ("kokoro", "piper") or not isinstance(voice, str) or not (1 <= len(voice) <= 80) or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for c in voice):
        return None, _error("VOICEFORGE_INVALID_REQUEST", "Engine or voice is invalid.", 422)
    speed = body.get("speed", 1.0)
    if isinstance(speed, bool):
        return None, _error("VOICEFORGE_INVALID_REQUEST", "Speed is invalid.", 422)
    try:
        speed = float(speed)
    except (ValueError, TypeError, OverflowError):
        return None, _error("VOICEFORGE_INVALID_REQUEST", "Speed is invalid.", 422)
    if not math.isfinite(speed) or not 0.6 <= speed <= 1.5:
        return None, _error("VOICEFORGE_INVALID_REQUEST", "Speed must be between 0.6 and 1.5.", 422)
    return {"engine": engine, "voice": voice, "speed": speed, "text": text}, None


def register_routes(app):
    @app.route("/voiceforge/api/v1/voices", methods=["GET"])
    def voiceforge_gateway_voices():
        config, error = _check_access()
        if error is not None:
            return error
        return _upstream_call(config, "/api/voices")

    @app.route("/voiceforge/api/v1/generate", methods=["POST"])
    def voiceforge_gateway_generate():
        config, error = _check_access()
        if error is not None:
            return error
        payload, error = _parse_generate()
        if error is not None:
            return error
        # Per worker only; upstream/global rate limits must be enforced separately.
        if not _generation_guard.acquire(blocking=False):
            return _error("VOICEFORGE_BUSY", "A generation is already in progress.", 429)
        try:
            return _upstream_call(config, "/api/generate", payload)
        finally:
            _generation_guard.release()
