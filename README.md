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

The **Start playback** button connects locally to `127.0.0.1:9222`, finds the Browser Source page, and runs JavaScript to start its video or click its Play control. The page is found from the URL OBS itself reports for the named Browser Source (`GetInputSettings`), so it keeps working when the URL changes or redirects; `BROWSER_SOURCE_URL_MATCH` in `.env` is only a fallback for when OBS cannot be asked. The script polls the page for up to 15 seconds, so it keeps working when the player loads slowly after a URL change; it picks the largest visible video (not just the first `<video>` in the DOM, which can be an ad or preview), retries unmuted playback as muted playback when the browser refuses it, and scores play controls by label, text and class instead of clicking the first element whose class contains "play" (which used to match the player container itself). The message under the button reports what it found, so a failure says why instead of silently doing nothing.

The **Fullscreen video in OBS** button fullscreens the video in the Browser Source page, which is what fills the stream output. It first clicks the player webpage's own fullscreen control (the icon in the corner of the player), then falls back to fullscreening the video element itself. A plain JavaScript click is not a user gesture, so if the player's fullscreen handler refuses it, the server retries with a real mouse click sent through the debugger (`Input.dispatchMouseEvent`), which the page treats as a genuine tap on the icon. The **Fullscreen preview** button fullscreens the embedded stream preview on your phone or computer instead; on iPhone it reports that it is unavailable, because iOS only lets a video element go fullscreen.

Keep port 9222 bound to localhost only. Do not expose it through Tailscale, port forwarding, or a reverse proxy.

## Tailscale access

```bash
tailscale serve --bg http://127.0.0.1:8080
```

Open the HTTPS Tailscale URL on an authorised phone or computer, then use **Add to Home Screen** in Safari or Chrome.

## Security

Do not expose OBS WebSocket port 4455, the web app port 8080, or OBS CDP port 9222 directly to the internet. Use Tailscale Serve for private remote access.
