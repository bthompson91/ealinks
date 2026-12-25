import asyncio
import base64
import hashlib
import json
import os
import uuid
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv
from fastapi import FastAPI, Form
from fastapi.responses import HTMLResponse
import httpx
import websockets

load_dotenv()

OBS_HOST = os.getenv("OBS_HOST", "127.0.0.1")
OBS_PORT = int(os.getenv("OBS_PORT", "4455"))
OBS_PASSWORD = os.getenv("OBS_PASSWORD", "")
BROWSER_SOURCE = os.getenv("BROWSER_SOURCE", "Webpage")
STREAM_PREVIEW_URL = os.getenv(
    "STREAM_PREVIEW_URL",
    "https://meshcast.io/view.html?geo=usw2&id=FlatDesk47971",
)
OBS_CDP_HOST = os.getenv("OBS_CDP_HOST", "127.0.0.1")
OBS_CDP_PORT = int(os.getenv("OBS_CDP_PORT", "9222"))
BROWSER_SOURCE_URL_MATCH = os.getenv(
    "BROWSER_SOURCE_URL_MATCH",
    "partner.bestofthebest.sx",
)

app = FastAPI(title="ealinks OBS Remote")

HTML = Path("static/index.html").read_text(encoding="utf-8")
HTML = HTML.replace("__STREAM_PREVIEW_URL__", STREAM_PREVIEW_URL)
HTML = HTML.replace("__BROWSER_SOURCE__", BROWSER_SOURCE)


def make_auth(password: str, salt: str, challenge: str) -> str:
    secret = base64.b64encode(
        hashlib.sha256((password + salt).encode()).digest()
    ).decode()
    return base64.b64encode(
        hashlib.sha256((secret + challenge).encode()).digest()
    ).decode()


async def obs_request(request_type: str, request_data: dict | None = None):
    if request_data is None:
        request_data = {}

    uri = f"ws://{OBS_HOST}:{OBS_PORT}"
    request_id = str(uuid.uuid4())

    async with websockets.connect(uri, max_size=10 * 1024 * 1024) as ws:
        hello = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
        hello_data = hello.get("d", {})

        # Identify is mandatory in obs-websocket v5, with or without a
        # password; the hello just omits the authentication challenge when
        # no password is set. Skipping it leaves OBS waiting and the
        # request below is never answered.
        identify = {"op": 1, "d": {"rpcVersion": 1}}
        if "authentication" in hello_data:
            identify["d"]["authentication"] = make_auth(
                OBS_PASSWORD,
                hello_data["authentication"]["salt"],
                hello_data["authentication"]["challenge"],
            )
        await ws.send(json.dumps(identify))
        identified = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
        if identified.get("op") != 2:
            raise RuntimeError("OBS WebSocket authentication failed")

        await ws.send(json.dumps({
            "op": 6,
            "d": {
                "requestType": request_type,
                "requestId": request_id,
                "requestData": request_data,
            },
        }))

        while True:
            message = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            if message.get("op") == 7 and message["d"].get("requestId") == request_id:
                result = message["d"]
                if not result.get("requestStatus", {}).get("result", False):
                    raise RuntimeError(result.get("requestStatus", {}).get("comment", "OBS request failed"))
                return result


