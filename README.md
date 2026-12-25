# ealinks

Private OBS remote-control web app.

- Start and stop the OBS stream
- Change the URL of a named OBS Browser Source
- Start playback inside a Browser Source through OBS Chromium remote debugging
- Embedded stream preview
- Designed to run on a home server and be accessed through Tailscale

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Edit `.env` and set:

```env
OBS_PASSWORD=your-obs-websocket-password
BROWSER_SOURCE=Webpage
STREAM_PREVIEW_URL=https://meshcast.io/view.html?geo=usw2&id=FlatDesk47971
BROWSER_SOURCE_URL_MATCH=partner.bestofthebest.sx
```

Run:

```bash
source .venv/bin/activate
uvicorn app:app --host 127.0.0.1 --port 8080
```

## Browser-source playback

Start OBS with Chromium remote debugging enabled:

```bash
obs --remote-debugging-port=9222 --autoplay-policy=no-user-gesture-required
```

The **Start playback** button connects locally to `127.0.0.1:9222`, finds the page that actually holds the player video, and runs JavaScript to start its video or click its Play control. The page is found from the URL OBS itself reports for the named Browser Source (`GetInputSettings`), so it keeps working when the URL changes or redirects; `BROWSER_SOURCE_URL_MATCH` in `.env` is only a fallback for when OBS cannot be asked. The player video often lives inside a cross-origin embed iframe that the Browser Source page's own JavaScript cannot see. OBS's CEF does not list that iframe in `/json/list` (that only shows top pages), so the server uses the browser-level debugger's Target domain, which exposes the iframe as its own target, probes every page and iframe, and runs in the one that holds the video. Playback is verified by checking the video time actually advances, because some players (PlayerJS) let `play()` unpause the element without ever loading; when that happens the server clicks the centre of the player with a real mouse event, like a viewer would, up to twice. The script polls the page for up to 15 seconds, so it keeps working when the player loads slowly after a URL change; it picks the largest visible video (not just the first `<video>` in the DOM, which can be an ad or preview), retries unmuted playback as muted playback when the browser refuses it, and scores play controls by label, text and class instead of clicking the first element whose class contains "play" (which used to match the player container itself). The message under the button reports what it found, so a failure says why instead of silently doing nothing.

The **Fullscreen video in OBS** button fullscreens the video in whichever page holds it, which is what fills the stream output. It first clicks that player webpage's own fullscreen control (the icon in the corner of the player), then falls back to fullscreening the video element itself. A plain JavaScript click is not a user gesture, so if the player's fullscreen handler refuses it, the server retries with a real mouse click sent through the debugger (`Input.dispatchMouseEvent`), which the page treats as a genuine tap on the icon. When the player has no recognisable fullscreen control (PlayerJS hides it in obfuscated divs), a trusted click on the player centre grants the activation `requestFullscreen` needs, and playback is resumed afterwards if the click paused it. The **Fullscreen preview** button fullscreens the embedded stream preview on your phone or computer instead; on iPhone it reports that it is unavailable, because iOS only lets a video element go fullscreen.

`GET /diagnose` lists every page and iframe OBS Chromium has open and what video each one holds, so a "no video found" can be traced to the right target instead of guessed at.

Keep port 9222 bound to localhost only. Do not expose it through Tailscale, port forwarding, or a reverse proxy.

## Tailscale access

```bash
tailscale serve --bg http://127.0.0.1:8080
```

Open the HTTPS Tailscale URL on an authorised phone or computer, then use **Add to Home Screen** in Safari or Chrome.

## Security

Do not expose OBS WebSocket port 4455, the web app port 8080, or OBS CDP port 9222 directly to the internet. Use Tailscale Serve for private remote access.
