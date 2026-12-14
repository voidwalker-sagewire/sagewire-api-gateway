"""VoiceForge Gateway contract tests. Tests do not call live voice services."""
import json
import pytest
import requests
import server
import voiceforge_gateway as vf

CLIENT = "client-token-for-tests-not-a-secret-0123456789"
UPSTREAM = "upstream-token-for-tests-not-a-secret-01234567"
UPSTREAM_URL = "https://private-voiceforge.example.test"
AUTH = {"Authorization": f"Bearer {CLIENT}"}

class FakeUpstream:
    def __init__(self, body, status=200):
        self.status_code = status
        self.body = body
        self.closed = False
    def iter_content(self, chunk_size):
        yield self.body
    def close(self):
        self.closed = True

@pytest.fixture
def client(monkeypatch):
    for key in [vf.ENABLE_ENV, vf.INBOUND_TOKEN_ENV, vf.UPSTREAM_TOKEN_ENV, vf.UPSTREAM_URL_ENV,
                "SAGEWIRE_VOICEFORGE_ALLOW_PRIVATE_HTTP"]:
        monkeypatch.delenv(key, raising=False)
    server.app.config.update(TESTING=True)
    return server.app.test_client()

def configure(monkeypatch):
    monkeypatch.setenv(vf.ENABLE_ENV, "true")
    monkeypatch.setenv(vf.INBOUND_TOKEN_ENV, CLIENT)
    monkeypatch.setenv(vf.UPSTREAM_TOKEN_ENV, UPSTREAM)
    monkeypatch.setenv(vf.UPSTREAM_URL_ENV, UPSTREAM_URL)

def test_disabled_route_fails_closed(client):
    r = client.get("/voiceforge/api/v1/voices")
    assert r.status_code == 503
    assert r.json["error"]["code"] == "VOICEFORGE_UNAVAILABLE"
    assert client.get("/health").status_code == 200

def test_inbound_service_auth_is_mandatory(client, monkeypatch):
    configure(monkeypatch)
    assert client.get("/voiceforge/api/v1/voices").status_code == 401
    assert client.get("/voiceforge/api/v1/voices", headers={"Authorization": "Bearer wrong"}).status_code == 401

def test_credentials_must_be_distinct(client, monkeypatch):
    configure(monkeypatch)
    monkeypatch.setenv(vf.UPSTREAM_TOKEN_ENV, CLIENT)
    assert client.get("/voiceforge/api/v1/voices", headers=AUTH).status_code == 503

def test_plain_http_requires_explicit_private_network(client, monkeypatch):
    configure(monkeypatch)
    monkeypatch.setenv(vf.UPSTREAM_URL_ENV, "http://api.example.test:8767")
    monkeypatch.setenv("SAGEWIRE_VOICEFORGE_ALLOW_PRIVATE_HTTP", "true")
    assert client.get("/voiceforge/api/v1/voices", headers=AUTH).status_code == 503
    monkeypatch.setenv(vf.UPSTREAM_URL_ENV, "http://127.0.0.1:8767")
    assert client.get("/voiceforge/api/v1/voices", headers=AUTH).status_code == 503
    monkeypatch.setenv(vf.UPSTREAM_URL_ENV, "http://10.0.1.10:8767")
    assert vf._config() is not None

def test_voice_inventory_is_authenticated_and_does_not_forward_client_token(client, monkeypatch):
    configure(monkeypatch)
    calls = []
    fake = FakeUpstream(json.dumps({"kokoro": [{"id": "am_onyx"}], "piper": [{"id": "en_US-joe-medium"}]}).encode())
    def request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        return fake
    monkeypatch.setattr(vf.requests, "request", request)
    r = client.get("/voiceforge/api/v1/voices", headers=AUTH)
    assert r.status_code == 200
    assert r.json["piper"][0]["id"] == "en_US-joe-medium"
    assert r.headers["Cache-Control"] == "no-store"
    assert calls[0][1] == UPSTREAM_URL + "/api/voices"
    assert calls[0][2]["headers"]["X-VoiceForge-Token"] == UPSTREAM
    assert "Authorization" not in calls[0][2]["headers"]
    assert calls[0][2]["allow_redirects"] is False
    assert fake.closed

def test_generation_rejects_bad_request(client, monkeypatch):
    configure(monkeypatch)
    url = "/voiceforge/api/v1/generate"
    assert client.post(url, headers=AUTH, data="bad", content_type="text/plain").status_code == 415
    assert client.post(url, headers=AUTH, json={"engine":"piper","text":"hi","voice":"en_US-joe-medium","url":"http://bad"}).status_code == 400
    assert client.post(url, headers=AUTH, json={"engine":"piper","text":"hi","voice":"en_US-joe-medium","speed":100}).status_code == 422
    assert client.post(url, headers=AUTH, json={"engine":"piper","text":"hi","voice":"../../secret"}).status_code == 422

def test_generation_returns_wav_and_preserves_legacy_tts(client, monkeypatch):
    configure(monkeypatch)
    sample = b"RIFF\x04\x00\x00\x00WAVE"
    calls = []
    def request(method, url, **kwargs):
        calls.append((method,url,kwargs))
        return FakeUpstream(sample)
    monkeypatch.setattr(vf.requests, "request", request)
    r = client.post("/voiceforge/api/v1/generate", json={"engine":"kokoro", "voice":"am_onyx", "speed":1.05, "text":"Testing."}, headers=AUTH)
    assert r.status_code == 200
    assert r.mimetype == "audio/wav"
    assert r.data == sample
    assert calls[0][1] == UPSTREAM_URL + "/api/generate"
    assert calls[0][2]["allow_redirects"] is False
    assert json.loads(calls[0][2]["data"])["voice"] == "am_onyx"
    assert "Authorization" not in calls[0][2]["headers"]
    assert "tts" in server.SERVICES
    assert "/tts/speak" in [rule.rule for rule in server.app.url_map.iter_rules()]

def test_invalid_or_oversized_upstream_audio_is_rejected(client, monkeypatch):
    configure(monkeypatch)
    payload = {"engine":"kokoro","voice":"am_onyx","speed":1.05,"text":"Testing."}
    monkeypatch.setattr(vf.requests, "request", lambda *a, **k: FakeUpstream(b"not wav"))
    assert client.post("/voiceforge/api/v1/generate", headers=AUTH, json=payload).status_code == 502
    monkeypatch.setattr(vf.requests, "request", lambda *a, **k: FakeUpstream(b"x" * (vf.MAX_AUDIO_BYTES+1)))
    assert client.post("/voiceforge/api/v1/generate", headers=AUTH, json=payload).status_code == 502

def test_upstream_timeout_is_sanitized(client, monkeypatch):
    configure(monkeypatch)
    def timeout(*a, **k):
        raise requests.Timeout("sensitive internal detail")
    monkeypatch.setattr(vf.requests,"request",timeout)
    r = client.get("/voiceforge/api/v1/voices",headers=AUTH)
    assert r.status_code == 504
    assert "sensitive" not in r.get_data(as_text=True)
