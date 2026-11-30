"""
Spotify playlists for MixID, using the Web API with PKCE login (no client secret).
Endpoints follow Spotify's February 2026 changes: POST /me/playlists and
POST /playlists/{id}/items. Development Mode apps need the owner to have Premium.
"""

import asyncio
import base64
import hashlib
import json
import os
import secrets
import time
import urllib.parse
from pathlib import Path

import aiohttp

from creator import _sim, _w
import safeio

API = os.environ.get("MIXID_SPOTIFY_API", "https://api.spotify.com/v1")
ACCOUNTS = os.environ.get("MIXID_SPOTIFY_ACCOUNTS", "https://accounts.spotify.com")
SCOPES = "playlist-modify-private playlist-modify-public"


class SpotifyError(Exception):
    pass


class Spotify:
    def __init__(self, token_file: Path, client_id: str, redirect_uri: str):
        self.token_file = token_file
        self.client_id = client_id
        self.redirect_uri = redirect_uri
        self._pending = {}     # state -> verifier
        self.tokens = {}
        if token_file.exists():
            try:
                self.tokens = json.loads(token_file.read_text())
            except Exception:
                self.tokens = {}
        if self.tokens.get("client_id") != client_id:
            self.tokens = {}

    @property
    def connected(self):
        return bool(self.tokens.get("refresh_token"))

    def _save(self):
        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        safeio.atomic_write(self.token_file, json.dumps(self.tokens))
        try:
            os.chmod(self.token_file, 0o600)
        except OSError:
            pass

    def disconnect(self):
        self.tokens = {}
        self.token_file.unlink(missing_ok=True)

    # ---- login (PKCE) ----
    def login_url(self):
        verifier = secrets.token_urlsafe(64)[:96]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        state = secrets.token_urlsafe(16)
        self._pending[state] = verifier
        q = urllib.parse.urlencode({
            "client_id": self.client_id, "response_type": "code", "redirect_uri": self.redirect_uri,
            "code_challenge_method": "S256", "code_challenge": challenge, "state": state, "scope": SCOPES,
        })
        return f"{ACCOUNTS}/authorize?{q}"

    async def finish_login(self, code: str, state: str):
        verifier = self._pending.pop(state, None)
        if not verifier:
            raise SpotifyError("Login expired. Try connecting again.")
        await self._token_request({
            "grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect_uri,
            "client_id": self.client_id, "code_verifier": verifier})

    async def _token_request(self, data):
        async with aiohttp.ClientSession() as s:
            async with s.post(f"{ACCOUNTS}/api/token", data=data) as r:
                body = await r.json(content_type=None)
                if r.status != 200:
                    self.disconnect() if data.get("grant_type") == "refresh_token" else None
                    raise SpotifyError(f"Spotify login failed: {body.get('error_description') or body.get('error') or r.status}")
        self.tokens.update({
            "client_id": self.client_id,
            "access_token": body["access_token"],
            "expires_at": time.time() + int(body.get("expires_in", 3600)) - 60,
        })
        if body.get("refresh_token"):
            self.tokens["refresh_token"] = body["refresh_token"]
        self._save()

    async def _access_token(self):
        if not self.connected:
            raise SpotifyError("Spotify isn't connected.")
        if time.time() >= self.tokens.get("expires_at", 0):
            await self._token_request({"grant_type": "refresh_token", "client_id": self.client_id,
                                       "refresh_token": self.tokens["refresh_token"]})
        return self.tokens["access_token"]

    async def _api(self, session, method, path, **kw):
        for attempt in range(5):
            headers = {"Authorization": f"Bearer {await self._access_token()}"}
            t0 = time.time()
            async with session.request(method, f"{API}{path}", headers=headers, **kw) as r:
                try:
                    from mixid_core import USAGE
                    USAGE.log("spotify", kind=path.split("/")[1] if "/" in path else path, status=r.status,
                              ms=int((time.time() - t0) * 1000))
                except Exception:
                    pass
                if r.status == 429:
                    await asyncio.sleep(min(30, int(r.headers.get("Retry-After", "2")) + 1))
                    continue
                if r.status == 401 and attempt == 0:
                    self.tokens["expires_at"] = 0
                    continue
                body = await r.json(content_type=None) if r.content_length != 0 else {}
                if r.status >= 400:
                    msg = (body or {}).get("error", {})
                    msg = msg.get("message") if isinstance(msg, dict) else msg
                    if r.status == 403:
                        raise SpotifyError(f"Spotify refused ({msg or 'forbidden'}). Development Mode apps "
                                           f"need the app owner to have Spotify Premium.")
                    raise SpotifyError(f"Spotify error {r.status}: {msg}")
                return body or {}
        raise SpotifyError("Spotify kept rate-limiting. Try again in a minute.")

    # ---- matching ----
    async def find_track(self, session, artist: str, title: str):
        queries = []
        if artist:
            queries.append(f'track:"{title}" artist:"{artist.split(",")[0].split(" & ")[0]}"')
        queries.append(f"{artist} {title}".strip())
        want_t, want_a = _w(title), _w(artist)
        best, best_score = None, 0.0
        for q in queries:
            res = await self._api(session, "GET", "/search", params={"q": q, "type": "track", "limit": "5"})
            for item in (res.get("tracks") or {}).get("items") or []:
                t = _w(item.get("name", ""))
                a = _w(" ".join(x.get("name", "") for x in item.get("artists", [])))
                score = 0.65 * _sim(want_t, t) + 0.35 * (max(_sim(want_a, a), 1.0 if want_a and want_a in a else 0) if want_a else 0.6)
                if want_t and (want_t in t or t in want_t):
                    score = max(score, 0.75 + 0.25 * (_sim(want_a, a) if want_a else 0.5))
                if score > best_score:
                    best, best_score = item, score
            if best_score >= 0.8:
                break
        if best is not None and best_score >= 0.6:
            return best["uri"]
        return None

    async def create_playlist(self, name: str, description: str, songs, public=False):
        """songs: list of {"artist","title"}. Returns dict with url, added, not_found."""
        async with aiohttp.ClientSession() as s:
            uris, not_found, seen = [], [], set()
            for song in songs:
                uri = await self.find_track(s, song.get("artist", ""), song.get("title", ""))
                if uri and uri not in seen:
                    uris.append(uri)
                    seen.add(uri)
                elif not uri:
                    not_found.append(f"{song.get('artist', '')} - {song.get('title', '')}".strip(" -"))
            if not uris:
                raise SpotifyError("None of the songs could be found on Spotify.")
            pl = await self._api(s, "POST", "/me/playlists",
                                 json={"name": name[:100], "description": description[:300], "public": public})
            for i in range(0, len(uris), 100):
                await self._api(s, "POST", f"/playlists/{pl['id']}/items", json={"uris": uris[i:i + 100]})
        return {"url": (pl.get("external_urls") or {}).get("spotify", ""), "id": pl["id"],
                "added": len(uris), "not_found": not_found}