PLAY_SCRIPT = """
(() => {
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  const isVisible = (el) => {
    if (!el || !el.getBoundingClientRect) return false;
    const rect = el.getBoundingClientRect();
    if (rect.width < 2 || rect.height < 2) return false;
    const style = getComputedStyle(el);
    return style.display !== 'none' && style.visibility !== 'hidden' && style.opacity !== '0';
  };

  // Videos and play controls can live in iframes or shadow roots, so
  // collect from the document, every same-origin frame and every shadow root.
  const collect = (doc, out) => {
    out = out || { videos: [], clickables: [] };
    const scan = (root) => {
      root.querySelectorAll('video').forEach((v) => out.videos.push(v));
      root.querySelectorAll(
        'button, [role="button"], a, [onclick], [aria-label*="play" i], [title*="play" i], [class*="play" i]'
      ).forEach((el) => out.clickables.push(el));
      root.querySelectorAll('*').forEach((el) => {
        if (el.shadowRoot) scan(el.shadowRoot);
      });
      root.querySelectorAll('iframe').forEach((frame) => {
        try {
          const d = frame.contentDocument;
          if (d) collect(d, out);
        } catch (e) { /* cross-origin frame: skip */ }
      });
    };
    scan(doc);
    return out;
  };

  // Largest visible video wins: a page can carry ads, previews or a
  // background loop alongside the real player, and querySelector('video')
  // just returns whichever comes first in the DOM.
  const bestVideo = (videos) => {
    let best = null;
    let bestScore = 0;
    videos.forEach((v) => {
      if (!isVisible(v)) return;
      const rect = v.getBoundingClientRect();
      let score = rect.width * rect.height;
      if (v.currentSrc || v.src) score *= 2;
      if (v.readyState >= 2) score += 500;
      if (v.duration && isFinite(v.duration) && v.duration > 0) score += 1000;
      if (score > bestScore) { bestScore = score; best = v; }
    });
    return best;
  };

  const describe = (v) => {
    const rect = v.getBoundingClientRect();
    const duration = v.duration && isFinite(v.duration) ? v.duration.toFixed(1) + 's' : 'unknown';
    return Math.round(rect.width) + 'x' + Math.round(rect.height)
      + ' readyState=' + v.readyState
      + ' paused=' + v.paused
      + ' time=' + v.currentTime.toFixed(1) + '/' + duration;
  };

  // Unmuted play() from CDP is not a user gesture, so it can be refused
  // even with OBS's autoplay flag. Muted playback is allowed, and a video
  // that is already playing can then be unmuted by script.
  const tryPlay = async (v) => {
    try {
      v.muted = false;
      await Promise.race([v.play(), sleep(3000)]);
      if (!v.paused) return 'played with sound';
    } catch (e) { /* fall through to the muted attempt */ }
    try {
      v.muted = true;
      await Promise.race([v.play(), sleep(3000)]);
      if (!v.paused) {
        try { v.muted = false; } catch (e) { /* stays muted */ }
        return v.muted ? 'played muted (unmute refused)' : 'played, then unmuted';
      }
    } catch (e) { /* fall through */ }
    return 'play() refused';
  };

  // Score play controls instead of taking the first [class*="play"]:
  // that old selector matched the player container itself ("player"
  // contains "play") and clicked something that does nothing.
  const playButtonScore = (el) => {
    if (!isVisible(el)) return 0;
    const label = ((el.getAttribute('aria-label') || '') + ' ' + (el.getAttribute('title') || '')).toLowerCase();
    const text = (el.textContent || '').trim().toLowerCase();
    const cls = (typeof el.className === 'string' ? el.className : '').toLowerCase();
    const testId = ((el.getAttribute('data-testid') || '') + ' ' + (el.getAttribute('id') || '')).toLowerCase();
    if (label.includes('playlist') || text.includes('playlist')) return 0;
    let score = 0;
    if (/\\bplay\\b/.test(label)) score += 10;
    if (text === 'play' || text.indexOf('play ') === 0) score += 9;
    if (/\\bplay\\b/.test(testId)) score += 8;
    if (/play[-_ ]?(button|btn|icon|control)|big[-_ ]?play|vjs-big-play|ytp-play-button/.test(cls)) score += 8;
    if (score === 0) return 0;
    if (el.getAttribute('role') === 'button') score += 1;
    return score;
  };

  const realClick = (el) => {
    try { el.scrollIntoView({ block: 'center' }); } catch (e) { /* ignore */ }
    try { el.focus(); } catch (e) { /* ignore */ }
    ['pointerdown', 'mousedown', 'mouseup', 'click'].forEach((type) => {
      el.dispatchEvent(new MouseEvent(type, { bubbles: true, cancelable: true, view: window }));
    });
  };

  const run = async () => {
    const deadline = Date.now() + 15000;
    let last = 'No video element or play button was found.';
    let checks = 0;
    while (Date.now() < deadline) {
      checks += 1;
      const found = collect(document);
      const video = bestVideo(found.videos);
      if (video) {
        const info = describe(video);
        if (!video.paused && video.currentTime > 0) {
          return 'Video already playing (' + info + ').';
        }
        const outcome = await tryPlay(video);
        if (!video.paused) {
          return 'Video playback started (' + info + '; ' + outcome + ').';
        }
        last = 'Video found but playback blocked (' + info + '; ' + outcome + ').';
      }
      let bestButton = null;
      let bestScore = 0;
      found.clickables.forEach((el) => {
        const score = playButtonScore(el);
        if (score > bestScore) { bestScore = score; bestButton = el; }
      });
      if (bestButton) {
        realClick(bestButton);
        await sleep(800);
        const after = bestVideo(collect(document).videos);
        if (after && !after.paused && after.currentTime > 0) {
          return 'Clicked play button; video is now playing.';
        }
        last = 'Clicked play button but the video did not start; will retry.';
      }
      await sleep(600);
    }
    return 'Playback did not start after ' + checks + ' checks in 15s: ' + last;
  };

  return run();
})()
"""


