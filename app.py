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


# Where the player's fullscreen control sits on screen, for a trusted CDP
# mouse click. Coordinates are relative to the top-level viewport, so
# iframe offsets are added on the way up.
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
  let x = rect.left + rect.width / 2;
  let y = rect.top + rect.height / 2;
  let win = best.ownerDocument.defaultView;
  while (win && win !== window.top) {
    try {
      const frame = win.frameElement;
      if (!frame) break;
      const frameRect = frame.getBoundingClientRect();
      x += frameRect.left;
      y += frameRect.top;
      win = frame.ownerDocument.defaultView;
    } catch (e) { break; }
  }
  return { x: Math.round(x), y: Math.round(y) };
})()
"""


CHECK_FS_SCRIPT = "document.fullscreenElement ? 'fullscreen' : 'not fullscreen'"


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


async def list_page_targets():
    """Every page OBS Chromium has open, including out-of-process iframes.

    A cross-origin embed iframe is its own page target with its own
    debugger URL, which is how the video inside it can be reached even
    though the top page's JavaScript cannot see across the origin.
    """
    url = f"http://{OBS_CDP_HOST}:{OBS_CDP_PORT}/json/list"

    async with httpx.AsyncClient(timeout=3, trust_env=False) as client:
        response = await client.get(url)
        response.raise_for_status()
        targets = response.json()

    return [target for target in targets if target.get("type") == "page"]


async def find_browser_source_target():
    pages = await list_page_targets()

    # 1. The URL OBS reports for the named Browser Source.
    obs_url = await get_browser_source_url()
    if obs_url:
        matches = [t for t in pages if _same_location(obs_url, t.get("url", ""))]
        if matches:
            return matches[0]

    # 2. The configured substring, kept as a fallback for when OBS cannot
    # be asked (or the source URL is empty).
    if BROWSER_SOURCE_URL_MATCH:
        matches = [
            t for t in pages
            if BROWSER_SOURCE_URL_MATCH.lower() in t.get("url", "").lower()
        ]
        if matches:
            return matches[0]

    # 3. Only one page in OBS Chromium at all: it has to be the source.
    if len(pages) == 1:
        return pages[0]

    raise RuntimeError(
        "No OBS Browser Source page found "
        f"(OBS reports URL '{obs_url or 'unknown'}', "
        f"{len(pages)} page targets, "
        f"no match for '{BROWSER_SOURCE_URL_MATCH}')."
    )


async def _cdp_evaluate(target, expression, timeout=10):
    """Run JavaScript in one CDP page target and return its value."""
    websocket_url = target.get("webSocketDebuggerUrl")
    if not websocket_url:
        raise RuntimeError("The page has no debugger WebSocket URL.")

    async with websockets.connect(websocket_url, max_size=10 * 1024 * 1024) as ws:
        await ws.send(json.dumps({
            "id": 1,
            "method": "Runtime.evaluate",
            "params": {
                "expression": expression,
                "awaitPromise": True,
                "returnByValue": True,
            },
        }))

        while True:
            message = json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout))
            if message.get("id") == 1:
                result = message.get("result", {})
                if "error" in result:
                    raise RuntimeError(result["error"].get("message", "CDP request failed"))

                value = result.get("result", {}).get("value")
                exception = result.get("exceptionDetails")

                if exception:
                    raise RuntimeError(exception.get("text", "JavaScript error in Browser Source"))

                return value


async def run_in_target(target, expression):
    return await _cdp_evaluate(target, expression, timeout=30)


async def probe_target(target):
    """VIDEO_PROBE inventory of one page, or None when it cannot be read."""
    try:
        probe = await _cdp_evaluate(target, VIDEO_PROBE_SCRIPT, timeout=5)
        return probe if isinstance(probe, dict) else None
    except Exception:
        return None


async def find_video_target():
    """The CDP page that actually holds the player video.

    The Browser Source page first (it may hold the video directly), then
    every other page OBS Chromium has open: a cross-origin embed iframe
    is a page of its own, and that is where the video usually lives.
    Returns (target, probe), or None when no page has a video or a
    play/fullscreen control.
    """
    pages = await list_page_targets()

    ordered = []
    try:
        source = await find_browser_source_target()
        ordered.append(source)
    except Exception:
        pass
    ordered.extend(t for t in pages if t not in ordered)

    with_controls = None
    for target in ordered:
        probe = await probe_target(target)
        if not probe:
            continue
        if probe.get("best"):
            return (target, probe)
        if with_controls is None and (probe.get("hasPlayButton") or probe.get("hasFsButton")):
            with_controls = (target, probe)

    return with_controls


async def fullscreen_via_trusted_click(target):
    """Click the player's fullscreen control with a real CDP mouse event.

    A JavaScript .click() is not a user gesture, and Chromium refuses
    requestFullscreen without one. Input.dispatchMouseEvent is a trusted
    input event, so the player's own fullscreen handler runs as if the
    icon had been tapped. The click goes to the same page that holds the
    video, so its coordinates are in that page's viewport. Returns True
    when the page went fullscreen.
    """
    websocket_url = target.get("webSocketDebuggerUrl")

    if not websocket_url:
        return False

    async with websockets.connect(websocket_url, max_size=10 * 1024 * 1024) as ws:
        async def call(method, params, call_id):
            await ws.send(json.dumps({"id": call_id, "method": method, "params": params}))
            while True:
                message = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                if message.get("id") == call_id:
                    return message.get("result", {})

        rect_result = await call("Runtime.evaluate", {
            "expression": FIND_FS_RECT_SCRIPT,
            "returnByValue": True,
        }, 1)
        point = rect_result.get("result", {}).get("value")
        if not point or "x" not in point or "y" not in point:
            return False

        x, y = int(point["x"]), int(point["y"])
        await call("Input.dispatchMouseEvent", {
            "type": "mousePressed", "x": x, "y": y,
            "button": "left", "buttons": 1, "clickCount": 1, "pointerType": "mouse",
        }, 2)
        await call("Input.dispatchMouseEvent", {
            "type": "mouseReleased", "x": x, "y": y,
            "button": "left", "buttons": 0, "clickCount": 1, "pointerType": "mouse",
        }, 3)
        await asyncio.sleep(0.7)

        check = await call("Runtime.evaluate", {
            "expression": CHECK_FS_SCRIPT,
            "returnByValue": True,
        }, 4)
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
    """What OBS Chromium actually holds: every page and its video inventory.

    Shows which page the video lives in, so a "no video found" can be
    traced to the right target instead of guessed at.
    """
    try:
        pages = await list_page_targets()
        obs_url = await get_browser_source_url()
        results = []
        for target in pages:
            results.append({"url": target.get("url"), "probe": await probe_target(target)})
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
        found = await find_video_target()
        if not found:
            return {"ok": False, "error": "No video element or play button was found in any OBS page."}
        target, _probe = found
        result = await run_in_target(target, PLAY_SCRIPT)
        return {"ok": True, "result": result}
    except Exception as error:
        return {"ok": False, "error": str(error)}


@app.post("/fullscreen")
async def fullscreen():
    try:
        found = await find_video_target()
        if not found:
            return {"ok": False, "error": "Could not fullscreen the video: No video found in any OBS page."}
        target, _probe = found
        result = await run_in_target(target, FULLSCREEN_SCRIPT)
        if isinstance(result, str) and (
            result.startswith("Fullscreen") or result.startswith("Video is fullscreen")
        ):
            return {"ok": True, "result": result}

        # A JavaScript click is not a user gesture, so the player's
        # fullscreen handler may have refused it. Retry with a trusted
        # CDP mouse click on the same control, in the same page.
        try:
            if await fullscreen_via_trusted_click(target):
                return {"ok": True, "result": "Fullscreen (clicked the player's fullscreen button)."}
        except Exception:
            pass

        return {"ok": False, "error": result or "Could not fullscreen the video."}
    except Exception as error:
        return {"ok": False, "error": str(error)}
