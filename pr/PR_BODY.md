# Fix Hydra `invalid_grant` on TSP token refresh + MQTT/session hardening

## Summary

Home Assistant log:

```
Could not refresh TSP token in options: Hydra token endpoint returned 400:
{"error":"invalid_grant","error_description":"The provided authorization grant ...
or refresh token is invalid, expired, revoked ..."}
```

Esteo (v1.2.8 APK) uses ORY Hydra for OAuth, which **rotates refresh tokens on every use**
(one-time-use tokens). The integration had several paths that could re-send an already-
consumed (now revoked) refresh token, permanently breaking auth until manual re-auth.

## Root causes found (verified against decompiled Esteo v1.2.8)

1. **Stale token persistence** — refresh code wrote back to a captured copy of
   `entry.data`, so the newly rotated refresh token was lost; the next cycle reused the
   revoked one → `invalid_grant`.
2. **Race conditions** — concurrent refresh attempts (startup, coordinator poll, MQTT
   reconnect) could both try to exchange the same single-use refresh token.
3. **Reactive re-login storm** — on any TSP 401 (`A00000`) the integration re-ran a full
   `/telematics/v1/chery/account/login`. Esteo/TSP sessions are effectively single-session,
   so this kicked the phone app out and invalidated HA's own session (the reported
   "MQTT push updates logs the car out of the mobile app" issue).
4. **Wrong logout endpoint / logout-on-unload** — v1.2.8 uses `/telematics/v1/chery/account/logout_token`;
   calling it on integration unload destroyed the shared session unnecessarily.

## Changes

### `custom_components/esteo/__init__.py`
- Single authoritative in-memory token state (`access_token`, `refresh_token`, expiry) owned
  by the entry runtime; all consumers read from it.
- Rotated refresh tokens are persisted **immediately after each successful exchange**, using
  an immutable `MappingProxyType`-safe merge into `hass.data` (never mutating `entry.data`).
- Refresh is serialized behind an `asyncio.Lock` per config entry — no double-exchange races.
- On unrecoverable `invalid_grant` / TSP 401: raise `ConfigEntryAuthFailed` → HA shows the
  proper "Re-authenticate" flow instead of silently retrying with dead tokens.
- Removed reactive full re-login on 401; removed `logout_token` call on unload.
- `enable_mqtt` is now opt-in (default off) and MQTT start no longer triggers a TSP re-login.

### `custom_components/esteo/coordinator.py`
- Coordinator reads tokens from the authoritative runtime state instead of cached option copies.
- 401 handling no longer loops through login; surfaces re-auth via ConfigEntryAuthFailed.

### Repo hygiene
- `.gitignore` added; committed `__pycache__` artifacts removed (they were shadowing updated
  modules in some installs).

## Breaking / user action required

⚠️ The refresh token currently stored in HA was **already revoked server-side** by the buggy
retry loop. After upgrading, complete the one-time **Re-authenticate** flow in
Settings → Devices & Services → Esteo. Subsequent rotations will persist correctly and no
manual re-auth should be needed again.

## Testing

- Static verification against decompiled Esteo `com.kodix.onives.esteo` v1.2.8
  (Hydra token endpoint, PKCE params, client id, TSP endpoints/salts — all match).
- All modified Python files compile clean (`python -m py_compile`).
- Live validation checklist (needs a real car):
  - [ ] Token survives HA restart + >2 refresh cycles without `invalid_grant`
  - [ ] Enabling "MQTT push updates" no longer logs the phone app out
  - [ ] Phone-app login does **not** break the HA integration (and vice versa)
  - [ ] Re-auth flow appears in UI after forced token revocation