FULLSCREEN_SCRIPT = """
(() => {
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  const isVisible = (el) => {
    if (!el || !el.getBoundingClientRect) return false;
    const rect = el.getBoundingClientRect();
    if (rect.width < 2 || rect.height < 2) return false;
    const style = getComputedStyle(el);
    return style.display !== 'none' && style.visibility !== 'hidden' && style.opacity !== '0';
  };

  // Videos and controls can live in iframes or shadow roots, so collect
  // from the document, every same-origin frame and every shadow root.
  const collect = (doc, out) => {
    out = out || { videos: [], clickables: [] };
    const scan = (root) => {
      root.querySelectorAll('video').forEach((v) => out.videos.push(v));
      root.querySelectorAll(
        'button, [role="button"], a, [onclick], [aria-label*="fullscreen" i], [aria-label*="full screen" i], [title*="fullscreen" i], [title*="full screen" i], [class*="fullscreen" i], [class*="full-screen" i]'
      ).forEach((el) => out.clickables.push(el));
      root.querySelectorAll('*').forEach((el) => {
        if (el.shadowRoot) scan(el.shadowRoot);
      });
      root.querySelectorAll('iframe').forEach((frame) => {
        try {
          const d = frame.contentDocument;
          if (d) collect(d, out);
        } catch (e) { /* cross-origin frame: skip */ }
      });
    };
    scan(doc);
    return out;
  };

  const bestVideo = (videos) => {
    let best = null;
    let bestScore = 0;
    videos.forEach((v) => {
      if (!isVisible(v)) return;
      const rect = v.getBoundingClientRect();
      let score = rect.width * rect.height;
      if (v.currentSrc || v.src) score *= 2;
      if (v.readyState >= 2) score += 500;
      if (v.duration && isFinite(v.duration) && v.duration > 0) score += 1000;
      if (score > bestScore) { bestScore = score; best = v; }
    });
    return best;
  };

  // The player's own fullscreen control (the icon in the corner of the
  // player). Clicking it is what the viewer would do by hand.
  const fsControlScore = (el) => {
    if (!isVisible(el)) return 0;
    const label = ((el.getAttribute('aria-label') || '') + ' ' + (el.getAttribute('title') || '')).toLowerCase();
    const text = (el.textContent || '').trim().toLowerCase();
    const cls = (typeof el.className === 'string' ? el.className : '').toLowerCase();
    const testId = ((el.getAttribute('data-testid') || '') + ' ' + (el.getAttribute('id') || '')).toLowerCase();
    if (label.includes('exit') || text.includes('exit')) return 0;
    let score = 0;
    if (label.includes('fullscreen') || label.includes('full screen')) score += 10;
    if (text === 'fullscreen' || text === 'full screen') score += 8;
    if (testId.includes('fullscreen') || testId.includes('full-screen')) score += 8;
    if (/fullscreen|full[-_ ]?screen|fs[-_ ]?(button|btn|icon)/.test(cls)) score += 8;
    if (score === 0) return 0;
    if (el.getAttribute('role') === 'button') score += 1;
    return score;
  };

  const realClick = (el) => {
    try { el.scrollIntoView({ block: 'center' }); } catch (e) { /* ignore */ }
    try { el.focus(); } catch (e) { /* ignore */ }
    ['pointerdown', 'mousedown', 'mouseup', 'click'].forEach((type) => {
      el.dispatchEvent(new MouseEvent(type, { bubbles: true, cancelable: true, view: window }));
    });
  };

  const isFullscreen = () => !!(document.fullscreenElement || document.webkitFullscreenElement);

  const run = async () => {
    const deadline = Date.now() + 8000;
    let last = 'No video found.';
    while (Date.now() < deadline) {
      const found = collect(document);

      let bestControl = null;
      let bestScore = 0;
      found.clickables.forEach((el) => {
        const score = fsControlScore(el);
        if (score > bestScore) { bestScore = score; bestControl = el; }
      });
      if (bestControl) {
        realClick(bestControl);
        await sleep(700);
        if (isFullscreen()) {
          return 'Fullscreen (player fullscreen button).';
        }
        last = 'Clicked the player fullscreen button but the page did not go fullscreen.';
      }

      const video = bestVideo(found.videos);
      if (!video) {
        await sleep(500);
        continue;
      }
      const candidates = [video];
      const container = video.closest('[class*="player" i], [class*="video" i], [id*="player" i]');
      if (container && container !== video) candidates.push(container);
      candidates.push(document.documentElement);
      for (const el of candidates) {
        try {
          if (el.requestFullscreen) {
            await el.requestFullscreen();
          } else if (el.webkitRequestFullscreen) {
            el.webkitRequestFullscreen();
          } else {
            continue;
          }
          await sleep(300);
          if (isFullscreen()) {
            return 'Video is fullscreen.';
          }
          return 'Fullscreen requested.';
        } catch (e) {
          last = 'Fullscreen refused: ' + (e.message || String(e));
        }
      }
      await sleep(500);
    }
    return 'Could not fullscreen the video: ' + last;
  };

  return run();
})()
"""


