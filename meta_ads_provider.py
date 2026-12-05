"""
Meta Ad Library Provider for Download Short Film V18+.

Supports:
- Single Ad URLs (`https://www.facebook.com/ads/library/?id=<ad_archive_id>`)
- Page / Keyword Ad Library URLs (`https://www.facebook.com/ads/library/?...&view_all_page_id=<page_id>`)
- Automatic multi-page Relay cursor capture (`search_results_connection` + `deeplink_ad_archive`)
  using the bundled headless Chrome binary via CDP (`websockets`), extracting all HD/SD MP4 streams
  (`video_hd_url`, `watermarked_video_hd_url`, `video_sd_url`, `watermarked_video_sd_url`) and posters.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import websockets

_JS_GQL_INTERCEPTOR = r"""
(() => {
    window.__META_ADS_GQL_RESPONSES = [];
    const origOpen = XMLHttpRequest.prototype.open;
    const origSend = XMLHttpRequest.prototype.send;
    XMLHttpRequest.prototype.open = function(method, url, ...rest) {
        this.__meta_gql_url = url;
        return origOpen.call(this, method, url, ...rest);
    };
    XMLHttpRequest.prototype.send = function(body) {
        const u = String(this.__meta_gql_url || '');
        if (u.includes('/api/graphql')) {
            this.addEventListener('load', () => {
                try {
                    const txt = this.responseText || '';
                    if (txt.includes('search_results_connection') || txt.includes('deeplink_ad_archive')) {
                        window.__META_ADS_GQL_RESPONSES.push(txt);
                    }
                } catch (e) {}
            });
        }
        return origSend.apply(this, arguments);
    };
})();
"""


def is_meta_ad_library_url(url: str) -> bool:
    if not url:
        return False
    cleaned = url.strip()
    if not cleaned.startswith(("http://", "https://")):
        cleaned = "https://" + cleaned
    try:
        parsed = urlparse(cleaned)
        host = parsed.netloc.lower()
        path = parsed.path.lower()
        return ("facebook.com" in host or "fb.com" in host) and "/ads/library" in path
    except Exception:
        return False


def _find_chrome_executable(base_dir: str) -> str:
    candidates = [
        os.path.join(base_dir, "flaresolverr_bin", "_internal", "chrome", "chrome.exe"),
        os.path.join(base_dir, "flaresolverr_bin", "flaresolverr", "_internal", "chrome", "chrome.exe"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    found = shutil.which("chrome") or shutil.which("google-chrome")
    if found:
        return found
    raise FileNotFoundError("Chrome binary not found for Meta Ad Library rendering.")


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _walk_find(obj: Any, target_key: str, out: Optional[List[Any]] = None) -> List[Any]:
    if out is None:
        out = []
    if isinstance(obj, dict):
        if target_key in obj and obj[target_key] is not None:
            out.append(obj[target_key])
        for val in obj.values():
            _walk_find(val, target_key, out)
    elif isinstance(obj, list):
        for item in obj:
            _walk_find(item, target_key, out)
    return out


def _pick_best_video_url(media_dict: Dict[str, Any]) -> Tuple[str, str]:
    for key, label in (
        ("video_hd_url", "HD"),
        ("watermarked_video_hd_url", "HD"),
        ("video_sd_url", "SD"),
        ("watermarked_video_sd_url", "SD"),
    ):
        val = media_dict.get(key)
        if isinstance(val, str) and val.startswith("http"):
            return val, label
    return "", ""


def _extract_ad_records_from_collated(
    collated_list: List[Dict[str, Any]],
    seen_keys: set,
    records_out: List[Dict[str, Any]],
) -> None:
    for col in collated_list:
        if not isinstance(col, dict):
            continue
        archive_id = str(col.get("ad_archive_id") or "").strip()
        snapshot = col.get("snapshot") or {}
        if not isinstance(snapshot, dict):
            continue

        page_name = str(col.get("page_name") or snapshot.get("page_name") or "").strip()
        page_id = str(col.get("page_id") or snapshot.get("page_id") or "").strip()
        page_pic = str(snapshot.get("page_profile_picture_url") or "").strip()

        body_obj = snapshot.get("body")
        body_text = ""
        if isinstance(body_obj, dict):
            body_text = str(body_obj.get("text") or "").strip()
        elif isinstance(body_obj, str):
            body_text = body_obj.strip()

        snap_title = str(snapshot.get("title") or "").strip()
        if snap_title.startswith("{{"):
            snap_title = ""
        if body_text.startswith("{{"):
            body_text = ""

        videos = snapshot.get("videos") if isinstance(snapshot.get("videos"), list) else []
        cards = snapshot.get("cards") if isinstance(snapshot.get("cards"), list) else []
        media_candidates = videos if videos else cards

        for idx, media in enumerate(media_candidates, start=1):
            if not isinstance(media, dict):
                continue
            video_url, quality = _pick_best_video_url(media)
            if not video_url:
                continue

            unique_key = f"{archive_id}_{idx}" if len(media_candidates) > 1 else (archive_id or video_url)
            if unique_key in seen_keys:
                continue
            seen_keys.add(unique_key)

            card_title = str(media.get("title") or "").strip()
            if card_title.startswith("{{"):
                card_title = ""
            card_body = media.get("body")
            if isinstance(card_body, dict):
                card_body = str(card_body.get("text") or "").strip()
            elif isinstance(card_body, str):
                card_body = card_body.strip()
            else:
                card_body = ""

            label_text = card_title or snap_title or card_body or body_text or f"Ad {archive_id}"
            label_single_line = " ".join(label_text.split())
            if len(label_single_line) > 90:
                label_single_line = label_single_line[:87] + "..."

            thumb = str(
                media.get("video_preview_image_url")
                or media.get("original_image_url")
                or media.get("resized_image_url")
                or page_pic
                or ""
            ).strip()

            records_out.append({
                "key": unique_key,
                "ad_archive_id": archive_id,
                "card_index": idx,
                "cards_total": len(media_candidates),
                "page_name": page_name,
                "page_id": page_id,
                "page_pic": page_pic,
                "title": label_single_line,
                "description": body_text or snap_title,
                "video_url": video_url,
                "quality": quality,
                "thumbnail": thumb,
                "start_date": col.get("start_date"),
            })


async def _scrape_meta_ad_library_cdp(
    target_url: str,
    base_dir: str,
    max_pages: int = 25,
    assign_job_fn: Any = None,
) -> Dict[str, Any]:
    chrome_exe = _find_chrome_executable(base_dir)
    port = _find_free_port()
    user_data_dir = tempfile.mkdtemp(prefix="meta_adlib_cdp_")
    creationflags = 0x08000000 if os.name == "nt" else 0

    proc = subprocess.Popen(
        [
            chrome_exe,
            "--headless=new",
            f"--remote-debugging-port={port}",
            "--remote-allow-origins=*",
            f"--user-data-dir={user_data_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-blink-features=AutomationControlled",
            "--disable-gpu",
            "--no-sandbox",
            "--window-size=1440,900",
            "about:blank",
        ],
        creationflags=creationflags,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if callable(assign_job_fn):
        try:
            assign_job_fn(proc)
        except Exception:
            pass

    try:
        targets = None
        for _ in range(40):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=2) as resp:
                    targets = json.loads(resp.read().decode("utf-8"))
                    if targets:
                        break
            except Exception:
                await asyncio.sleep(0.2)

        if not targets:
            raise RuntimeError("Timed out waiting for headless Chrome DevTools endpoint.")

        page_ws = next((t["webSocketDebuggerUrl"] for t in targets if t.get("type") == "page"), None)
        if not page_ws:
            raise RuntimeError("No inspectable page target exposed by headless Chrome.")

        msg_id = 0
        pending: Dict[int, asyncio.Future] = {}
        connections: List[Dict[str, Any]] = []
        deeplinks: List[Dict[str, Any]] = []

        async with websockets.connect(page_ws, max_size=64 * 1024 * 1024) as ws:
            async def send_cmd(method: str, params: Optional[Dict[str, Any]] = None, timeout_s: float = 25.0) -> Dict[str, Any]:
                nonlocal msg_id
                msg_id += 1
                cur = msg_id
                fut = asyncio.get_running_loop().create_future()
                pending[cur] = fut
                await ws.send(json.dumps({"id": cur, "method": method, "params": params or {}}))
                return await asyncio.wait_for(fut, timeout=timeout_s)

            async def reader_loop() -> None:
                async for raw in ws:
                    msg = json.loads(raw)
                    cid = msg.get("id")
                    if cid is not None and cid in pending:
                        fut = pending.pop(cid)
                        if not fut.done():
                            fut.set_result(msg.get("result", {}))

            reader_task = asyncio.create_task(reader_loop())
            try:
                await send_cmd("Page.enable")
                await send_cmd(
                    "Page.addScriptToEvaluateOnNewDocument",
                    {
                        "source": "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});\n"
                        + _JS_GQL_INTERCEPTOR
                    },
                )
                await send_cmd("Page.navigate", {"url": target_url}, timeout_s=40.0)
                await send_cmd("Page.bringToFront")
                await send_cmd("Emulation.setFocusEmulationEnabled", {"enabled": True})

                html = ""
                for _ in range(40):
                    await asyncio.sleep(0.5)
                    ev = await send_cmd(
                        "Runtime.evaluate",
                        {"expression": "document.documentElement ? document.documentElement.outerHTML : ''", "returnByValue": True},
                    )
                    html = ev.get("result", {}).get("value", "") or ""
                    if "search_results_connection" in html or "deeplink_ad_archive" in html:
                        break

                for s_block in re.findall(r'<script[^>]*type="application/json"[^>]*>(.*?)</script>', html, re.DOTALL):
                    if "search_results_connection" in s_block or "deeplink_ad_archive" in s_block:
                        try:
                            parsed_block = json.loads(s_block)
                            connections.extend(_walk_find(parsed_block, "search_results_connection"))
                            deeplinks.extend(_walk_find(parsed_block, "deeplink_ad_archive"))
                        except Exception:
                            pass

                has_next = bool(connections and connections[-1].get("page_info", {}).get("has_next_page"))
                total_reported = int(connections[0].get("count") or 0) if connections else 0

                if has_next and len(connections) < max_pages:
                    await asyncio.sleep(1.5)
                    seen_gql = 0
                    idle_rounds = 0
                    while has_next and len(connections) < max_pages and idle_rounds < 5:
                        await send_cmd(
                            "Runtime.evaluate",
                            {
                                "expression": """
                                (() => {
                                    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
                                    let lastEl = null;
                                    while (walker.nextNode()) {
                                        if (walker.currentNode.nodeValue && walker.currentNode.nodeValue.includes('Library ID:')) {
                                            lastEl = walker.currentNode.parentElement;
                                        }
                                    }
                                    if (lastEl) lastEl.scrollIntoView({behavior: 'instant', block: 'end'});
                                    window.scrollTo(0, document.documentElement.scrollHeight);
                                })()
                                """
                            },
                        )
                        for _ in range(4):
                            await send_cmd(
                                "Input.dispatchMouseEvent",
                                {"type": "mouseWheel", "x": 720, "y": 500, "deltaX": 0, "deltaY": 2600},
                            )
                            await asyncio.sleep(0.15)

                        got_page = False
                        for _ in range(14):
                            await asyncio.sleep(0.3)
                            cnt_ev = await send_cmd(
                                "Runtime.evaluate",
                                {"expression": "(window.__META_ADS_GQL_RESPONSES || []).length", "returnByValue": True},
                            )
                            cur_cnt = int(cnt_ev.get("result", {}).get("value") or 0)
                            if cur_cnt > seen_gql:
                                while seen_gql < cur_cnt:
                                    item_ev = await send_cmd(
                                        "Runtime.evaluate",
                                        {"expression": f"window.__META_ADS_GQL_RESPONSES[{seen_gql}]", "returnByValue": True},
                                    )
                                    raw_payload = item_ev.get("result", {}).get("value") or ""
                                    seen_gql += 1
                                    for line in raw_payload.splitlines():
                                        line = line.strip()
                                        if line.startswith("for (;;);"):
                                            line = line[len("for (;;);"):].strip()
                                        if not line:
                                            continue
                                        try:
                                            obj = json.loads(line)
                                            for c in _walk_find(obj, "search_results_connection"):
                                                connections.append(c)
                                                has_next = bool(c.get("page_info", {}).get("has_next_page"))
                                                got_page = True
                                            for dl in _walk_find(obj, "deeplink_ad_archive"):
                                                deeplinks.append(dl)
                                                got_page = True
                                        except Exception:
                                            pass
                                break
                        if got_page:
                            idle_rounds = 0
                        else:
                            idle_rounds += 1
            finally:
                reader_task.cancel()

        seen_keys: set = set()
        ad_records: List[Dict[str, Any]] = []
        for dl in deeplinks:
            if isinstance(dl, dict):
                _extract_ad_records_from_collated([dl], seen_keys, ad_records)
        for conn in connections:
            for edge in conn.get("edges") or []:
                node = edge.get("node") if isinstance(edge, dict) else None
                if isinstance(node, dict):
                    collated = node.get("collated_results") or []
                    if isinstance(collated, list):
                        _extract_ad_records_from_collated(collated, seen_keys, ad_records)

        return {
            "records": ad_records,
            "total_reported": total_reported,
            "pages_fetched": len(connections),
        }
    finally:
        try:
            proc.kill()
        except Exception:
            pass
        shutil.rmtree(user_data_dir, ignore_errors=True)


class MetaAdsProvider:
    """Thread-safe caching adapter for Meta Ad Library URLs."""

    def __init__(self, base_dir: str, assign_job_fn: Any = None) -> None:
        self.base_dir = base_dir
        self.assign_job_fn = assign_job_fn
        self._cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._lock = threading.Lock()
        self._cache_ttl = 900.0  # 15 minutes

    @staticmethod
    def is_supported_url(url: str) -> bool:
        return is_meta_ad_library_url(url)

    @staticmethod
    def _derive_collection_id(url: str) -> Tuple[str, str]:
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        ad_id = (qs.get("id") or [""])[0].strip()
        if ad_id:
            return f"ad_{ad_id}", "single_ad"
        page_id = (qs.get("view_all_page_id") or [""])[0].strip()
        q_kw = (qs.get("q") or [""])[0].strip()
        digest = hashlib.md5(url.encode("utf-8")).hexdigest()[:8]
        if page_id:
            return f"page_{page_id}_{digest}", "page_ads"
        if q_kw:
            safe_q = re.sub(r"[^A-Za-z0-9]+", "_", q_kw).strip("_")[:24] or "search"
            return f"kw_{safe_q}_{digest}", "keyword_ads"
        return f"adlib_{digest}", "library"

    def scan_url(self, raw_url: str, *, force_refresh: bool = False) -> Dict[str, Any]:
        target_url = raw_url.strip()
        if not target_url.startswith(("http://", "https://")):
            target_url = "https://" + target_url

        collection_id, mode = self._derive_collection_id(target_url)
        now = time.time()

        with self._lock:
            cached = self._cache.get(collection_id) or self._cache.get(target_url)
            if cached and not force_refresh and (now - cached[0] < self._cache_ttl):
                return cached[1]

        scrape_data = asyncio.run(
            _scrape_meta_ad_library_cdp(
                target_url=target_url,
                base_dir=self.base_dir,
                assign_job_fn=self.assign_job_fn,
            )
        )
        records = scrape_data.get("records", [])
        if not records:
            raise RuntimeError("No downloadable video ads found at this Meta Ad Library URL.")

        first = records[0]
        page_name = first.get("page_name") or "Meta Ad Library"
        page_id = first.get("page_id") or ""
        cover = first.get("thumbnail") or first.get("page_pic") or ""

        if mode == "single_ad":
            ad_arch = first.get("ad_archive_id") or collection_id
            title = f"{page_name} - Ad {ad_arch}"
            description = first.get("description") or first.get("title") or f"Meta Ad Library ID: {ad_arch}"
        else:
            title = f"{page_name} (Meta Ad Library)"
            description = (
                f"Advertiser Page ID: {page_id} • Extracted {len(records)} video ad(s) "
                f"across {scrape_data.get('pages_fetched', 1)} Ad Library page(s)."
            )

        episodes = []
        for ep_idx, rec in enumerate(records, start=1):
            arch_id = rec.get("ad_archive_id") or str(ep_idx)
            ep_title = f"[ID {arch_id}] {rec.get('title') or f'Video Ad {ep_idx}'}"
            episodes.append({
                "ep": ep_idx,
                "title": ep_title,
                "ad_archive_id": arch_id,
                "quality": rec.get("quality", "HD"),
                "url": rec["video_url"],
                "thumbnail": rec.get("thumbnail", ""),
                "vid": arch_id,
            })

        result = {
            "id": collection_id,
            "slug": target_url,
            "provider": "meta_ads",
            "subdomain": "meta_ads",
            "title": title,
            "cover": cover,
            "description": description,
            "final_url": target_url,
            "episodes_count": len(episodes),
            "episodes": episodes,
        }

        with self._lock:
            self._cache[collection_id] = (time.time(), result)
            self._cache[target_url] = (time.time(), result)

        return result

    def resolve_episode_stream(self, show_id: str, episode_index: int, target_url: Optional[str] = None) -> Dict[str, Any]:
        lookup_url = target_url if (target_url and target_url.startswith("http")) else ""
        item = None
        with self._lock:
            cached = self._cache.get(show_id) or (self._cache.get(lookup_url) if lookup_url else None)
            if cached and (time.time() - cached[0] < self._cache_ttl):
                item = cached[1]

        if not item:
            if not lookup_url:
                raise RuntimeError("Meta Ad Library URL context expired; please re-search the Ad Library link.")
            item = self.scan_url(lookup_url, force_refresh=True)

        episodes = item.get("episodes", [])
        target_ep = next((e for e in episodes if int(e.get("ep", 0)) == int(episode_index)), None)
        if not target_ep or not target_ep.get("url"):
            raise RuntimeError(f"Video stream not found for Ad #{episode_index}.")

        return {
            "stream_url": target_ep["url"],
            "is_hls": ".m3u8" in target_ep["url"].lower(),
            "ad_archive_id": target_ep.get("ad_archive_id", ""),
            "title": target_ep.get("title", ""),
        }
