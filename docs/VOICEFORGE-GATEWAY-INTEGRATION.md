# VoiceForge → SageWire Gateway: staged integration

**State:** Draft implementation, **not live**. VoiceForge at https://voice.sagewire.dev/ remains operational by its existing Kokoro/Piper pathways. Existing /tts/speak → EmberVox is not changed.

## Target flow

Human → Caddy HTTPS + password → VoiceForge server (Forgekeeper) → authenticated SageWire API Gateway → authenticated VoiceForge generation adapter → Kokoro or private Piper.

The VoiceForge **server** must make Gateway requests; never include a Gateway service token in browser JavaScript. Caddy remains the human login boundary. Gateway Bearer authentication identifies the server application, **not a user**.

## New routes

- GET /voiceforge/api/v1/voices → fixed upstream /api/voices; returns Kokoro and Piper voice metadata.
- POST /voiceforge/api/v1/generate → fixed upstream /api/generate; body { "engine": "kokoro" | "piper", "voice": "...", "speed": 1.0, "text": "..." }; returns WAV.

Auth: Authorization: Bearer <client-service-secret> from the VoiceForge **server only**. A *different* upstream secret is forwarded using X-VoiceForge-Token. Unknown paths are not proxied. Limits: 12 KB request body, 2,200 text characters, speed 0.6–1.5, 30 MB audio response, 128 KB voice metadata, no redirects; sanitized upstream errors and timeout handling. Synth guard is **per Gunicorn worker**, not cross-worker throttling.

## Deployment prerequisites: currently unresolved

1. **Locate the deployed SageWire Gateway runtime** and confirm its reachable route to Forgekeeper. The GitHub repository's localhost port 5010 and its service references do not establish where the production instance runs. Do not assume a Gateway hosted outside DigitalOcean can reach a DigitalOcean VPC address.
2. Implement and test a **separate authenticated VoiceForge generation adapter** (or service endpoint) accepting X-VoiceForge-Token and only these two fixed calls. It must not expose the existing unauthenticated localhost app port. The current VoiceForge /api/voices and /api/generate are protected by *Caddy password authentication*, **not by X-VoiceForge-Token**; it is not safe to point the Gateway directly at those endpoints and mistake that header for a security boundary.
3. Verify the adapter's private network path, TLS if traversing public networks, firewall source restrictions and actual service authentication. Do not publish a new unprotected synthesis port.
4. Generate two distinct cryptographically random secrets (32+ characters) and store them in protected environment/secret management, never Git or chat:
   - SAGEWIRE_VOICEFORGE_CLIENT_TOKEN: Gateway inbound auth; secret also configured server-side in VoiceForge.
   - SAGEWIRE_VOICEFORGE_UPSTREAM_TOKEN: Gateway outbound auth; secret also configured in the adapter.
5. Only after acceptance, configure Gateway:
   - SAGEWIRE_VOICEFORGE_ENABLED=true
   - SAGEWIRE_VOICEFORGE_UPSTREAM_URL=https://<authenticated-adapter-host>
   - the two secrets listed above
   - optional SAGEWIRE_VOICEFORGE_ALLOW_PRIVATE_HTTP=true ONLY for an explicitly restricted RFC1918 IP route. Prefer TLS even on private networks.
6. Change the **VoiceForge server-side** API client to call Gateway for /voices and /generate; preserve a feature-flagged path back to its current local synth implementation. Guard against accidentally proxying Gateway requests back to itself.
7. Acceptance: 503 when disabled; 401 for missing/incorrect token; generation refuses malformed or huge input; metadata works; all three Piper voices and Kokoro Onyx produce audible WAV files; no text/secrets in logs; no additional publicly exposed port; existing /tts/speak, /services, Caddy login, and restart automation continue to work. Validate latency under load and implement deployment-level rate limits and resource quotas.

## Rollback

Leave the enabled flag unset until the adapter and frontend are ready. Revert to the currently working VoiceForge direct mode if smoke tests fail; do not replace /tts/speak or reconfigure EmberVox. Production rollout requires passing CI, documented live checks and an explicit review of runtime boundaries.

## Security notes

API client tokens are not end-user login tokens. Public Gateway CORS is currently broadly permissive: treat that as a separate security review, and never expose the client token to browser code. Validate rate limits, memory and request timeout at the deployment layer before exposing these expensive synthesis functions to additional callers. Keep operational IPs and credential information in private SageSpine records only.