# Where the player's fullscreen control sits, for a trusted CDP mouse
# click. Coordinates are in the target's own viewport: input sent on
# an iframe session is relative to that frame, not the top page.
FIND_FS_RECT_SCRIPT = """
(() => {
  const isVisible = (el) => {
    if (!el || !el.getBoundingClientRect) return false;
    const rect = el.getBoundingClientRect();
    if (rect.width < 2 || rect.height < 2) return false;
    const style = getComputedStyle(el);
    return style.display !== 'none' && style.visibility !== 'hidden' && style.opacity !== '0';
  };

  const fsControlScore = (el) => {
    if (!isVisible(el)) return 0;
    const label = ((el.getAttribute('aria-label') || '') + ' ' + (el.getAttribute('title') || '')).toLowerCase();
    const text = (el.textContent || '').trim().toLowerCase();
    const cls = (typeof el.className === 'string' ? el.className : '').toLowerCase();
    const testId = ((el.getAttribute('data-testid') || '') + ' ' + (el.getAttribute('id') || '')).toLowerCase();
    if (label.includes('exit') || text.includes('exit')) return 0;
    let score = 0;
    if (label.includes('fullscreen') || label.includes('full screen')) score += 10;
    if (text === 'fullscreen' || text === 'full screen') score += 8;
    if (testId.includes('fullscreen') || testId.includes('full-screen')) score += 8;
    if (/fullscreen|full[-_ ]?screen|fs[-_ ]?(button|btn|icon)/.test(cls)) score += 8;
    if (score === 0) return 0;
    if (el.getAttribute('role') === 'button') score += 1;
    return score;
  };

  let best = null;
  let bestScore = 0;
  document.querySelectorAll(
    'button, [role="button"], a, [onclick], [aria-label*="fullscreen" i], [aria-label*="full screen" i], [title*="fullscreen" i], [title*="full screen" i], [class*="fullscreen" i], [class*="full-screen" i]'
  ).forEach((el) => {
    const score = fsControlScore(el);
    if (score > bestScore) { bestScore = score; best = el; }
  });
  if (!best) return null;

  const rect = best.getBoundingClientRect();
  return { x: Math.round(rect.left + rect.width / 2), y: Math.round(rect.top + rect.height / 2) };
})()
"""


CHECK_FS_SCRIPT = "document.fullscreenElement ? 'fullscreen' : 'not fullscreen'"

# Centre of the largest visible video, in the target's own viewport
# coordinates, for a trusted CDP click on the player.
VIDEO_CENTRE_SCRIPT = """
(() => {
  let best = null;
  let bestArea = 0;
  document.querySelectorAll('video').forEach((v) => {
    const rect = v.getBoundingClientRect();
    if (rect.width < 2 || rect.height < 2) return;
    const style = getComputedStyle(v);
    if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return;
    const area = rect.width * rect.height;
    if (area > bestArea) { bestArea = area; best = rect; }
  });
  if (!best) return null;
  return { x: Math.round(best.left + best.width / 2), y: Math.round(best.top + best.height / 2) };
})()
"""



# Read-only inventory of one CDP page: what video (if any) it holds, and
# whether it has play / fullscreen controls. Used to find which of OBS
# Chromium's pages actually contains the player: the Browser Source page
# itself often holds only a shell, with the video inside a cross-origin
# embed iframe that top-page JavaScript cannot see.
VIDEO_PROBE_SCRIPT = """
// VIDEO_PROBE
(() => {
  const isVisible = (el) => {
    if (!el || !el.getBoundingClientRect) return false;
    const rect = el.getBoundingClientRect();
    if (rect.width < 2 || rect.height < 2) return false;
    const style = getComputedStyle(el);
    return style.display !== 'none' && style.visibility !== 'hidden' && style.opacity !== '0';
  };

  const collectVideos = (doc, out) => {
    out = out || [];
    const scan = (root) => {
      root.querySelectorAll('video').forEach((v) => out.push(v));
      root.querySelectorAll('*').forEach((el) => {
        if (el.shadowRoot) scan(el.shadowRoot);
      });
      root.querySelectorAll('iframe').forEach((frame) => {
        try {
          const d = frame.contentDocument;
          if (d) collectVideos(d, out);
        } catch (e) { /* cross-origin frame: skip */ }
      });
    };
    scan(doc);
    return out;
  };

  const videos = collectVideos(document, []);
  let best = null;
  let bestArea = 0;
  videos.forEach((v) => {
    if (!isVisible(v)) return;
    const rect = v.getBoundingClientRect();
    const area = rect.width * rect.height;
    if (area > bestArea) {
      bestArea = area;
      best = {
        w: Math.round(rect.width),
        h: Math.round(rect.height),
        paused: v.paused,
        time: +v.currentTime.toFixed(1),
        duration: v.duration && isFinite(v.duration) ? +v.duration.toFixed(1) : null,
        readyState: v.readyState,
        src: (v.currentSrc || v.src || '').slice(0, 120),
      };
    }
  });

  return {
    url: location.href,
    videos: videos.length,
    best: best,
    hasPlayButton: !!document.querySelector('button[aria-label*="play" i], button[title*="play" i], [class*="play-button" i], [class*="big-play" i]'),
    hasFsButton: !!document.querySelector('button[aria-label*="fullscreen" i], button[aria-label*="full screen" i], button[title*="fullscreen" i], [class*="fullscreen" i], [class*="full-screen" i]'),
    iframes: document.querySelectorAll('iframe').length,
  };
})()
"""


async def get_browser_source_url():
    """Ask OBS for the Browser Source's current URL.

    The URL in the source can change (and can redirect), so matching CDP
    pages against a fixed string from .env goes stale. OBS itself is the
    authority on what the source is showing right now.
    """
    try:
        result = await obs_request("GetInputSettings", {"inputName": BROWSER_SOURCE})
        return result.get("responseData", {}).get("inputSettings", {}).get("url", "") or ""
    except Exception:
        return ""


def _same_location(obs_url, target_url):
    """True when a CDP page URL is the Browser Source URL (or under it).

    Compares host and path so redirects and query strings do not break the
    match, and a page that navigated below the source URL still matches.
    """
    try:
        obs = urlparse(obs_url)
        target = urlparse(target_url)
    except Exception:
        return False
    if not obs.hostname or obs.hostname.lower() != (target.hostname or "").lower():
        return False
    obs_path = (obs.path or "/").rstrip("/")
    target_path = (target.path or "/").rstrip("/")
    return target_path == obs_path or target_path.startswith(obs_path + "/")


class CdpBrowser:
    """One connection to OBS Chromium's browser-level debugger.

    The video usually lives in a cross-origin embed iframe. OBS's CEF
    does not list that iframe in /json/list (that only shows top
    pages), but the browser-level Target domain exposes it as an
    "iframe" target. Attaching to it with a flattened session is how
    its video can be probed, played and fullscreened even though the
    top page's JavaScript cannot see across the origin. Input events
    sent on a session use that frame's own viewport coordinates.
    """

    def __init__(self):
        self.ws = None
        self._next_id = 0
        self._sessions = {}

    async def __aenter__(self):
        url = f"http://{OBS_CDP_HOST}:{OBS_CDP_PORT}/json/version"
        async with httpx.AsyncClient(timeout=3, trust_env=False) as client:
            response = await client.get(url)
            response.raise_for_status()
            browser_ws = response.json().get("webSocketDebuggerUrl")
        if not browser_ws:
            raise RuntimeError("OBS Chromium gave no browser debugger URL.")
        self.ws = await websockets.connect(browser_ws, max_size=10 * 1024 * 1024)
        # Ask for target discovery so iframe targets are included.
        await self.call("Target.setDiscoverTargets", {"discover": True}, timeout=5)
        return self

    async def __aexit__(self, *exc):
        if self.ws is not None:
            await self.ws.close()
            self.ws = None

    async def call(self, method, params=None, session_id=None, timeout=10):
        self._next_id += 1
        call_id = self._next_id
        message = {"id": call_id, "method": method, "params": params or {}}
        if session_id:
            message["sessionId"] = session_id
        await self.ws.send(json.dumps(message))
        while True:
            reply = json.loads(await asyncio.wait_for(self.ws.recv(), timeout=timeout))
            if reply.get("id") != call_id:
                continue  # target/session events, not our reply
            if "error" in reply:
                raise RuntimeError(reply["error"].get("message", "CDP request failed"))
            return reply.get("result", {})

    async def targets(self):
        """Every page and iframe OBS Chromium holds."""
        result = await self.call("Target.getTargets", timeout=5)
        return [
            target for target in result.get("targetInfos", [])
            if target.get("type") in ("page", "iframe")
        ]

    async def session_for(self, target):
        target_id = target["targetId"]
        if target_id not in self._sessions:
            result = await self.call(
                "Target.attachToTarget",
                {"targetId": target_id, "flatten": True},
                timeout=5,
            )
            self._sessions[target_id] = result["sessionId"]
        return self._sessions[target_id]

    async def evaluate(self, target, expression, timeout=30):
        """Run JavaScript in one page/iframe target and return its value."""
        session_id = await self.session_for(target)
        result = await self.call(
            "Runtime.evaluate",
            {"expression": expression, "awaitPromise": True, "returnByValue": True},
            session_id=session_id,
            timeout=timeout,
        )
        exception = result.get("exceptionDetails")
        if exception:
            raise RuntimeError(exception.get("text", "JavaScript error in Browser Source"))
        return result.get("result", {}).get("value")

    async def probe(self, target):
        """VIDEO_PROBE inventory of one target, or None when unreadable."""
        try:
            probe = await self.evaluate(target, VIDEO_PROBE_SCRIPT, timeout=5)
            return probe if isinstance(probe, dict) else None
        except Exception:
            return None

    async def trusted_click(self, target, point):
        """A real CDP mouse click in one target, at viewport coords."""
        session_id = await self.session_for(target)
        x, y = int(point["x"]), int(point["y"])
        for event_type, buttons in (("mousePressed", 1), ("mouseReleased", 0)):
            await self.call("Input.dispatchMouseEvent", {
                "type": event_type, "x": x, "y": y,
                "button": "left", "buttons": buttons,
                "clickCount": 1, "pointerType": "mouse",
            }, session_id=session_id, timeout=10)


async def find_video_target(cdp):
    """The page/iframe that actually holds the player video.

    The Browser Source page first (it may hold the video directly),
    then every other page and iframe OBS Chromium has open: the video
    usually lives in a cross-origin embed iframe. Returns
    (target, probe), or None when nothing has a video or a
    play/fullscreen control.
    """
    targets = await cdp.targets()

    ordered = []
    obs_url = await get_browser_source_url()
    if obs_url:
        ordered.extend(t for t in targets if _same_location(obs_url, t.get("url", "")))
    if BROWSER_SOURCE_URL_MATCH:
        ordered.extend(
            t for t in targets
            if t not in ordered
            and BROWSER_SOURCE_URL_MATCH.lower() in t.get("url", "").lower()
        )
    ordered.extend(t for t in targets if t not in ordered)

    with_controls = None
    for target in ordered:
        probe = await cdp.probe(target)
        if not probe:
            continue
        if probe.get("best"):
            return (target, probe)
        if with_controls is None and (probe.get("hasPlayButton") or probe.get("hasFsButton")):
            with_controls = (target, probe)

    return with_controls


async def video_progressing(cdp, target):
    """True when the video is actually playing, not just unpaused.

    play() can flip the element to "playing" while the player's own
    state machine never starts loading (PlayerJS does this), so check
    that time really advances.
    """
    first = await cdp.probe(target)
    best = (first or {}).get("best") or {}
    if not best or best.get("paused"):
        return False
    await asyncio.sleep(2)
    second = await cdp.probe(target)
    best2 = (second or {}).get("best") or {}
    if not best2 or best2.get("paused"):
        return False
    return (best2.get("time") or 0) > (best.get("time") or 0)


async def trusted_centre_click(cdp, target):
    """Click the centre of the player, like a viewer would.

    Drives players whose state machine only starts loading on a real
    click, and grants the transient activation requestFullscreen
    needs. Returns False when no video centre could be found.
    """
    point = await cdp.evaluate(target, VIDEO_CENTRE_SCRIPT, timeout=10)
    if not point or "x" not in point or "y" not in point:
        return False
    await cdp.trusted_click(target, point)
    return True


async def fullscreen_via_trusted_click(cdp, target):
    """Click the player's fullscreen control with a real CDP mouse event.

    A JavaScript .click() is not a user gesture, and Chromium refuses
    requestFullscreen without one. Input.dispatchMouseEvent is a
    trusted input event, so the player's own fullscreen handler runs
    as if the icon had been tapped. Returns True when the page went
    fullscreen.
    """
    point = await cdp.evaluate(target, FIND_FS_RECT_SCRIPT, timeout=10)
    if not point or "x" not in point or "y" not in point:
        return False

    await cdp.trusted_click(target, point)
    await asyncio.sleep(0.7)

    session_id = await cdp.session_for(target)
    check = await cdp.call("Runtime.evaluate", {
        "expression": CHECK_FS_SCRIPT,
        "returnByValue": True,
    }, session_id=session_id, timeout=10)
    return check.get("result", {}).get("value") == "fullscreen"



@app.get("/", response_class=HTMLResponse)
async def index():
    return HTMLResponse(HTML)


@app.get("/status")
async def status():
    try:
        result = await obs_request("GetStreamStatus")
        return {
            "obs_connected": True,
            "streaming": result["responseData"]["outputActive"],
        }
    except Exception:
        return {"obs_connected": False, "streaming": False}


@app.post("/stream")
async def stream(action: str = Form(...)):
    try:
        if action == "start":
            await obs_request("StartStream")
        elif action == "stop":
            await obs_request("StopStream")
        else:
            raise ValueError("Unknown action")
        return {"ok": True}
    except Exception as error:
        return {"ok": False, "error": str(error)}


@app.post("/url")
async def set_url(url: str = Form(...)):
    try:
        await obs_request("SetInputSettings", {
            "inputName": BROWSER_SOURCE,
            "inputSettings": {"url": url},
            "overlay": True,
        })
        return {"ok": True}
    except Exception as error:
        return {"ok": False, "error": str(error)}


@app.get("/diagnose")
async def diagnose():
    """What OBS Chromium actually holds: every page/iframe and its video.

    Shows which target the video lives in, so a "no video found" can
    be traced to the right target instead of guessed at.
    """
    try:
        obs_url = await get_browser_source_url()
        async with CdpBrowser() as cdp:
            results = []
            for target in await cdp.targets():
                results.append({
                    "type": target.get("type"),
                    "url": target.get("url"),
                    "probe": await cdp.probe(target),
                })
        return {
            "obs_connected": True,
            "obs_browser_source_url": obs_url,
            "targets": results,
        }
    except Exception as error:
        return {"obs_connected": False, "error": str(error)}


@app.post("/play")
async def play():
    try:
        async with CdpBrowser() as cdp:
            found = await find_video_target(cdp)
            if not found:
                return {"ok": False, "error": "No video element or play button was found in any OBS page."}
            target, _probe = found
            result = await cdp.evaluate(target, PLAY_SCRIPT, timeout=30)
            if await video_progressing(cdp, target):
                return {"ok": True, "result": result}

            # play() alone does not start every player: some (PlayerJS)
            # only begin loading on a real click, and the first click
            # can toggle pause if play() already unpaused the element.
            # Click the player centre like a viewer, checking after
            # each click, up to twice.
            for _ in range(2):
                if not await trusted_centre_click(cdp, target):
                    break
                await asyncio.sleep(3)
                if await video_progressing(cdp, target):
                    return {"ok": True, "result": "Clicked the player; video is now playing."}

            probe = await cdp.probe(target)
            best = (probe or {}).get("best") or {}
            return {"ok": False, "error": (
                "Video found but not playing "
                f"(paused={best.get('paused')}, readyState={best.get('readyState')}, "
                f"time={best.get('time')}). {result or ''}"
            ).strip()}
    except Exception as error:
        return {"ok": False, "error": str(error)}


def _fullscreen_ok(result):
    return isinstance(result, str) and (
        result.startswith("Fullscreen") or result.startswith("Video is fullscreen")
    )


@app.post("/fullscreen")
async def fullscreen():
    try:
        async with CdpBrowser() as cdp:
            found = await find_video_target(cdp)
            if not found:
                return {"ok": False, "error": "Could not fullscreen the video: No video found in any OBS page."}
            target, _probe = found
            result = await cdp.evaluate(target, FULLSCREEN_SCRIPT, timeout=30)
            if _fullscreen_ok(result):
                return {"ok": True, "result": result}

            # A JavaScript click is not a user gesture, so the player's
            # fullscreen handler may have refused it. Retry with a
            # trusted CDP mouse click on the same control.
            try:
                if await fullscreen_via_trusted_click(cdp, target):
                    return {"ok": True, "result": "Fullscreen (clicked the player's fullscreen button)."}
            except Exception:
                pass

            # No recognisable fullscreen control (PlayerJS hides it in
            # obfuscated divs). A trusted click grants the transient
            # activation requestFullscreen needs; it may toggle pause,
            # so resume playback afterwards if needed.
            try:
                if await trusted_centre_click(cdp, target):
                    result = await cdp.evaluate(target, FULLSCREEN_SCRIPT, timeout=30)
                    if _fullscreen_ok(result):
                        probe = await cdp.probe(target)
                        best = (probe or {}).get("best") or {}
                        if best.get("paused"):
                            await cdp.evaluate(target, PLAY_SCRIPT, timeout=30)
                        return {"ok": True, "result": result}
            except Exception:
                pass

            return {"ok": False, "error": result or "Could not fullscreen the video."}
    except Exception as error:
        return {"ok": False, "error": str(error)}
