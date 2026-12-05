import sys, os

# Resolve the application root directory reliably across unpackaged, zipped (app.zip), or frozen environments
if hasattr(sys, '_MEIPASS'):
    BASE_DIR = sys._MEIPASS
elif os.path.exists(os.path.join(os.getcwd(), "index.html")) or os.path.exists(os.path.join(os.getcwd(), "app.zip")):
    BASE_DIR = os.getcwd()
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    while BASE_DIR and (not os.path.isdir(BASE_DIR) or os.path.basename(BASE_DIR) in ('__pycache__', 'app.zip')):
        prev_dir = BASE_DIR
        BASE_DIR = os.path.dirname(BASE_DIR)
        if BASE_DIR == prev_dir:
            break
    if not BASE_DIR or not os.path.isdir(BASE_DIR):
        BASE_DIR = os.getcwd()

if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)
_app_zip_path = os.path.join(BASE_DIR, "app.zip")
if os.path.exists(_app_zip_path) and _app_zip_path not in sys.path:
    sys.path.append(_app_zip_path)

_log_file = os.path.join(BASE_DIR, "server.log")
if sys.stdout is None:
    try:
        sys.stdout = open(_log_file, "a", encoding="utf-8", buffering=1)
    except Exception:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    try:
        sys.stderr = open(_log_file, "a", encoding="utf-8", buffering=1)
    except Exception:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")

def _handle_uncaught_exception(exc_type, exc_value, exc_traceback):
    import traceback
    err = "".join(traceback.format_exception(exc_type, exc_value, exc_traceback))
    try:
        with open(_log_file, "a", encoding="utf-8") as f:
            f.write(f"\n[CRITICAL ERROR]: {err}\n")
    except Exception:
        pass
    sys.__excepthook__(exc_type, exc_value, exc_traceback)

sys.excepthook = _handle_uncaught_exception

import asyncio
import uvicorn
from typing import Optional, List
import re
import json
import base64
import hashlib
import shutil
import subprocess
from urllib.parse import urlparse, parse_qs, unquote
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, BackgroundTasks, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from curl_cffi import requests
from bs4 import BeautifulSoup
from pydantic import BaseModel
import dotenv
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives import padding as crypto_padding
from cryptography.hazmat.backends import default_backend

# Load .env reliably from BASE_DIR
env_file = os.path.join(BASE_DIR, ".env")
if os.path.exists(env_file):
    dotenv.load_dotenv(env_file, override=True)
else:
    dotenv.load_dotenv(override=True)

try:
    import ai_pipeline
except ImportError:
    ai_pipeline = None

# Update ai_pipeline with env if exists
if ai_pipeline:
    if os.environ.get("GEMINI_API_KEY"):
        ai_pipeline.GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY").strip()
    if os.environ.get("STABILITY_API_KEY"):
        ai_pipeline.STABILITY_API_KEY = os.environ.get("STABILITY_API_KEY").strip()

def get_ffmpeg_bin() -> str:
    local_bin = os.path.join(BASE_DIR, "bin", "ffmpeg.exe")
    if os.path.exists(local_bin):
        return local_bin
    sys_bin = shutil.which("ffmpeg")
    if sys_bin:
        return sys_bin
    return "ffmpeg"

def get_ytdlp_cmd() -> list:
    local_py = os.path.join(BASE_DIR, "python311", "python.exe")
    if os.path.exists(local_py):
        return [local_py, "-m", "yt_dlp"]
    local_script = os.path.join(BASE_DIR, "python311", "Scripts", "yt-dlp.exe")
    if os.path.exists(local_script):
        return [local_script]
    local_bin = os.path.join(BASE_DIR, "bin", "yt-dlp.exe")
    if os.path.exists(local_bin):
        return [local_bin]
    try:
        import yt_dlp
        return [sys.executable, "-m", "yt_dlp"]
    except ImportError:
        pass
    sys_bin = shutil.which("yt-dlp")
    if sys_bin:
        return [sys_bin]
    return [sys.executable, "-m", "yt_dlp"]

# Geo-blocking bypass for Tencent Video
QQ_PROXY_URL = "http://127.0.0.1:10809" # Auto-managed by update_proxy.py and mihomo
QQ_PROXIES = {"http": QQ_PROXY_URL, "https": QQ_PROXY_URL} if QQ_PROXY_URL else None

_SHARED_API_SESSION = None

def get_shared_session():
    global _SHARED_API_SESSION
    if _SHARED_API_SESSION is None:
        import requests as std_requests
        from requests.adapters import HTTPAdapter
        from urllib3.util.retry import Retry
        _SHARED_API_SESSION = std_requests.Session()
        retries = Retry(total=3, backoff_factor=0.2, status_forcelist=[500, 502, 503, 504])
        adapter = HTTPAdapter(pool_connections=50, pool_maxsize=50, max_retries=retries)
        _SHARED_API_SESSION.mount("https://", adapter)
        _SHARED_API_SESSION.mount("http://", adapter)
    return _SHARED_API_SESSION

from contextlib import asynccontextmanager
import urllib.request
import yaml
import atexit
import signal

# ---------------------------------------------------------------------------
# Windows Process Lifetime & Kernel Job Object Management
# Guarantees child daemons (mihomo.exe, flaresolverr.exe) terminate on exit
# ---------------------------------------------------------------------------
_global_windows_job_handle = None

def init_windows_job_object():
    global _global_windows_job_handle
    if os.name != 'nt':
        return
    try:
        import ctypes
        from ctypes import wintypes

        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
        JobObjectExtendedLimitInformation = 9

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ('ReadOperationCount', ctypes.c_uint64),
                ('WriteOperationCount', ctypes.c_uint64),
                ('OtherOperationCount', ctypes.c_uint64),
                ('ReadTransferCount', ctypes.c_uint64),
                ('WriteTransferCount', ctypes.c_uint64),
                ('OtherTransferCount', ctypes.c_uint64),
            ]

        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ('PerProcessUserTimeLimit', wintypes.LARGE_INTEGER),
                ('PerJobUserTimeLimit', wintypes.LARGE_INTEGER),
                ('LimitFlags', wintypes.DWORD),
                ('MinimumWorkingSetSize', ctypes.c_size_t),
                ('MaximumWorkingSetSize', ctypes.c_size_t),
                ('ActiveProcessLimit', wintypes.DWORD),
                ('Affinity', ctypes.c_size_t),
                ('PriorityClass', wintypes.DWORD),
                ('SchedulingClass', wintypes.DWORD),
            ]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ('BasicLimitInformation', JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ('IoInfo', IO_COUNTERS),
                ('ProcessMemoryLimit', ctypes.c_size_t),
                ('JobMemoryLimit', ctypes.c_size_t),
                ('PeakProcessMemoryLimit', ctypes.c_size_t),
                ('PeakJobMemoryLimit', ctypes.c_size_t),
            ]

        kernel32 = ctypes.windll.kernel32
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return

        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        res = kernel32.SetInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info)
        )
        if res:
            _global_windows_job_handle = job
    except Exception as e:
        print(f"Warning: Failed to initialize Windows Job Object: {e}")

def assign_subprocess_to_job(proc):
    global _global_windows_job_handle
    if os.name != 'nt' or not _global_windows_job_handle or not proc:
        return
    try:
        import ctypes
        handle = getattr(proc, '_handle', None)
        if not handle and hasattr(proc, 'pid'):
            PROCESS_ALL_ACCESS = 0x1F0FFF
            handle = ctypes.windll.kernel32.OpenProcess(PROCESS_ALL_ACCESS, False, proc.pid)
        if handle:
            ctypes.windll.kernel32.AssignProcessToJobObject(_global_windows_job_handle, handle)
    except Exception:
        pass

init_windows_job_object()

mihomo_process = None

def cleanup_all_daemons():
    global mihomo_process
    if mihomo_process:
        try:
            mihomo_process.terminate()
            mihomo_process.wait(timeout=1)
        except Exception:
            try:
                mihomo_process.kill()
            except Exception:
                pass
        mihomo_process = None
    if os.name == 'nt':
        try:
            subprocess.run(["taskkill", "/F", "/IM", "mihomo.exe", "/T"], capture_output=True, creationflags=0x08000000)
            subprocess.run(["taskkill", "/F", "/IM", "flaresolverr.exe", "/T"], capture_output=True, creationflags=0x08000000)
        except Exception:
            pass

def cleanup_proxy_daemon():
    cleanup_all_daemons()

atexit.register(cleanup_all_daemons)

if os.name == 'nt':
    try:
        import ctypes
        PHANDLER_ROUTINE = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_ulong)
        def _console_ctrl_handler(dwCtrlType):
            cleanup_all_daemons()
            return False
        _global_handler_ref = PHANDLER_ROUTINE(_console_ctrl_handler)
        ctypes.windll.kernel32.SetConsoleCtrlHandler(_global_handler_ref, True)
    except Exception:
        pass

def _sig_handler(signum, frame):
    cleanup_all_daemons()
    sys.exit(0)

try:
    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)
    if hasattr(signal, 'SIGBREAK'):
        signal.signal(signal.SIGBREAK, _sig_handler)
except Exception:
    pass

def setup_proxy_daemon():
    global mihomo_process
    print("Fetching proxy subscription...")
    url = "https://raw.githubusercontent.com/ermaozi/get_subscribe/main/subscribe/clash.yml"
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=15) as res:
            content = res.read().decode('utf-8')
        data = yaml.safe_load(content)
        valid_proxies = [p for p in data.get('proxies', []) if any(x in p.get('name', '').upper() for x in ['CN', 'CHINA', '中国']) and '->' not in p.get('name', '') and not any(x in p.get('name', '').upper() for x in ['HK', 'TW', 'SG', 'KR', 'US', 'JP', 'UK', 'DE', 'FR', 'NL', '香港', '台湾', '新加坡'])]
        if not valid_proxies:
            valid_proxies = data.get('proxies', [])
        
        config = {
            'port': 10809,
            'socks-port': 10808,
            'allow-lan': False,
            'mode': 'rule',
            'log-level': 'warning',
            'proxies': valid_proxies,
            'proxy-groups': [{'name': 'PROXY', 'type': 'url-test', 'proxies': [p['name'] for p in valid_proxies], 'url': 'http://www.baidu.com', 'interval': 300, 'tolerance': 50}],
            'rules': ['MATCH,PROXY']
        }
        
        bin_dir = os.path.join(BASE_DIR, 'bin')
        config_path = os.path.join(bin_dir, 'config.yaml')
        os.makedirs(bin_dir, exist_ok=True)
        with open(config_path, 'w', encoding='utf-8') as f:
            yaml.dump(config, f, allow_unicode=True)
            
        mihomo_exe = os.path.join(bin_dir, 'mihomo.exe')
        subprocess.run(["taskkill", "/F", "/IM", "mihomo.exe", "/T"], capture_output=True, creationflags=0x08000000 if os.name == 'nt' else 0)
        
        if os.path.exists(mihomo_exe):
            print("Starting mihomo proxy daemon...")
            creationflags = 0x08000000 if os.name == 'nt' else 0 # CREATE_NO_WINDOW
            mihomo_process = subprocess.Popen([mihomo_exe, "-d", bin_dir, "-f", config_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=creationflags)
            assign_subprocess_to_job(mihomo_process)
    except Exception as e:
        print(f"Failed to setup proxy: {e}")

def generate_bytedance_signatures(params: str, aid: int, data: str = None, sec_device_id: str = "") -> dict:
    import time
    from random import choice
    from signer import md5, ladon, argus, gorgon
    
    license_id = 1611921764
    sdk_version_str = 'v04.04.05-ov-android'
    sdk_version = 134744640
    platform = 0
    cookie = ''

    x_ss_stub = md5(data.encode()).hexdigest() if data else None
    ticket = time.time()
    unix = int(ticket)
    trace = (
        str("%x" % (round(ticket * 1000) & 0xffffffff))
        + "10"
        + "".join(choice('0123456789abcdef') for _ in range(16))
        if not sec_device_id
        else hex(int(sec_device_id))[2:]
        + "".join(choice('0123456789abcdef') for _ in range(2))
        + "0"
        + hex(int(aid))[2:]
    )

    result = {
        'x-argus': argus.Argus.get_sign(
            params, x_ss_stub, unix,
            platform=platform,
            aid=aid,
            license_id=license_id,
            sec_device_id=sec_device_id,
            sdk_version=sdk_version_str,
            sdk_version_int=sdk_version
        ),
        'x-ladon': ladon.Ladon.encrypt(unix, license_id, aid),
        'x-gorgon': gorgon.get_xgorgon(
            params=params, ticket=ticket, data=data if data else "", cookie=cookie
        ),
        'x-khronos': str(unix),
        'x-ss-req-ticket': str(time.time()).replace(".", "")[:13],
        'x-tt-trace-id': f"00-{trace}-{trace[:16]}-01",
        'x-ss-stub': x_ss_stub.upper() if data else None
    }
    return result

@asynccontextmanager
async def lifespan(app: FastAPI):
    global main_loop
    main_loop = asyncio.get_running_loop()
    import threading
    threading.Thread(target=setup_proxy_daemon, daemon=True).start()
    threading.Thread(target=ensure_flaresolverr_running, daemon=True).start()
    yield
    cleanup_proxy_daemon()

# License check removed - Free Edition
app = FastAPI(lifespan=lifespan)

from fastapi.middleware.cors import CORSMiddleware

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Mount static files (we will write frontend index.html/style.css/app.js to this directory)
# First we check if they exist or will be written shortly
app.mount("/static", StaticFiles(directory=BASE_DIR), name="static")

# ==============================================================================
# SELF-UPDATE ENGINE & VERSION MANAGEMENT
# ==============================================================================
APP_VERSION = "18.4.0"
VERSION_FILE = os.path.join(BASE_DIR, "version.json")
DEFAULT_UPDATE_MANIFEST_URL = os.environ.get(
    "UPDATE_MANIFEST_URL",
    "https://raw.githubusercontent.com/dylyden/download-short-film/main/version.json"
)

def get_local_version_info() -> dict:
    info = {
        "version": APP_VERSION,
        "manifest_url": os.environ.get("UPDATE_MANIFEST_URL", DEFAULT_UPDATE_MANIFEST_URL),
        "updated_at": ""
    }
    if os.path.exists(VERSION_FILE):
        try:
            with open(VERSION_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
                if isinstance(saved, dict):
                    if saved.get("version"):
                        info["version"] = str(saved["version"])
                    if saved.get("manifest_url") is not None:
                        info["manifest_url"] = str(saved["manifest_url"])
                    if saved.get("updated_at"):
                        info["updated_at"] = str(saved["updated_at"])
        except Exception:
            pass
    return info

def parse_semver_tuple(v_str: str) -> tuple:
    m = re.search(r'(\d+(?:\.\d+)*)', str(v_str or "0.0.0"))
    cleaned = m.group(1) if m else "0.0.0"
    parts = [int(p) for p in cleaned.split('.') if p.isdigit()]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:4])

def _infer_github_archive_url(url_str: str) -> str:
    raw_m = re.match(r'^https?://raw\.githubusercontent\.com/([^/]+)/([^/]+)/([^/]+)/', str(url_str or "").strip())
    if raw_m:
        owner, repo, branch = raw_m.group(1), raw_m.group(2), raw_m.group(3)
        return f"https://github.com/{owner}/{repo}/archive/refs/heads/{branch}.zip"
    gh_m = re.match(r'^https?://github\.com/([^/]+)/([^/]+?)(?:\.git|/.*)?$', str(url_str or "").strip())
    if gh_m:
        owner, repo = gh_m.group(1), gh_m.group(2)
        return f"https://github.com/{owner}/{repo}/archive/refs/heads/main.zip"
    return ""

def rebuild_local_app_zip():
    import zipfile
    import py_compile
    import zipimport
    zip_path = os.path.join(BASE_DIR, "app.zip")
    if not os.path.exists(zip_path):
        return
    tmp_pyc = os.path.join(BASE_DIR, "_server_compiled_tmp.pyc")
    tmp_ts_pyc = os.path.join(BASE_DIR, "_ts_provider_compiled_tmp.pyc")
    tmp_meta_pyc = os.path.join(BASE_DIR, "_meta_ads_provider_compiled_tmp.pyc")
    tmp_hg5_pyc = os.path.join(BASE_DIR, "_hongguo_v5_provider_compiled_tmp.pyc")
    try:
        py_compile.compile(os.path.join(BASE_DIR, "server.py"), cfile=tmp_pyc, doraise=True)
        ts_src = os.path.join(BASE_DIR, "toonspace_provider.py")
        has_ts = os.path.exists(ts_src)
        if has_ts:
            py_compile.compile(ts_src, cfile=tmp_ts_pyc, doraise=True)
        meta_src = os.path.join(BASE_DIR, "meta_ads_provider.py")
        has_meta = os.path.exists(meta_src)
        if has_meta:
            py_compile.compile(meta_src, cfile=tmp_meta_pyc, doraise=True)
        hg5_src = os.path.join(BASE_DIR, "hongguo_v5_provider.py")
        has_hg5 = os.path.exists(hg5_src)
        if has_hg5:
            py_compile.compile(hg5_src, cfile=tmp_hg5_pyc, doraise=True)
        with zipfile.ZipFile(zip_path, 'r') as zin:
            retained_skip = {'server.pyc', 'license_manager.pyc'}
            if has_ts and os.path.exists(tmp_ts_pyc):
                retained_skip.add('toonspace_provider.pyc')
            if has_meta and os.path.exists(tmp_meta_pyc):
                retained_skip.add('meta_ads_provider.pyc')
            if has_hg5 and os.path.exists(tmp_hg5_pyc):
                retained_skip.add('hongguo_v5_provider.pyc')
            items = [(item, zin.read(item.filename)) for item in zin.infolist() if item.filename not in retained_skip]
        with open(tmp_pyc, 'rb') as pf:
            server_pyc_bytes = pf.read()
        ts_pyc_bytes = None
        if has_ts and os.path.exists(tmp_ts_pyc):
            with open(tmp_ts_pyc, 'rb') as tf:
                ts_pyc_bytes = tf.read()
        meta_pyc_bytes = None
        if has_meta and os.path.exists(tmp_meta_pyc):
            with open(tmp_meta_pyc, 'rb') as mf:
                meta_pyc_bytes = mf.read()
        hg5_pyc_bytes = None
        if has_hg5 and os.path.exists(tmp_hg5_pyc):
            with open(tmp_hg5_pyc, 'rb') as hf:
                hg5_pyc_bytes = hf.read()
        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zout:
            for item, data in items:
                zout.writestr(item, data)
            zout.writestr('server.pyc', server_pyc_bytes)
            if ts_pyc_bytes is not None:
                zout.writestr('toonspace_provider.pyc', ts_pyc_bytes)
            if meta_pyc_bytes is not None:
                zout.writestr('meta_ads_provider.pyc', meta_pyc_bytes)
            if hg5_pyc_bytes is not None:
                zout.writestr('hongguo_v5_provider.pyc', hg5_pyc_bytes)
        if hasattr(zipimport, '_zip_directory_cache'):
            zipimport._zip_directory_cache.clear()
    except Exception as e:
        print(f"Warning: app.zip sync failed: {e}")
    finally:
        for p in (tmp_pyc, tmp_ts_pyc, tmp_meta_pyc, tmp_hg5_pyc):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except Exception:
                    pass

class UpdateCheckRequest(BaseModel):
    manifest_url: Optional[str] = None

class ApplyUpdateRequest(BaseModel):
    manifest_url: Optional[str] = None
    download_url: Optional[str] = None
    target_version: Optional[str] = None
    update_deps: bool = True

@app.get("/api/license/status")
async def get_license_status():
    return {
        "licensed": True,
        "machine_id": "FREE-EDITION",
        "expiry": "LIFETIME",
        "customer": "Free Edition"
    }

@app.get("/api/update/status")
async def get_update_status():
    info = get_local_version_info()
    ytdlp_ver = "unknown"
    try:
        cmd = get_ytdlp_cmd() + ["--version"]
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            creationflags=0x08000000 if os.name == 'nt' else 0
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
        if stdout:
            ytdlp_ver = stdout.decode('utf-8', errors='ignore').strip()
    except Exception:
        pass
    return {
        "status": "ok",
        "current_version": info["version"],
        "manifest_url": info["manifest_url"],
        "updated_at": info["updated_at"],
        "ytdlp_version": ytdlp_ver
    }

@app.post("/api/update/check")
async def check_for_updates(req: UpdateCheckRequest):
    info = get_local_version_info()
    current_ver = info["version"]
    manifest_url = (req.manifest_url if req.manifest_url is not None else info["manifest_url"]).strip()

    if req.manifest_url is not None:
        os.environ["UPDATE_MANIFEST_URL"] = manifest_url
        try:
            with open(VERSION_FILE, "w", encoding="utf-8") as f:
                json.dump({
                    "version": current_ver,
                    "manifest_url": manifest_url,
                    "updated_at": info.get("updated_at", "")
                }, f, indent=2)
        except Exception:
            pass

    if not manifest_url:
        return {
            "status": "ok",
            "current_version": current_ver,
            "latest_version": current_ver,
            "update_available": False,
            "changelog": "No remote manifest URL configured. Core engine & yt-dlp update is ready.",
            "download_url": ""
        }

    check_url = manifest_url
    gh_match = re.match(r'^https?://github\.com/([^/]+)/([^/]+?)(?:\.git|/.*)?$', check_url)
    if gh_match and "raw.githubusercontent.com" not in check_url and "/releases/" not in check_url:
        owner, repo = gh_match.group(1), gh_match.group(2)
        check_url = f"https://raw.githubusercontent.com/{owner}/{repo}/main/version.json"

    def _fetch_manifest(url: str):
        session = get_shared_session()
        resp = session.get(url, timeout=10, headers={"Cache-Control": "no-cache", "User-Agent": "DownloadShortFilm-Updater/18.0"})
        resp.raise_for_status()
        return resp.json()

    try:
        remote_data = await asyncio.to_thread(_fetch_manifest, check_url)
        latest_ver = str(remote_data.get("version") or remote_data.get("tag_name") or current_ver).lstrip('vV')
        download_url = str(remote_data.get("download_url") or remote_data.get("zipball_url") or "")
        files_map = remote_data.get("files") if isinstance(remote_data.get("files"), dict) else {}
        if not download_url and not files_map:
            download_url = _infer_github_archive_url(check_url) or _infer_github_archive_url(manifest_url)
        changelog = str(remote_data.get("changelog") or remote_data.get("body") or "Bug fixes, extractor patches, and performance improvements.")
        has_update = parse_semver_tuple(latest_ver) > parse_semver_tuple(current_ver)
        return {
            "status": "ok",
            "current_version": current_ver,
            "latest_version": latest_ver,
            "update_available": has_update,
            "download_url": download_url,
            "files": files_map,
            "changelog": changelog,
            "manifest_url": manifest_url
        }
    except Exception as e:
        return {
            "status": "warning",
            "current_version": current_ver,
            "latest_version": current_ver,
            "update_available": False,
            "manifest_url": manifest_url,
            "message": f"Remote manifest unreachable ({str(e)}). You can still run Local Engine & Extractor Update or provide a custom Update ZIP/Manifest URL."
        }

@app.post("/api/update/apply")
async def apply_system_update(req: ApplyUpdateRequest):
    import tempfile
    import zipfile
    import time

    info = get_local_version_info()
    manifest_url = (req.manifest_url if req.manifest_url is not None else info["manifest_url"]).strip()
    direct_url = (req.download_url or "").strip()
    target_ver = (req.target_version or "").strip()
    steps_log = []
    updated_files = []

    await broadcast_status({"type": "update_progress", "percent": 10, "message": "Preparing update environment..."})

    files_to_fetch = {}
    zip_download_url = ""

    if direct_url.endswith(".zip") or "/archive/" in direct_url or "zipball" in direct_url:
        zip_download_url = direct_url
    elif direct_url.endswith(".json"):
        manifest_url = direct_url
    elif direct_url.startswith("http"):
        gh_m = re.match(r'^https?://github\.com/([^/]+)/([^/]+?)(?:\.git|/.*)?$', direct_url)
        if gh_m:
            owner, repo = gh_m.group(1), gh_m.group(2)
            zip_download_url = f"https://github.com/{owner}/{repo}/archive/refs/heads/main.zip"
        else:
            zip_download_url = direct_url

    if not zip_download_url and manifest_url:
        check_url = manifest_url
        gh_match = re.match(r'^https?://github\.com/([^/]+)/([^/]+?)(?:\.git|/.*)?$', check_url)
        if gh_match and "raw.githubusercontent.com" not in check_url:
            owner, repo = gh_match.group(1), gh_match.group(2)
            check_url = f"https://raw.githubusercontent.com/{owner}/{repo}/main/version.json"
        try:
            def _get_json(u):
                r = get_shared_session().get(u, timeout=10, headers={"Cache-Control": "no-cache"})
                r.raise_for_status()
                return r.json()
            mdata = await asyncio.to_thread(_get_json, check_url)
            if isinstance(mdata, dict):
                target_ver = target_ver or str(mdata.get("version") or "").lstrip("vV")
                zip_download_url = str(mdata.get("download_url") or "")
                if isinstance(mdata.get("files"), dict):
                    files_to_fetch = mdata["files"]
                if not zip_download_url and not files_to_fetch:
                    zip_download_url = _infer_github_archive_url(check_url) or _infer_github_archive_url(manifest_url)
        except Exception as e:
            steps_log.append(f"Remote manifest skipped: {e}")
            if not zip_download_url and not files_to_fetch:
                zip_download_url = _infer_github_archive_url(check_url) or _infer_github_archive_url(manifest_url)

    PROTECTED_NAMES = {".env", "downloads", "thumbnails", "python311", "flaresolverr_bin", "server.log"}

    if files_to_fetch:
        await broadcast_status({"type": "update_progress", "percent": 35, "message": "Downloading updated application files..."})
        def _download_individual_files():
            s = get_shared_session()
            for rel_path, file_url in files_to_fetch.items():
                clean_rel = os.path.normpath(rel_path).lstrip("\\/")
                if clean_rel.split(os.sep)[0] in PROTECTED_NAMES or ".." in clean_rel:
                    continue
                resp = s.get(file_url, timeout=30, headers={"Cache-Control": "no-cache"})
                resp.raise_for_status()
                dest_path = os.path.join(BASE_DIR, clean_rel)
                os.makedirs(os.path.dirname(dest_path) or BASE_DIR, exist_ok=True)
                if os.path.exists(dest_path):
                    shutil.copy2(dest_path, dest_path + ".bak")
                with open(dest_path, "wb") as out_f:
                    out_f.write(resp.content)
                updated_files.append(clean_rel)
        try:
            await asyncio.to_thread(_download_individual_files)
            steps_log.append(f"Updated {len(updated_files)} core file(s) from manifest.")
        except Exception as e:
            steps_log.append(f"File patch warning: {e}")

    if zip_download_url:
        await broadcast_status({"type": "update_progress", "percent": 50, "message": "Downloading update package archive..."})
        def _download_and_extract_zip():
            s = get_shared_session()
            resp = s.get(zip_download_url, timeout=60, stream=True)
            resp.raise_for_status()
            with tempfile.NamedTemporaryFile(delete=False, suffix=".zip") as tmp_f:
                for chunk in resp.iter_content(chunk_size=65536):
                    if chunk:
                        tmp_f.write(chunk)
                tmp_zip_path = tmp_f.name
            try:
                with zipfile.ZipFile(tmp_zip_path, 'r') as zf:
                    names = zf.namelist()
                    top_dirs = {n.split('/')[0] for n in names if '/' in n}
                    prefix = (list(top_dirs)[0] + '/') if len(top_dirs) == 1 and all(n.startswith(list(top_dirs)[0] + '/') for n in names if n) else ''
                    for member in zf.infolist():
                        if member.is_dir():
                            continue
                        rel_name = member.filename[len(prefix):] if prefix and member.filename.startswith(prefix) else member.filename
                        rel_name = os.path.normpath(rel_name).lstrip("\\/")
                        if not rel_name or ".." in rel_name or rel_name.split(os.sep)[0] in PROTECTED_NAMES:
                            continue
                        dest_path = os.path.join(BASE_DIR, rel_name)
                        os.makedirs(os.path.dirname(dest_path) or BASE_DIR, exist_ok=True)
                        if os.path.exists(dest_path) and rel_name in ("server.py", "app.js", "index.html", "style.css"):
                            shutil.copy2(dest_path, dest_path + ".bak")
                        with zf.open(member) as src_f, open(dest_path, "wb") as dst_f:
                            shutil.copyfileobj(src_f, dst_f)
                        updated_files.append(rel_name)
            finally:
                if os.path.exists(tmp_zip_path):
                    os.remove(tmp_zip_path)
        try:
            await asyncio.to_thread(_download_and_extract_zip)
            steps_log.append(f"Extracted {len(updated_files)} file(s) from update archive.")
        except Exception as e:
            steps_log.append(f"Archive extraction error: {e}")

    if req.update_deps:
        await broadcast_status({"type": "update_progress", "percent": 75, "message": "Updating local video extractor engine (yt-dlp)..."})
        try:
            local_py = os.path.join(BASE_DIR, "python311", "python.exe")
            py_exe = local_py if os.path.exists(local_py) else sys.executable
            proc = await asyncio.create_subprocess_exec(
                py_exe, "-m", "pip", "install", "--upgrade", "yt-dlp", "--quiet", "--disable-pip-version-check",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                creationflags=0x08000000 if os.name == 'nt' else 0
            )
            await asyncio.wait_for(proc.communicate(), timeout=45.0)
            steps_log.append("Video extractor engine (yt-dlp) updated to latest release.")
        except Exception as e:
            steps_log.append(f"Extractor engine check completed ({e}).")

    await broadcast_status({"type": "update_progress", "percent": 90, "message": "Rebuilding local runtime cache (app.zip)..."})
    await asyncio.to_thread(rebuild_local_app_zip)

    new_version = target_ver if target_ver else info["version"]
    now_str = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        with open(VERSION_FILE, "w", encoding="utf-8") as f:
            json.dump({
                "version": new_version,
                "manifest_url": manifest_url or DEFAULT_UPDATE_MANIFEST_URL,
                "updated_at": now_str
            }, f, indent=2)
    except Exception:
        pass

    await broadcast_status({"type": "update_progress", "percent": 100, "message": "Update complete!"})
    return {
        "status": "success",
        "version": new_version,
        "updated_at": now_str,
        "updated_files_count": len(updated_files),
        "steps": steps_log,
        "message": "Update completed successfully! Restart the tool or refresh your browser to load the latest changes."
    }

@app.post("/api/update/restart")
async def restart_application():
    def _do_restart():
        import time
        time.sleep(0.6)
        try:
            cleanup_all_daemons()
            local_py = os.path.join(BASE_DIR, "python311", "python.exe")
            py_exe = local_py if os.path.exists(local_py) else sys.executable
            run_script = os.path.join(BASE_DIR, "run.py")
            if os.path.exists(run_script):
                subprocess.Popen([py_exe, run_script], cwd=BASE_DIR, creationflags=0x08000000 if os.name == 'nt' else 0)
            else:
                subprocess.Popen([py_exe, os.path.join(BASE_DIR, "server.py")], cwd=BASE_DIR, creationflags=0x08000000 if os.name == 'nt' else 0)
        except Exception as e:
            print(f"Restart error: {e}")
        finally:
            os._exit(0)
    threading.Thread(target=_do_restart, daemon=True).start()
    return {"status": "restarting"}


import signal
import threading
AUTO_SHUTDOWN_PC = False

class AutoShutdownRequest(BaseModel):
    enabled: bool

@app.post("/api/auto_shutdown")
async def toggle_auto_shutdown(req: AutoShutdownRequest):
    global AUTO_SHUTDOWN_PC
    AUTO_SHUTDOWN_PC = req.enabled
    print(f"Auto Shutdown PC set to: {AUTO_SHUTDOWN_PC}")
    return {"status": "success", "enabled": AUTO_SHUTDOWN_PC}

@app.get("/api/auto_shutdown")
async def get_auto_shutdown():
    return {"status": "success", "enabled": AUTO_SHUTDOWN_PC}

@app.post("/api/shutdown")
async def shutdown():
    def _shutdown():
        try:
            cleanup_all_daemons()
            os.kill(os.getpid(), signal.SIGINT)
        except Exception:
            cleanup_all_daemons()
            os._exit(0)
    threading.Timer(0.5, _shutdown).start()
    return {"status": "shutting_down"}

SUBDOMAINS = [
    "flickreels", "dramabox", "goodshort", "netshort", "reelshort",
    "dramawave", "shortmax", "stardusttv", "flextv",
    "starshort", "dramabite", "dramapops",
    "microdrama", "shortwave", "moboreels", "reelfren", "dramanova", "fanqie", "qqvideo", "vibeshort", "hongguo", "dramaora", "toonspace"
]

# Associated Toon.Space Security Audit Scope Infrastructure Hosts (v0.9.90 - master)
TOONSPACE_SCOPE_CONFIG = {
    "primary_target": "https://toon.space/",
    "api_host": "https://master.toonspace.io",
    "cdn_edge_host": "https://toonspace-static.fra1.cdn.digitaloceanspaces.com",
    "storage_origin_host": "https://toonspace-static.fra1.digitaloceanspaces.com",
}

from toonspace_provider import (
    ToonSpaceProvider,
    ToonSpaceError,
    ToonSpaceURLValidationError,
    ToonSpaceAPIError,
    ToonSpaceDownloadError,
    build_media_download_headers,
    classify_http_download_failure,
    extract_toonspace_auth_headers,
)
from meta_ads_provider import MetaAdsProvider
from hongguo_v5_provider import HongguoV5Client, fetch_full_series_detail

TOONSPACE_PROVIDER = ToonSpaceProvider.from_env(
    http_get=lambda url, headers=None, timeout=20: get_shared_session().get(url, headers=headers, timeout=timeout)
)


def _cookie_looks_like_toonspace_session(cookie_str: str) -> bool:
    lower = (cookie_str or "").lower()
    if any(tok in lower for tok in ("_ts_token", "toonspace", "bearer ", '"jwt"', '"token"')):
        return True
    parsed = extract_toonspace_auth_headers({"Cookie": cookie_str})
    return bool(parsed.get("Authorization"))


def build_toonspace_auth_headers(request_headers=None, *, from_http_request: bool = False) -> dict:
    incoming = dict(request_headers or {})
    explicit_auth = ""
    explicit_session = ""
    explicit_ua = ""
    incoming_cookie = ""

    for raw_k, raw_v in incoming.items():
        if not isinstance(raw_k, str) or raw_v is None:
            continue
        k_low = raw_k.strip().lower()
        v_str = str(raw_v).strip()
        if not v_str:
            continue
        if k_low in ("authorization", "x-toonspace-authorization"):
            explicit_auth = v_str
        elif k_low in ("x-toonspace-session", "x-toonspace-cookie"):
            explicit_session = v_str
        elif k_low == "cookie":
            incoming_cookie = v_str
        elif k_low == "x-toonspace-user-agent":
            explicit_ua = v_str

    configured_session = (SUBDOMAIN_COOKIES.get("toonspace") or "").strip()
    configured_ua = (SUBDOMAIN_USER_AGENTS.get("toonspace") or "").strip()

    seed: dict = {}
    if explicit_auth:
        seed["Authorization"] = explicit_auth
    if explicit_session:
        seed["X-ToonSpace-Session"] = explicit_session
    elif configured_session:
        seed["X-ToonSpace-Session"] = configured_session
    elif incoming_cookie and (not from_http_request or _cookie_looks_like_toonspace_session(incoming_cookie)):
        seed["Cookie"] = incoming_cookie

    if explicit_ua or configured_ua:
        seed["X-ToonSpace-User-Agent"] = explicit_ua or configured_ua

    return extract_toonspace_auth_headers(seed)
META_ADS_PROVIDER = MetaAdsProvider(BASE_DIR, assign_job_fn=assign_subprocess_to_job)
HONGGUO_V5_CLIENT = HongguoV5Client(BASE_DIR)

# ==============================================================================
# FANQIE / DOUYIN ISOLATED EXTRACTOR MODULE (Domain Isolation Enforced)
# ==============================================================================

def extract_url_from_text(text: str) -> str:
    if not text:
        return ""
    match = re.search(r'https?://[^\s]+', text)
    if match:
        return match.group(0)
    return text.strip()

def _generate_shortlink_homoglyph_candidates(url: str) -> list[str]:
    """
    Generates bounded single-character confusable candidates (l <-> I, 0 <-> O)
    for /s/<token> shortlinks when an OCR/font-transcribed link returns 404.
    """
    m = re.match(
        r'^(https?://(?:[a-z0-9-]+\.)?(?:novelquickapp\.com|changdunovel\.com|fqnovel\.com)/s/)([A-Za-z0-9_-]+)(/?.*)$',
        url.strip(),
        re.IGNORECASE,
    )
    if not m:
        return []
    prefix, token, suffix = m.group(1), m.group(2), m.group(3)
    swaps = {"l": "I", "I": "l", "0": "O", "O": "0"}
    candidates = []
    for idx, ch in enumerate(token):
        if ch in swaps:
            cand_tok = token[:idx] + swaps[ch] + token[idx + 1:]
            candidates.append(f"{prefix}{cand_tok}{suffix}")
            if len(candidates) >= 12:
                break
    return candidates

def _response_is_shortlink_not_found(status_code: int, body_text: str) -> bool:
    if status_code in (404, 410):
        return True
    stripped = (body_text or "").strip()
    if len(stripped) < 256 and '"404 not found"' in stripped.lower():
        return True
    return False

def resolve_redirected_url(url: str) -> str:
    ua_headers = {
        "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1"
    }
    try:
        r = requests.get(url, allow_redirects=True, impersonate="chrome", headers=ua_headers, timeout=15)
        if r.url.rstrip("/") == url.strip().rstrip("/") and _response_is_shortlink_not_found(r.status_code, r.text):
            sess = get_shared_session()
            for cand_url in _generate_shortlink_homoglyph_candidates(url):
                try:
                    probe = sess.get(cand_url, headers=ua_headers, allow_redirects=False, timeout=6)
                    if probe.status_code in (301, 302, 303, 307, 308) and probe.headers.get("Location"):
                        resolved = requests.get(cand_url, allow_redirects=True, impersonate="chrome", headers=ua_headers, timeout=15)
                        if not _response_is_shortlink_not_found(resolved.status_code, resolved.text):
                            print(f"[Fanqie] Shortlink homoglyph disambiguated: {url} -> {cand_url} -> {resolved.url[:120]}")
                            return resolved.url
                except Exception:
                    continue
        return r.url
    except Exception as e:
        print(f"Failed to resolve Fanqie redirect for {url}: {e}")
        return url

FANQIE_ITEM_CACHE = {}
FANQIE_STREAM_CACHE = {}
IMAGE_CACHE = {}
QQVIDEO_ITEM_CACHE = {}

def _is_truncated_preview_url(url: str) -> bool:
    """
    Detects pre-clipped 30-second share preview URLs (e.g. v3-vshare.fqnovel.com /
    v3-share.qznovel.com with &start=0&end=30&tuola=mp4).
    """
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url)
        q = parse_qs(parsed.query)
        if "end" in q:
            end_val = str(q["end"][0]).strip()
            if end_val.isdigit() and int(end_val) <= 45:
                return True
        host_low = parsed.netloc.lower()
        if ("vshare.fqnovel.com" in host_low or "v3-share.qznovel.com" in host_low) and "tuola=mp4" in url.lower() and "end=" in url.lower():
            return True
    except Exception:
        pass
    return False

def _extract_stream_expiry(url: str, explicit_expire: int = 0) -> int:
    if explicit_expire and int(explicit_expire) > 0:
        return int(explicit_expire)
    if not url:
        return 0
    try:
        parsed = urlparse(url)
        q = parse_qs(parsed.query)
        for key in ("x-expires", "expires", "expire", "wsTime"):
            if key in q and str(q[key][0]).isdigit():
                return int(q[key][0])
        m_hex = re.search(r'/[0-9a-f]{32}/([0-9a-f]{8})/', parsed.path, re.IGNORECASE)
        if m_hex:
            return int(m_hex.group(1), 16)
    except Exception:
        pass
    return 0

def _get_cached_fanqie_stream(cache_key: str) -> str:
    entry = FANQIE_STREAM_CACHE.get(cache_key)
    if not entry:
        return ""
    if isinstance(entry, dict):
        u = str(entry.get("url") or "")
        exp = int(entry.get("expires_at") or 0)
    else:
        u = str(entry)
        exp = _extract_stream_expiry(u)
    if not u or _is_truncated_preview_url(u):
        FANQIE_STREAM_CACHE.pop(cache_key, None)
        return ""
    if exp > 0 and (time.time() + 120) >= exp:
        FANQIE_STREAM_CACHE.pop(cache_key, None)
        return ""
    return u

def _set_cached_fanqie_stream(cache_key: str, url: str, explicit_expire: int = 0) -> None:
    if not url or _is_truncated_preview_url(url):
        return
    FANQIE_STREAM_CACHE[cache_key] = {
        "url": url,
        "expires_at": _extract_stream_expiry(url, explicit_expire),
    }

def fetch_fanqie_item_data(target_url: str):
    """
    Extracts video metadata, title, cover, episode items, durations, and full episode IDs
    for Fanqie / Hongguo / Changdu / NovelQuickApp / Douyin links.
    """
    clean_url = extract_url_from_text(target_url)
    if clean_url in FANQIE_ITEM_CACHE:
        return FANQIE_ITEM_CACHE[clean_url]
    if target_url in FANQIE_ITEM_CACHE:
        return FANQIE_ITEM_CACHE[target_url]

    cleaned_id = str(target_url).strip().rstrip("/").split("/")[-1]
    if cleaned_id in FANQIE_ITEM_CACHE:
        return FANQIE_ITEM_CACHE[cleaned_id]

    final_url = resolve_redirected_url(clean_url)
    if final_url in FANQIE_ITEM_CACHE:
        return FANQIE_ITEM_CACHE[final_url]
    
    headers = {
        "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1",
        "Referer": "https://changdunovel.com/"
    }
    
    try:
        r = requests.get(final_url, impersonate="chrome", headers=headers, timeout=20)
        html = r.text
        if _response_is_shortlink_not_found(r.status_code, html):
            print(f"[Fanqie] Target link returned 404 Not Found: {final_url}")
            return None
        
        # 1. Try to find item_id from URL path or query params
        item_id_match = re.search(r'/(?:video|note|page|item)/(\d+)', final_url)
        if not item_id_match:
            item_id_match = re.search(r'video_series_id=(\d+)', final_url)
        if not item_id_match:
            item_id_match = re.search(r'video_id=(\d+)', final_url)
        if not item_id_match:
            item_id_match = re.search(r'item_ids=(\d+)', final_url)
        if not item_id_match:
            item_id_match = re.search(r'vid=(\d+)', final_url)
        item_id = item_id_match.group(1) if item_id_match else hashlib.md5(final_url.encode()).hexdigest()[:12]
        
        title = "Fanqie Short Drama"
        cover = ""
        desc = ""
        episodes = []
        video_play_url = ""
        chapter_ids = []
        series_id = ""
        shared_vid = ""

        parsed_final_qs = parse_qs(urlparse(final_url).query)
        if parsed_final_qs.get("vid"):
            shared_vid = str(parsed_final_qs["vid"][0]).strip()
        if parsed_final_qs.get("video_series_id"):
            series_id = str(parsed_final_qs["video_series_id"][0]).strip()
        elif parsed_final_qs.get("video_id"):
            series_id = str(parsed_final_qs["video_id"][0]).strip()
        
        # Check window._ROUTER_DATA (Fanqie / Changdu web novel and animation layout)
        if "_ROUTER_DATA" in html:
            try:
                idx = html.find("_ROUTER_DATA = ")
                if idx != -1:
                    json_str = html[idx + len("_ROUTER_DATA = "):]
                    dec = json.JSONDecoder()
                    data, _ = dec.raw_decode(json_str)
                    loader_data = data.get("loaderData", {})
                    page = next((v["pageData"] for k, v in loader_data.items() if isinstance(v, dict) and "pageData" in v and isinstance(v["pageData"], dict) and v["pageData"]), {})
                    series_data = page.get("series_data", {})
                    if series_data.get("title"):
                        title = series_data["title"]
                    if series_data.get("series_cover"):
                        cover = series_data["series_cover"]
                    if series_data.get("series_intro"):
                        desc = series_data["series_intro"]
                    if series_data.get("play_url") and not _is_truncated_preview_url(series_data["play_url"]):
                        video_play_url = series_data["play_url"]
                    if series_data.get("series_id") and not series_id:
                        series_id = str(series_data["series_id"])
                    
                    # SchemeParams fallback for series_id and vid
                    link_params = page.get("linkParams", {})
                    scheme_params = link_params.get("schemeParams", {})
                    if not series_id:
                        series_id = str(scheme_params.get("video_id") or scheme_params.get("video_series_id") or "")
                    if not shared_vid and scheme_params.get("vid"):
                        shared_vid = str(scheme_params.get("vid")).strip()
                    
                    raw_chaps = page.get("chapter_ids", [])
                    if raw_chaps:
                        chapter_ids = [str(c) for c in raw_chaps]
            except Exception as e:
                print(f"Failed to parse _ROUTER_DATA for Fanqie: {e}")

        # Check Modern.js streaming router data: data-fn-name="r" / data-fn-args="..."
        import html as html_lib
        fn_matches = re.findall(r'data-fn-args="([^"]+)"', html)
        if not fn_matches:
            fn_matches = re.findall(r"data-fn-args='([^']+)'", html)
        for m in fn_matches:
            try:
                unescaped = html_lib.unescape(m)
                fn_data = json.loads(unescaped)
                if isinstance(fn_data, list) and len(fn_data) >= 3:
                    p_data = fn_data[2]
                    if isinstance(p_data, dict):
                        s_data = p_data.get("series_data", {})
                        if s_data.get("title") and (not title or title == "Fanqie Short Drama"):
                            title = s_data["title"]
                        if s_data.get("series_cover") and not cover:
                            cover = s_data["series_cover"]
                        if s_data.get("series_intro") and not desc:
                            desc = s_data["series_intro"]
                        if s_data.get("play_url") and not video_play_url and not _is_truncated_preview_url(s_data["play_url"]):
                            video_play_url = s_data["play_url"]
                        if s_data.get("series_id") and not series_id:
                            series_id = str(s_data["series_id"])
                        
                        raw_chaps = p_data.get("chapter_ids", [])
                        if raw_chaps and not chapter_ids:
                            chapter_ids = [str(c) for c in raw_chaps]
                            
                        link_params = p_data.get("linkParams", {})
                        scheme_params = link_params.get("schemeParams", {})
                        if not series_id:
                            series_id = str(scheme_params.get("video_id") or scheme_params.get("video_series_id") or "")
                        if not shared_vid and scheme_params.get("vid"):
                            shared_vid = str(scheme_params.get("vid")).strip()
                        if not shared_vid and p_data.get("used_chapter_id"):
                            shared_vid = str(p_data["used_chapter_id"]).strip()
            except Exception:
                pass

        # Check window._SSR_DATA (novelquickapp / video-animation-share SSR context)
        if "window._SSR_DATA" in html:
            try:
                m_ssr = re.search(r'window\._SSR_DATA\s*=\s*(\{.*?\});</script>', html, re.DOTALL)
                if m_ssr:
                    ssr_obj = json.loads(m_ssr.group(1))
                    ssr_q = ssr_obj.get("context", {}).get("request", {}).get("query", {})
                    if isinstance(ssr_q, dict):
                        if not series_id and (ssr_q.get("video_series_id") or ssr_q.get("video_id")):
                            series_id = str(ssr_q.get("video_series_id") or ssr_q.get("video_id")).strip()
                        if not shared_vid and ssr_q.get("vid"):
                            shared_vid = str(ssr_q["vid"]).strip()
            except Exception:
                pass


        # Fallback series_id extraction from unquoted HTML or final_url
        if not series_id:
            unquoted_html = unquote(html)
            unquoted_final_url = unquote(final_url)
            for pattern in [
                r'video_series_id["\']?:\s*["\']?(\d+)',
                r'video_id["\']?:\s*["\']?(\d+)',
                r'video_series_id=(\d+)',
                r'video_id=(\d+)',
                r'content_id["\']?:\s*["\']?(\d+)'
            ]:
                m_sid = re.search(pattern, unquoted_html) or re.search(pattern, unquoted_final_url)
                if m_sid and len(m_sid.group(1)) > 10:
                    series_id = m_sid.group(1)
                    break

        # Extract title / description from HTML meta tags if missing
        soup = BeautifulSoup(html, "html.parser")
        if not title or title == "Fanqie Short Drama":
            og_title = soup.find("meta", property="og:title")
            if og_title and og_title.get("content"):
                title = og_title["content"].strip()
                
        if not cover:
            og_img = soup.find("meta", property="og:image")
            if og_img and og_img.get("content"):
                cover = og_img["content"].strip()
                
        if not desc:
            og_desc = soup.find("meta", property="og:description")
            if og_desc and og_desc.get("content"):
                desc = og_desc["content"].strip()
            
        # Strategy A: Extract embedded JSON data (_ROUTER_DATA, _SSR_HYDRATED_DATA, RENDER_DATA)
        if not video_play_url:
            json_data = None
            for script_pattern in [
                r'window\._ROUTER_DATA\s*=\s*(.*?);</script>',
                r'window\._SSR_HYDRATED_DATA\s*=\s*(.*?);</script>',
                r'<script id="RENDER_DATA" type="application/json">(.*?)</script>',
                r'window\.__INITIAL_STATE__\s*=\s*(.*?);</script>'
            ]:
                m = re.search(script_pattern, html, re.DOTALL)
                if m:
                    try:
                        raw_json = unquote(m.group(1)) if "%7B" in m.group(1) else m.group(1)
                        json_data = json.loads(raw_json)
                        break
                    except Exception:
                        pass

            if json_data:
                def find_video_urls(obj):
                    urls = []
                    if isinstance(obj, dict):
                        if "play_addr" in obj and isinstance(obj["play_addr"], dict):
                            url_list = obj["play_addr"].get("url_list", [])
                            if url_list:
                                urls.extend(url_list)
                        for k, v in obj.items():
                            urls.extend(find_video_urls(v))
                    elif isinstance(obj, list):
                        for elem in obj:
                            urls.extend(find_video_urls(elem))
                    return urls

                found_urls = find_video_urls(json_data)
                if found_urls:
                    video_play_url = found_urls[0].replace("playwm", "play")
                
        # Strategy B: Try Direct Douyin Aweme API with item_id if video URL not found in HTML (Douyin links only)
        if not video_play_url and not series_id and not chapter_ids and item_id and item_id.isdigit() and ("douyin.com" in final_url or "iesdouyin.com" in final_url):
            api_url = f"https://www.iesdouyin.com/web/api/v2/aweme/iteminfo/?item_ids={item_id}"
            try:
                api_r = requests.get(api_url, headers=headers, timeout=10)
                if api_r.status_code == 200:
                    api_json = api_r.json()
                    item_list = api_json.get("item_list", [])
                    if item_list:
                        item = item_list[0]
                        if not title or title == "Fanqie Short Drama":
                            title = item.get("desc", title)
                        urls = item.get("video", {}).get("play_addr", {}).get("url_list", [])
                        if urls:
                            video_play_url = urls[0].replace("playwm", "play")
            except Exception as e:
                print(f"Douyin iteminfo API fallback failed for {item_id}: {e}")

        # Strategy C: Check video tags or m3u8/mp4 URLs in raw HTML (excluding 30s share previews)
        if not video_play_url:
            m_mp4 = re.search(r'https?://[^\s"\']+\.mp4[^\s"\']*', html)
            if m_mp4 and not _is_truncated_preview_url(m_mp4.group(0)):
                video_play_url = m_mp4.group(0)
            else:
                m_m3u8 = re.search(r'https?://[^\s"\']+\.m3u8[^\s"\']*', html)
                if m_m3u8 and not _is_truncated_preview_url(m_m3u8.group(0)):
                    video_play_url = m_m3u8.group(0)
        if video_play_url and _is_truncated_preview_url(video_play_url):
            video_play_url = ""

        # Authoritative full-series catalog & episode durations via signed video_detail/v1 API
        detail_episodes_meta = []
        if series_id and str(series_id).isdigit():
            try:
                v_data = fetch_full_series_detail(str(series_id), generate_bytedance_signatures, get_shared_session())
                if v_data:
                    if v_data.get("series_cover"):
                        cover = v_data["series_cover"]
                    if v_data.get("series_title"):
                        title = v_data["series_title"]
                    elif title == "Fanqie Short Drama" and v_data.get("title"):
                        title = v_data["title"]
                    if not desc and (v_data.get("series_intro") or v_data.get("description")):
                        desc = v_data.get("series_intro") or v_data.get("description") or ""
                    raw_vlist = list(v_data.get("video_list") or [])
                    if raw_vlist:
                        raw_vlist.sort(
                            key=lambda item: int(item.get("vid_index") or item.get("episode_index") or 0)
                            if str(item.get("vid_index") or item.get("episode_index") or "").isdigit()
                            else 0
                        )
                        for idx, item in enumerate(raw_vlist, start=1):
                            vid_val = str(item.get("vid") or "").strip()
                            if not vid_val:
                                continue
                            ep_num = (
                                int(item.get("vid_index"))
                                if str(item.get("vid_index") or "").isdigit() and int(item.get("vid_index")) > 0
                                else idx
                            )
                            detail_episodes_meta.append({
                                "ep": ep_num,
                                "vid": vid_val,
                                "title": f"Episode {ep_num}",
                                "duration": item.get("duration"),
                                "thumbnail": item.get("episode_cover") or item.get("cover") or cover,
                                "url": f"https://hongguoduanju.com/detail?series_id={series_id}&vid={vid_val}",
                            })
                        detail_episodes_meta.sort(key=lambda x: x["ep"])
                        if len(detail_episodes_meta) >= len(chapter_ids):
                            chapter_ids = [ep_item["vid"] for ep_item in detail_episodes_meta]
            except Exception as e:
                print(f"Failed to fetch detail API catalog for {series_id}: {e}")

        if not chapter_ids:
            m_single_vid = re.search(r'vid=(\d+)', final_url)
            if m_single_vid:
                chapter_ids = [m_single_vid.group(1)]

        # Build episode list
        if detail_episodes_meta and len(detail_episodes_meta) == len(chapter_ids):
            episodes = detail_episodes_meta
        elif chapter_ids:
            for idx, chap_id in enumerate(chapter_ids, start=1):
                episodes.append({
                    "ep": idx,
                    "vid": str(chap_id),
                    "title": f"Episode {idx}",
                    "url": f"https://hongguoduanju.com/detail?series_id={series_id}&vid={chap_id}"
                })
        elif video_play_url or series_id:
            episodes.append({
                "ep": 1,
                "title": f"Episode 1 - {title}",
                "url": final_url
            })
        else:
            return None

        selected_episode_index = None
        if shared_vid and chapter_ids:
            try:
                selected_episode_index = chapter_ids.index(str(shared_vid)) + 1
            except ValueError:
                selected_episode_index = None
        
        result = {
            "id": series_id or item_id,
            "title": title,
            "cover": cover,
            "description": desc,
            "final_url": final_url,
            "play_url": video_play_url,
            "series_id": series_id,
            "chapter_ids": chapter_ids,
            "selected_episode_index": selected_episode_index,
            "episodes": episodes
        }
        FANQIE_ITEM_CACHE[clean_url] = result
        FANQIE_ITEM_CACHE[final_url] = result
        FANQIE_ITEM_CACHE[target_url] = result
        if series_id:
            FANQIE_ITEM_CACHE[str(series_id)] = result
        if item_id:
            FANQIE_ITEM_CACHE[str(item_id)] = result
        return result
    except Exception as e:
        print(f"Error fetching Fanqie item data: {e}")
        return None

def _resolve_hongguo_web_protected_fallback(series_id: str, chapter_id: str, force_refresh: bool = False) -> str:
    """
    Secondary full-length web player fallback via hongguoduanju.com
    POST /api/video/protected/fallback-play-info for web-accessible episodes.
    """
    if not series_id:
        return ""
    try:
        sess = get_shared_session()
        player_url = f"https://hongguoduanju.com/player/{series_id}"
        web_headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Referer": "https://hongguoduanju.com/",
        }
        r_player = sess.get(player_url, headers=web_headers, timeout=12)
        if r_player.status_code != 200 or "_ROUTER_DATA" not in r_player.text:
            return ""
        idx = r_player.text.find("_ROUTER_DATA = ")
        if idx == -1:
            return ""
        data, _ = json.JSONDecoder().raw_decode(r_player.text[idx + len("_ROUTER_DATA = "):])
        loader_data = data.get("loaderData", {})

        v1_tokens = []
        for k, v in loader_data.items():
            if isinstance(v, dict):
                obj = v.get("pageData", v)
                vpi = obj.get("video_player_info") if isinstance(obj, dict) else None
                if isinstance(vpi, dict) and vpi.get("main_url") and not _is_truncated_preview_url(vpi["main_url"]):
                    full_url = vpi["main_url"]
                    enc = vpi.get("encrypt_info")
                    if isinstance(enc, str):
                        try:
                            enc = json.loads(enc)
                        except Exception:
                            enc = {}
                    spade_a = (enc.get("spade_a") if isinstance(enc, dict) else "") or vpi.get("spade_a", "")
                    kid = (enc.get("kid") if isinstance(enc, dict) else "") or vpi.get("kid", "")
                    if spade_a:
                        ENCRYPT_INFO[full_url] = {"spade_a": spade_a, "kid": kid, "is_mobile": False}
                    _set_cached_fanqie_stream(f"{series_id}_{chapter_id}", full_url)
                    return full_url
                sd = obj.get("seriesDetail") if isinstance(obj, dict) else None
                if isinstance(sd, dict) and sd.get("vid_list"):
                    v1_tokens = [str(x) for x in sd["vid_list"] if x]

        if not v1_tokens:
            return ""

        target_v1 = ""
        chap_str = str(chapter_id or "").strip()
        if chap_str.startswith("v1_"):
            target_v1 = chap_str
        elif chap_str.isdigit():
            ep_idx = None
            cached_item = FANQIE_ITEM_CACHE.get(str(series_id)) or HONGGUO_ITEM_CACHE.get(str(series_id))
            if cached_item:
                c_list = cached_item.get("chapter_ids") or [str(e.get("vid") or e.get("url") or "") for e in cached_item.get("episodes", [])]
                if chap_str in c_list:
                    ep_idx = c_list.index(chap_str)
            if ep_idx is None:
                v_data = fetch_full_series_detail(str(series_id), generate_bytedance_signatures, sess)
                if v_data and v_data.get("video_list"):
                    vlist = sorted(
                        v_data["video_list"],
                        key=lambda it: int(it.get("vid_index") or 0) if str(it.get("vid_index") or "").isdigit() else 0,
                    )
                    for i, it in enumerate(vlist):
                        if str(it.get("vid") or "") == chap_str:
                            ep_idx = i
                            break
            if ep_idx is not None and 0 <= ep_idx < len(v1_tokens):
                target_v1 = v1_tokens[ep_idx]

        if not target_v1:
            return ""

        fb_resp = sess.post(
            "https://hongguoduanju.com/api/video/protected/fallback-play-info",
            json={"item_id": target_v1, "force_refresh": bool(force_refresh)},
            headers={
                **web_headers,
                "Referer": player_url,
                "Origin": "https://hongguoduanju.com",
                "Accept": "application/json",
            },
            timeout=12,
        )
        if fb_resp.status_code == 200 and fb_resp.content:
            fb_json = fb_resp.json()
            main_url = str(fb_json.get("main_url") or "").strip()
            if main_url and main_url.startswith("http") and not _is_truncated_preview_url(main_url):
                url_exp = int(fb_json.get("url_expire") or 0)
                ENCRYPT_INFO[main_url] = {"is_mobile": False, "spade_a": "", "kid": "", "expire_time": url_exp}
                _set_cached_fanqie_stream(f"{series_id}_{chapter_id}", main_url, url_exp)
                print(f"[Hongguo Web] Resolved full uncut fallback stream for {series_id}/{chapter_id}")
                return main_url
    except Exception as pe:
        print(f"Player route lookup failed for {series_id}/{chapter_id}: {pe}")
    return ""

def resolve_fanqie_episode_stream(series_id: str, chapter_id: str, force_refresh: bool = False):
    """
    Fetches exact full-length play_url for a specific Fanqie/Hongguo/Changdu chapter ID.
    Never substitutes truncated 30-second (&end=30) share preview clips for full episodes.
    """
    cache_key = f"{series_id}_{chapter_id}"
    if not force_refresh:
        cached_u = _get_cached_fanqie_stream(cache_key)
        if cached_u:
            return cached_u

    # 0. Primary: Hongguo V5 multi_video_model/preload/v1 1080p full-episode API
    if chapter_id:
        try:
            mobile_url = call_hongguo_mobile_api(series_id, str(chapter_id), force_refresh=force_refresh)
            if mobile_url and not _is_truncated_preview_url(mobile_url):
                exp = int(ENCRYPT_INFO.get(mobile_url, {}).get("expire_time") or 0)
                _set_cached_fanqie_stream(cache_key, mobile_url, exp)
                return mobile_url
        except Exception as e:
            print(f"[Fanqie] Mobile 1080p stream lookup error for {series_id}/{chapter_id}: {e}")

    # 1. Secondary: Official hongguoduanju.com web protected fallback-play-info (full-length uncut)
    web_full_url = _resolve_hongguo_web_protected_fallback(series_id, str(chapter_id), force_refresh=force_refresh)
    if web_full_url:
        return web_full_url

    # 2. Last resort: zlink schema lookup — ONLY accepted if NOT a 30-second preview clip
    try:
        from urllib.parse import quote
        zlink_inner = "https://zlink.fqnovel.com/dhVGe?schemeParams=" + quote(json.dumps({"video_series_id": series_id, "video_id": series_id, "vid": chapter_id}))
        page_url = f"https://changdunovel.com/ug/pages/video-list-share-novel?zlink={quote(zlink_inner)}"
        headers = {
            "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1",
            "Referer": "https://changdunovel.com/"
        }
        r = requests.get(page_url, impersonate="chrome", headers=headers, timeout=15)
        play_url = ""
        if "_ROUTER_DATA" in r.text:
            idx = r.text.find("_ROUTER_DATA = ")
            if idx != -1:
                json_str = r.text[idx + len("_ROUTER_DATA = "):]
                dec = json.JSONDecoder()
                data, _ = dec.raw_decode(json_str)
                loader_data = data.get("loaderData", {})
                page_data = next((v["pageData"] for k, v in loader_data.items() if isinstance(v, dict) and "pageData" in v and isinstance(v["pageData"], dict)), {})
                play_url = page_data.get("series_data", {}).get("play_url") or page_data.get("play_url")
        
        if not play_url:
            import html as html_lib
            fn_matches = re.findall(r'data-fn-args="([^"]+)"', r.text)
            for m in fn_matches:
                try:
                    unescaped = html_lib.unescape(m)
                    fn_data = json.loads(unescaped)
                    if isinstance(fn_data, list) and len(fn_data) >= 3 and isinstance(fn_data[2], dict):
                        p_data = fn_data[2]
                        used_chap = str(p_data.get("used_chapter_id", ""))
                        if not used_chap or used_chap == str(chapter_id):
                            s_data = p_data.get("series_data", {})
                            if s_data.get("play_url"):
                                play_url = s_data["play_url"]
                                break
                            if p_data.get("play_url"):
                                play_url = p_data["play_url"]
                                break
                except Exception:
                    pass

        if play_url:
            if _is_truncated_preview_url(play_url):
                print(f"[Fanqie/Hongguo] Upstream zlink returned truncated 30s preview (&end=30) for {series_id}/{chapter_id}; refusing preview clip.")
                return ""
            _set_cached_fanqie_stream(cache_key, play_url)
            return play_url
    except Exception as e:
        print(f"Failed to resolve Fanqie stream for vid {chapter_id}: {e}")
    return ""

# ==============================================================================
# TENCENT VIDEO / QQ VIDEO ISOLATED EXTRACTOR MODULE (Domain Isolation Enforced)
# ==============================================================================

def extract_qqvideo_cid_and_vid(url: str):
    """
    Extracts cid and vid from Tencent Video URLs:
    - https://v.qq.com/x/cover/mzc003cvntdvawn.html -> cid=mzc003cvntdvawn
    - https://v.qq.com/x/cover/mzc003cvntdvawn/r3294qmewgi.html -> cid=mzc003cvntdvawn, vid=r3294qmewgi
    - https://m.v.qq.com/x/m/play?cid=mzc003cvntdvawn&vid=... -> cid=mzc003cvntdvawn
    - https://v.qq.com/channel/mini_series -> is_channel=True
    """
    cid = ""
    vid = ""
    is_channel = False
    
    if "channel/mini_series" in url:
        is_channel = True
        return cid, vid, is_channel

    m_cover_vid = re.search(r'/x/cover/([a-zA-Z0-9_]+)/([a-zA-Z0-9_]+)\.html', url)
    if m_cover_vid:
        cid = m_cover_vid.group(1)
        vid = m_cover_vid.group(2)
        return cid, vid, is_channel

    m_cover = re.search(r'/x/cover/([a-zA-Z0-9_]+)\.html', url)
    if m_cover:
        cid = m_cover.group(1)
        return cid, vid, is_channel

    parsed = urlparse(url)
    q = parse_qs(parsed.query)
    if "cid" in q:
        cid = q["cid"][0]
    if "vid" in q:
        vid = q["vid"][0]
        
    return cid, vid, is_channel

def fetch_qqvideo_channel_mini_series():
    """
    Fetches list of mini series from https://v.qq.com/channel/mini_series
    """
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        'Referer': 'https://v.qq.com/',
        'Content-Type': 'application/json',
        'Origin': 'https://v.qq.com'
    }
    channel_id = "120188"
    trpc_url = "https://pbaccess.video.qq.com/trpc.vector_layout.page_view.PageService/getPage?video_appid=3000010&vversion_platform=2"
    payload = {
        "page_params": {
            "page_type": "channel",
            "page_id": channel_id,
            "scene": "channel",
            "new_mark_label_enabled": "1"
        },
        "page_bypass_params": {
            "params": {
                "platform_id": "2",
                "caller_id": "3000010",
                "page_type": "channel",
                "page_id": channel_id,
                "scene": "channel"
            },
            "scene": "channel"
        }
    }
    try:
        r = requests.post(trpc_url, json=payload, headers=headers, timeout=15, proxies={"http": "http://127.0.0.1:10809", "https": "http://127.0.0.1:10809"})
        data = r.json()
        
        cids = []
        def find_cids(obj):
            if isinstance(obj, dict):
                if obj.get("cid") and obj.get("cid") not in cids:
                    cids.append(obj.get("cid"))
                for v in obj.values():
                    find_cids(v)
            elif isinstance(obj, list):
                for it in obj:
                    find_cids(it)
        find_cids(data)
        
        results = []
        for cid in cids[:25]:
            item = fetch_qqvideo_item_data(f"https://v.qq.com/x/cover/{cid}.html")
            if item.get("title") and item.get("title") != "Tencent Mini Series":
                results.append({
                    "subdomain": "qqvideo",
                    "id": cid,
                    "title": item["title"],
                    "slug": f"https://v.qq.com/x/cover/{cid}.html",
                    "provider": "qqvideo",
                    "url": f"https://v.qq.com/x/cover/{cid}.html",
                    "cover_url": item.get("cover", "")
                })
        return results
    except Exception as e:
        print(f"Error fetching Tencent channel mini series: {e}")
        return []

def fetch_qqvideo_item_data(target_url: str):
    """
    Fetches drama details and all episodes from Tencent Video using PageService.
    """
    clean_url = target_url.strip()
    if clean_url in QQVIDEO_ITEM_CACHE:
        return QQVIDEO_ITEM_CACHE[clean_url]

    cid, vid, is_channel = extract_qqvideo_cid_and_vid(target_url)
    if cid and str(cid) in QQVIDEO_ITEM_CACHE:
        return QQVIDEO_ITEM_CACHE[str(cid)]

    if is_channel:
        return {
            "id": "mini_series_channel",
            "title": "Tencent Video Mini Series Channel",
            "cover": "",
            "description": "Tencent Video Mini Series Channel",
            "final_url": target_url,
            "episodes": []
        }
        
    if not cid:
        cid = hashlib.md5(target_url.encode()).hexdigest()[:12]

    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        'Referer': 'https://v.qq.com/',
        'Content-Type': 'application/json',
        'Origin': 'https://v.qq.com'
    }
    
    trpc_url = "https://pbaccess.video.qq.com/trpc.vector_layout.page_view.PageService/getPage?video_appid=3000010&vversion_platform=2&vversion_name=8.5.96"

    payload = {
        "page_params": {
            "req_from": "web_vsite",
            "new_mark_label_enabled": "1",
            "page_type": "detail_operation",
            "page_id": f"detail_page_{cid}",
            "cid": cid,
            "vid": vid
        },
        "page_bypass_params": {
            "params": {
                "caller_id": "3000010",
                "platform_id": "2",
                "page_type": "detail_operation",
                "page_id": f"detail_page_{cid}",
                "cid": cid
            },
            "scene": "desk_detail"
        },
        "page_context": {}
    }
    
    title = "Tencent Mini Series"
    cover = ""
    desc = ""
    episodes = []
    
    try:
        r = requests.post(trpc_url, json=payload, headers=headers, timeout=15)
        data = r.json()
        card_list = data.get("data", {}).get("CardList", [])
        
        ep_tabs = []
        
        for card in card_list:
            c_type = card.get("type", "")
            params = card.get("params", {})
            children = card.get("children_list", {})
            
            if "introduction" in c_type or params.get("module_type") == "detail_introduction":
                for k in sorted(children.keys(), key=lambda x: int(x) if x.isdigit() else 9999):
                    v = children[k]
                    if isinstance(v, dict) and "cards" in v and v["cards"]:
                        first_card = v["cards"][0]
                        c_params = first_card.get("params", {})
                        if c_params.get("title"):
                            title = c_params["title"]
                        if not cover:
                            hz = c_params.get("new_pic_hz")
                            vt = c_params.get("new_pic_vt") or c_params.get("image_url") or c_params.get("pic_url")
                            covers = [c for c in (hz, vt) if c]
                            if covers: cover = "|".join(covers)
            
            if "episode_list" in c_type or params.get("desk_module_type") == "episode_list":
                if params.get("tabs"):
                    try:
                        tabs_data = json.loads(params["tabs"]) if isinstance(params["tabs"], str) else params["tabs"]
                        ep_tabs = tabs_data
                    except Exception:
                        pass
                
                for k in sorted(children.keys(), key=lambda x: int(x) if x.isdigit() else 9999):
                    v = children[k]
                    if isinstance(v, dict) and "cards" in v:
                        for subc in v["cards"]:
                            sparams = subc.get("params", {})
                            s_vid = sparams.get("vid")
                            s_title = sparams.get("title") or sparams.get("play_title") or f"Episode {len(episodes)+1}"
                            s_img = sparams.get("image_url", "")
                            if s_img:
                                s_img = re.sub(r'/\d+$', '/0', s_img)
                            if not cover and s_img:
                                cover = s_img
                            if s_vid and not any(e["vid"] == s_vid for e in episodes):
                                episodes.append({
                                    "ep": len(episodes) + 1,
                                    "title": s_title,
                                    "vid": s_vid,
                                    "cid": cid,
                                    "url": f"https://v.qq.com/x/cover/{cid}/{s_vid}.html",
                                    "cover": s_img
                                })

        if len(ep_tabs) > 1:
            for tab in ep_tabs[1:]:
                tab_ctx = tab.get("page_context", "")
                if not tab_ctx:
                    continue
                tab_payload = {
                    "page_params": {
                        "req_from": "web_vsite",
                        "new_mark_label_enabled": "1",
                        "page_type": "detail_operation",
                        "page_id": "vsite_episode_list",
                        "cid": cid,
                        "vid": "",
                        "lid": "",
                        "page_context": tab_ctx
                    },
                    "page_bypass_params": {
                        "params": {
                            "caller_id": "3000010",
                            "platform_id": "2",
                            "page_type": "detail_operation",
                            "page_id": "vsite_episode_list",
                            "cid": cid
                        },
                        "scene": "desk_detail"
                    },
                    "page_context": {
                        "page_context": tab_ctx
                    }
                }
                r_tab = requests.post(trpc_url, json=tab_payload, headers=headers, timeout=15)
                tab_data = r_tab.json()
                t_card_list = tab_data.get("data", {}).get("CardList", [])
                for t_card in t_card_list:
                    if "episode_list" in t_card.get("type", "") or t_card.get("params", {}).get("desk_module_type") == "episode_list":
                        t_children = t_card.get("children_list", {})
                        for k in sorted(t_children.keys(), key=lambda x: int(x) if x.isdigit() else 9999):
                            v = t_children[k]
                            if isinstance(v, dict) and "cards" in v:
                                for subc in v["cards"]:
                                    sparams = subc.get("params", {})
                                    s_vid = sparams.get("vid")
                                    s_title = sparams.get("title") or sparams.get("play_title") or f"Episode {len(episodes)+1}"
                                    s_img = sparams.get("image_url", "")
                                    if s_vid and not any(e["vid"] == s_vid for e in episodes):
                                        episodes.append({
                                            "ep": len(episodes) + 1,
                                            "title": s_title,
                                            "vid": s_vid,
                                            "cid": cid,
                                            "url": f"https://v.qq.com/x/cover/{cid}/{s_vid}.html",
                                            "cover": s_img
                                        })

        if not episodes:
            mobile_headers = {
                'User-Agent': 'Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1',
                'Referer': 'https://m.v.qq.com/'
            }
            m_url = f"https://m.v.qq.com/x/m/play?cid={cid}"
            m_r = requests.get(m_url, headers=mobile_headers, timeout=15)
            idx = m_r.text.find("window.__PINIA__")
            if idx != -1:
                end_idx = m_r.text.find("</script>", idx)
                script_body = m_r.text[idx + len("window.__PINIA__="):end_idx].strip()
                clean_json = re.sub(r'\bundefined\b', 'null', script_body)
                try:
                    p_data = json.loads(clean_json)
                except json.JSONDecodeError:
                    p_data, _ = json.JSONDecoder().raw_decode(clean_json)
                c_info = p_data.get("global", {}).get("coverInfo", {})
                if c_info.get("title"):
                    title = c_info["title"]
                if c_info.get("description"):
                    desc = c_info["description"]
                if not cover:
                    hz = c_info.get("new_pic_hz") or c_info.get("pic_m_v")
                    vt = c_info.get("new_pic_vt")
                    covers = [c for c in (hz, vt) if c]
                    if covers: cover = "|".join(covers)
                ep_count = int(c_info.get("episode_all", 1) or 1)
                for i in range(1, ep_count + 1):
                    episodes.append({
                        "ep": i,
                        "title": f"Episode {i}",
                        "vid": "",
                        "cid": cid,
                        "url": f"https://v.qq.com/x/cover/{cid}.html"
                    })

    except Exception as e:
        print(f"Error fetching Tencent Video data for {cid}: {e}")

    # Force high-resolution cover image by removing size suffixes
    if cover:
        cover = re.sub(r'/\d+$', '/0', cover)

    result = {
        "id": cid,
        "title": title,
        "cover": cover,
        "description": desc,
        "final_url": f"https://v.qq.com/x/cover/{cid}.html",
        "episodes": episodes
    }
    QQVIDEO_ITEM_CACHE[clean_url] = result
    QQVIDEO_ITEM_CACHE[target_url] = result
    if cid:
        QQVIDEO_ITEM_CACHE[str(cid)] = result
    return result

def resolve_qqvideo_episode_stream(cid: str, vid: str = "", ep_url: str = "", proxy: str = None) -> str:
    """
    Resolves the direct .m3u8 video stream URL for a given vid or episode URL natively using yt-dlp.
    Returns the m3u8 URL, or empty string if it fails.
    """
    import subprocess
    
    # Construct the target URL
    if not ep_url:
        if not vid:
            # We must have at least a cid to construct a generic URL to fetch the item data
            ep_url = f"https://v.qq.com/x/cover/{cid}.html"
            item_data = fetch_qqvideo_item_data(ep_url)
            if item_data.get("episodes"):
                vid = item_data["episodes"][0].get("vid", "")
        
        if vid:
            ep_url = f"https://v.qq.com/x/cover/{cid}/{vid}.html"
        else:
            return ""

    try:
        # Use yt-dlp to natively extract the m3u8.
        # We use --no-check-certificate to prevent local SSL interference.
        print(f"DEBUG: Using yt-dlp to extract native stream for {ep_url}")
        creationflags = 0x08000000 if os.name == 'nt' else 0
        cmd = list(get_ytdlp_cmd())
        if proxy and str(proxy).strip():
            print(f"DEBUG: Using configured proxy: {proxy}")
            cmd.extend(["--proxy", str(proxy).strip()])
        else:
            print("DEBUG: No proxy configured in UI, connecting directly.")
        cmd.extend(["--get-url", "--no-check-certificate", ep_url])
        
        result = subprocess.run(
            cmd,
            capture_output=True, text=True, timeout=60, creationflags=creationflags
        )
        
        if result.returncode == 0 and result.stdout:
            lines = [line.strip() for line in result.stdout.split('\n') if line.strip()]
            if lines and lines[-1].startswith("http"):
                m3u8_url = lines[-1]
                print(f"DEBUG: yt-dlp successfully extracted: {m3u8_url[:80]}...")
                return m3u8_url
        else:
            err_msg = result.stderr.strip() if result.stderr else "unknown error"
            print(f"DEBUG: yt-dlp failed to extract stream. stderr: {err_msg[:120]}")
            
    except Exception as e:
        print(f"Error in yt-dlp stream resolution for {ep_url}: {e}")
        
    return ""

# ==============================================================================
# SHORTTV / SHORTMAX ISOLATED EXTRACTOR MODULE (Domain Isolation Enforced)
# ==============================================================================

SHORTWEB_SECRET_KEY = b"shortwebapiaesen"

def decrypt_shortmax_ts(raw_bytes: bytes) -> bytes:
    """
    Decrypts ShortMax / ShortTV scrambled MPEG-TS video segments in-memory.
    Uses AES-128-CBC with key dynamically derived from the segment header and PKCS7 unpadding.
    """
    if len(raw_bytes) < 1024 or not raw_bytes.startswith(b"shortmax"):
        return raw_bytes
    try:
        iv = b"shortmax00000000"
        u_bytes = raw_bytes[:1024]
        y_bytes = raw_bytes[16:20]
        i_bytes = raw_bytes[20:24]
        
        offset = int(y_bytes.decode("utf-8", errors="ignore"))
        enc_len = int(i_bytes.decode("utf-8", errors="ignore"))
        u_text = u_bytes.decode("utf-8", errors="ignore")
        
        key_str = u_text[offset:offset+16]
        key = key_str.encode("utf-8")
        
        enc_part = raw_bytes[1024:1024+enc_len]
        rem_part = raw_bytes[1024+enc_len:]
        
        cipher = Cipher(algorithms.AES(key), modes.CBC(iv), backend=default_backend())
        decryptor = cipher.decryptor()
        padded_dec = decryptor.update(enc_part) + decryptor.finalize()
        
        try:
            unpadder = crypto_padding.PKCS7(128).unpadder()
            decrypted_part = unpadder.update(padded_dec) + unpadder.finalize()
        except:
            decrypted_part = padded_dec
            
        return decrypted_part + rem_part
    except Exception as e:
        print(f"Decryption error in decrypt_shortmax_ts: {e}")
        return raw_bytes

def aes_shortweb_encrypt(data_dict_or_str) -> str:
    text = json.dumps(data_dict_or_str) if isinstance(data_dict_or_str, (dict, list)) else str(data_dict_or_str)
    raw_bytes = text.encode("utf-8")
    padder = crypto_padding.PKCS7(128).padder()
    padded_data = padder.update(raw_bytes) + padder.finalize()
    cipher = Cipher(algorithms.AES(SHORTWEB_SECRET_KEY), modes.CBC(SHORTWEB_SECRET_KEY), backend=default_backend())
    encryptor = cipher.encryptor()
    encrypted_bytes = encryptor.update(padded_data) + encryptor.finalize()
    return base64.b64encode(encrypted_bytes).decode("utf-8")

def aes_shortweb_decrypt(encrypted_b64) -> dict | str:
    cleaned = str(encrypted_b64).strip().strip('"')
    encrypted_bytes = base64.b64decode(cleaned)
    cipher = Cipher(algorithms.AES(SHORTWEB_SECRET_KEY), modes.CBC(SHORTWEB_SECRET_KEY), backend=default_backend())
    decryptor = cipher.decryptor()
    padded_data = decryptor.update(encrypted_bytes) + decryptor.finalize()
    unpadder = crypto_padding.PKCS7(128).unpadder()
    unpadded_data = unpadder.update(padded_data) + unpadder.finalize()
    text = unpadded_data.decode("utf-8")
    try:
        return json.loads(text)
    except:
        return text

def parse_nuxt_data_tree(raw_data: list):
    def resolve(idx, depth=0):
        if depth > 30: return None
        if not isinstance(idx, int) or idx < 0 or idx >= len(raw_data): return idx
        val = raw_data[idx]
        if isinstance(val, (str, int, float, bool)) or val is None: return val
        if isinstance(val, list):
            if len(val) == 2 and isinstance(val[0], str) and val[0] in ('ShallowReactive', 'Reactive', 'Ref', 'Set'):
                return resolve(val[1], depth+1)
            return [resolve(x, depth+1) for x in val]
        if isinstance(val, dict):
            return {k: resolve(v, depth+1) for k, v in val.items()}
        return val
    return resolve(1)

def extract_best_shorttv_video_url(enc_video_url) -> str:
    if not enc_video_url:
        return ""
    if isinstance(enc_video_url, str):
        try:
            enc_video_url = json.loads(enc_video_url)
        except:
            return enc_video_url if enc_video_url.startswith("http") else ""
            
    if isinstance(enc_video_url, dict):
        for q in ["video_1080", "video_720", "video_480", "video_360", "videoUrl", "video_url"]:
            if enc_video_url.get(q):
                return enc_video_url[q]
        for v in enc_video_url.values():
            if isinstance(v, str) and v.startswith("http"):
                return v
    return ""

def fetch_shorttv_item_data(target_url: str) -> dict:
    """
    Extracts metadata, episodes and video URLs for ShortTV / ShortMax.
    """
    clean_url = target_url.strip()
    
    play_id = None
    m = re.search(r'/(?:episode|detail|drama|watch)/.*?-(\d+)(?:-\d+)?(?:[/?#]|$)', clean_url)
    if m:
        play_id = m.group(1)
    if not play_id:
        m2 = re.search(r'shortPlayId=(\d+)', clean_url)
        if m2:
            play_id = m2.group(1)
            
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Referer": "https://www.shorttv.live/"
    }
    
    title = "ShortTV Drama"
    cover = ""
    desc = ""
    episodes = []
    
    # Strategy 1: Fetch HTML and parse Nuxt 3 __NUXT_DATA__
    try:
        r = requests.get(clean_url, headers=headers, timeout=20)
        if r.status_code == 200:
            soup = BeautifulSoup(r.text, "html.parser")
            script = soup.find("script", id="__NUXT_DATA__")
            if script and script.text:
                raw_nuxt = json.loads(script.text)
                resolved = parse_nuxt_data_tree(raw_nuxt)
                if isinstance(resolved, dict) and "data" in resolved:
                    for k, v in resolved["data"].items():
                        if isinstance(v, dict) and "data" in v and isinstance(v["data"], dict) and "shortPlayName" in v["data"]:
                            d = v["data"]
                            title = d.get("shortPlayName") or title
                            cover = d.get("coverId") or cover
                            desc = d.get("summary") or desc
                            if not play_id and d.get("shortPlayId"):
                                play_id = str(d.get("shortPlayId"))
                                
                            raw_eps = d.get("episodeList", [])
                            for idx, item in enumerate(raw_eps):
                                ep_num = item.get("episodeNum") or (idx + 1)
                                video_url = extract_best_shorttv_video_url(item.get("encryptedVideoUrl"))
                                episodes.append({
                                    "ep": int(ep_num),
                                    "title": f"Episode {ep_num}",
                                    "url": video_url,
                                    "vid": str(ep_num)
                                })
                            break
    except Exception as e:
        print(f"Nuxt parsing failed for ShortTV: {e}")
        
    # Strategy 2: If episodes or title missing, query ShortWeb API
    if (not episodes or not title or title == "ShortTV Drama") and play_id:
        try:
            api_url = "https://shortweb.shorttv.live/app-api/app/cmsShortPlay/queryDetail"
            payload = {"shortPlayId": int(play_id) if play_id.isdigit() else play_id}
            enc_body = aes_shortweb_encrypt(payload)
            api_headers = {
                "Content-Type": "application/json",
                "X-Encrypted": "true",
                "Language-Code": "en",
                "User-Agent": headers["User-Agent"],
                "Origin": "https://www.shorttv.live",
                "Referer": "https://www.shorttv.live/"
            }
            api_r = requests.post(api_url, headers=api_headers, data=enc_body, timeout=15)
            if api_r.status_code == 200:
                res_data = aes_shortweb_decrypt(api_r.text)
                if isinstance(res_data, dict) and res_data.get("code") == 0:
                    d = res_data.get("data", {})
                    title = d.get("shortPlayName") or title
                    cover = d.get("coverId") or cover
                    desc = d.get("summary") or desc
                    if not episodes:
                        for idx, item in enumerate(d.get("episodeList", [])):
                            ep_num = item.get("episodeNum") or (idx + 1)
                            video_url = extract_best_shorttv_video_url(item.get("encryptedVideoUrl"))
                            episodes.append({
                                "ep": int(ep_num),
                                "title": f"Episode {ep_num}",
                                "url": video_url,
                                "vid": str(ep_num)
                            })
        except Exception as e:
            print(f"ShortWeb API queryDetail failed: {e}")

    final_id = play_id if play_id else "shorttv_drama"
    
    return {
        "id": final_id,
        "title": title,
        "cover": cover,
        "description": desc,
        "episodes": episodes,
        "final_url": clean_url
    }

# ==============================================================================
# VIBESHORT ISOLATED EXTRACTOR MODULE (Domain Isolation Enforced)
# ==============================================================================

def extract_vibeshort_slug(url_or_slug: str) -> str:
    if not url_or_slug:
        return ""
    clean = url_or_slug.strip()
    if "vibeshort.org" in clean or "/" in clean:
        m = re.search(r'/(?:detail|watch)/([^/?#]+)', clean)
        if m:
            return m.group(1)
        parsed = urlparse(clean)
        parts = [p for p in parsed.path.split('/') if p and not p.isdigit() and p not in ['detail', 'watch', 'search']]
        if parts:
            return parts[-1]
    return clean

def search_vibeshort(query: str):
    if not query:
        return []
    search_url = f"https://vibeshort.org/search?q={query}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Referer": "https://vibeshort.org/"
    }
    try:
        r = requests.get(search_url, headers=headers, timeout=12)
        if r.status_code != 200:
            return []
        soup = BeautifulSoup(r.text, "html.parser")
        results = []
        seen = set()
        for a in soup.find_all("a", href=True):
            href = a.get("href", "")
            if "/detail/" in href or "/watch/" in href:
                slug = extract_vibeshort_slug(href)
                if slug and slug not in seen:
                    seen.add(slug)
                    raw_title = a.get_text(strip=True)
                    clean_title = re.sub(r'^\d+\s*EP\s*', '', raw_title).strip()
                    if not clean_title:
                        clean_title = slug.replace("-", " ").title()
                    img = a.find("img")
                    img_src = img.get("src", "") if img else ""
                    results.append({
                        "subdomain": "vibeshort",
                        "id": slug,
                        "title": clean_title,
                        "slug": slug,
                        "url": f"https://vibeshort.org/detail/{slug}",
                        "cover_url": img_src
                    })
        return results
    except Exception as e:
        print(f"Error searching VibeShort: {e}")
        return []

def fetch_vibeshort_item_data(target_url: str):
    slug = extract_vibeshort_slug(target_url)
    watch_url = f"https://vibeshort.org/watch/{slug}/1"
    detail_url = f"https://vibeshort.org/detail/{slug}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Referer": "https://vibeshort.org/"
    }
    
    title = slug.replace("-", " ").title()
    desc = ""
    cover = ""
    episodes = []
    
    try:
        r = requests.get(watch_url, headers=headers, timeout=15)
        html = r.text if r.status_code == 200 else ""
        if not html:
            r_det = requests.get(detail_url, headers=headers, timeout=15)
            html = r_det.text if r_det.status_code == 200 else ""
            
        if html:
            m_name = re.search(r'const dramaName = ("(?:[^"\\]|\\.)*");', html)
            if m_name:
                try: title = json.loads(m_name.group(1))
                except: pass
            if not title or title == slug.replace("-", " ").title():
                soup = BeautifulSoup(html, "html.parser")
                og_title = soup.find("meta", property="og:title")
                if og_title and og_title.get("content"):
                    title = og_title.get("content").split("-")[0].replace("Watch", "").strip()

            m_sum = re.search(r'const dramaSummary = ("(?:[^"\\]|\\.)*");', html)
            if m_sum:
                try: desc = json.loads(m_sum.group(1))
                except: pass
            if not desc:
                soup = BeautifulSoup(html, "html.parser")
                og_desc = soup.find("meta", property="og:description")
                if og_desc:
                    desc = og_desc.get("content", "")

            m_thumb = re.search(r'"thumbnailUrl"\s*:\s*"([^"]+)"', html)
            if m_thumb:
                cover = m_thumb.group(1)
            if not cover:
                soup = BeautifulSoup(html, "html.parser")
                og_img = soup.find("meta", property="og:image")
                if og_img:
                    cover = og_img.get("content", "")

            m_eps = re.search(r'const episodesJson = ("(?:[^"\\]|\\.)*");', html)
            if m_eps:
                try:
                    raw_str = json.loads(m_eps.group(1))
                    ep_list = json.loads(raw_str) if isinstance(raw_str, str) else raw_str
                    for item in ep_list:
                        ep_num = int(item.get("ep", 1))
                        ep_url = item.get("url", "")
                        episodes.append({
                            "ep": ep_num,
                            "title": f"Episode {ep_num}",
                            "url": ep_url,
                            "vid": str(ep_num),
                            "slug": slug
                        })
                except Exception as ep_err:
                    print(f"Error parsing episodesJson: {ep_err}")
                    
            if not episodes:
                soup = BeautifulSoup(html, "html.parser")
                seen_eps = set()
                for a in soup.find_all("a", href=re.compile(r'/watch/[^/]+/(\d+)')):
                    m_ep = re.search(r'/watch/[^/]+/(\d+)', a.get("href", ""))
                    if m_ep:
                        ep_num = int(m_ep.group(1))
                        if ep_num not in seen_eps:
                            seen_eps.add(ep_num)
                            episodes.append({
                                "ep": ep_num,
                                "title": f"Episode {ep_num}",
                                "url": "",
                                "vid": str(ep_num),
                                "slug": slug
                            })
                episodes.sort(key=lambda x: x["ep"])
    except Exception as e:
        print(f"Error in fetch_vibeshort_item_data: {e}")

    return {
        "id": slug,
        "slug": slug,
        "title": title,
        "cover": cover,
        "description": desc,
        "episodes": episodes,
        "final_url": f"https://vibeshort.org/detail/{slug}"
    }

def resolve_vibeshort_episode_stream(slug: str, ep: int, target_url: str = None) -> str:
    clean_slug = extract_vibeshort_slug(slug if slug else target_url)
    watch_url = f"https://vibeshort.org/watch/{clean_slug}/{ep}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Referer": "https://vibeshort.org/"
    }
    try:
        r = requests.get(watch_url, headers=headers, timeout=12)
        if r.status_code == 200:
            html = r.text
            m_vurl = re.search(r'const videoUrl = "([^"]+)";', html)
            if m_vurl and m_vurl.group(1).startswith("http"):
                return m_vurl.group(1)
            m_content = re.search(r'"contentUrl"\s*:\s*"([^"]+)"', html)
            if m_content and m_content.group(1).startswith("http"):
                return m_content.group(1)
            m_eps = re.search(r'const episodesJson = ("(?:[^"\\]|\\.)*");', html)
            if m_eps:
                raw_str = json.loads(m_eps.group(1))
                ep_list = json.loads(raw_str) if isinstance(raw_str, str) else raw_str
                for item in ep_list:
                    if int(item.get("ep", 0)) == ep:
                        return item.get("url", "")
    except Exception as e:
        print(f"Error resolving VibeShort stream: {e}")
# =========================================================================
# HONGGUO DUANJU ISOLATED EXTRACTOR MODULE
# =========================================================================

HONGGUO_ITEM_CACHE = {}

def extract_hongguo_id(url_or_slug: str) -> str:
    if "series_id=" in url_or_slug:
        return url_or_slug.split("series_id=")[1].split("&")[0]
    m = re.search(r'(\d{10,25})', url_or_slug)
    if m:
        return m.group(1)
    return url_or_slug

def fetch_hongguo_item_data(target_url: str):
    clean_url = target_url.strip()
    if clean_url in HONGGUO_ITEM_CACHE:
        return HONGGUO_ITEM_CACHE[clean_url]
    if target_url in HONGGUO_ITEM_CACHE:
        return HONGGUO_ITEM_CACHE[target_url]

    series_id = extract_hongguo_id(target_url)
    if series_id and str(series_id) in HONGGUO_ITEM_CACHE:
        return HONGGUO_ITEM_CACHE[str(series_id)]

    detail_url = f"https://hongguoduanju.com/detail?series_id={series_id}"
    if detail_url in HONGGUO_ITEM_CACHE:
        return HONGGUO_ITEM_CACHE[detail_url]

    title = ""
    cover = ""
    desc = ""
    episodes = []

    # 1. Primary: Signed App video_detail/v1 API (returns ALL episodes + numeric vids, bypassing web 5-EP cap)
    if series_id and str(series_id).isdigit():
        v_data = fetch_full_series_detail(str(series_id), generate_bytedance_signatures, get_shared_session())
        if v_data and v_data.get("video_list"):
            title = v_data.get("series_title") or v_data.get("title") or ""
            cover = v_data.get("series_cover") or v_data.get("cover") or ""
            desc = v_data.get("series_intro") or v_data.get("description") or ""
            raw_vlist = list(v_data.get("video_list") or [])
            raw_vlist.sort(key=lambda item: int(item.get("vid_index") or item.get("episode_index") or 0) if str(item.get("vid_index") or item.get("episode_index") or "").isdigit() else 0)
            for idx, item in enumerate(raw_vlist, start=1):
                vid_val = str(item.get("vid") or "").strip()
                if not vid_val:
                    continue
                ep_num = int(item.get("vid_index")) if str(item.get("vid_index") or "").isdigit() and int(item.get("vid_index")) > 0 else idx
                episodes.append({
                    "ep": ep_num,
                    "url": vid_val,
                    "vid": vid_val,
                    "title": f"Episode {ep_num}",
                    "thumbnail": item.get("episode_cover") or item.get("cover") or cover,
                    "duration": item.get("duration"),
                    "is_locked": False,
                })
            episodes.sort(key=lambda x: x["ep"])

    # 2. Enrich metadata or fallback to web SSR if mobile detail was unreachable
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Referer": "https://hongguoduanju.com/"
    }
    try:
        if not title or not desc or not cover or not episodes:
            res = requests.get(detail_url, headers=headers, timeout=10)
            res.raise_for_status()
            start = res.text.find('_ROUTER_DATA = ')
            if start != -1:
                s = res.text[start + 15:]
                dec = json.JSONDecoder()
                json_data, _ = dec.raw_decode(s)
                dp = json_data.get('loaderData', {}).get('detail_page', {})
                sd = dp.get('seriesDetail', {})
                if sd:
                    if not title:
                        title = sd.get('series_name', f"Hongguo_{series_id}")
                    if not cover:
                        cover = sd.get('cover_url') or sd.get('series_cover', '')
                    if not desc:
                        desc = sd.get('description') or sd.get('series_intro', '')
                    if not episodes:
                        vid_list = sd.get('vid_list', [])
                        free_cnt = sd.get('accessible_episode_cnt', len(vid_list))
                        for i, vid in enumerate(vid_list):
                            ep_num = i + 1
                            episodes.append({
                                "ep": ep_num,
                                "url": vid,
                                "title": f"Episode {ep_num}",
                                "thumbnail": cover,
                                "is_locked": ep_num > free_cnt,
                            })
    except Exception as e:
        if not episodes:
            print(f"Error in fetch_hongguo_item_data: {e}")
            return None

    if not episodes:
        return None

    result = {
        "id": str(series_id),
        "title": title or f"Hongguo_{series_id}",
        "description": desc,
        "cover": cover,
        "episodes": episodes,
        "episodes_count": len(episodes),
        "subdomain": "hongguo",
        "provider": "hongguo",
        "final_url": detail_url
    }
    HONGGUO_ITEM_CACHE[clean_url] = result
    HONGGUO_ITEM_CACHE[detail_url] = result
    HONGGUO_ITEM_CACHE[target_url] = result
    if series_id:
        HONGGUO_ITEM_CACHE[str(series_id)] = result
    return result

ENCRYPT_INFO = {}

SIGN_PORT = 9099
SIGN_URL = f"http://127.0.0.1:{SIGN_PORT}/sign"
_SIGNER_PROC = None

def is_port_open(port=SIGN_PORT, host="127.0.0.1"):
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.5)
        r = s.connect_ex((host, port))
        s.close()
        return r == 0
    except Exception:
        return False

def ensure_unidbg_signer_running():
    global _SIGNER_PROC
    if is_port_open(SIGN_PORT):
        try:
            r = requests.post(SIGN_URL, json={"url": "https://api.test", "headers": {}}, timeout=2)
            if r.status_code == 200:
                return True
        except Exception:
            pass

    java_bin = os.path.join(BASE_DIR, "bin", "jre", "bin", "java.exe")
    sign_dir = os.path.join(BASE_DIR, "bin", "sign")
    sign_jar = os.path.join(sign_dir, "unidbg-sign.jar")

    if not os.path.exists(java_bin) or not os.path.exists(sign_jar):
        print(f"[Signer] Warning: JRE ({java_bin}) or JAR ({sign_jar}) not found.")
        return False

    cmd = [
        java_bin,
        "-Xmx512m",
        "-XX:+ExitOnOutOfMemoryError",
        "--add-opens", "java.base/java.lang=ALL-UNNAMED",
        "-cp", "unidbg-sign.jar",
        "com.hongguo.sign.FqTrace",
        "serve", str(SIGN_PORT)
    ]
    creation_flags = 0x08000000 if os.name == "nt" else 0
    try:
        _SIGNER_PROC = subprocess.Popen(
            cmd,
            cwd=sign_dir,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creation_flags
        )
    except Exception as e:
        print(f"[Signer] Error spawning unidbg signer: {e}")
        return False

    def _cleanup():
        global _SIGNER_PROC
        if _SIGNER_PROC and _SIGNER_PROC.poll() is None:
            try:
                _SIGNER_PROC.terminate()
                _SIGNER_PROC.wait(timeout=2)
            except Exception:
                try: _SIGNER_PROC.kill()
                except Exception: pass
    atexit.register(_cleanup)

    for _ in range(40):
        time.sleep(0.5)
        if is_port_open(SIGN_PORT):
            try:
                r = requests.post(SIGN_URL, json={"url": "https://api.test", "headers": {}}, timeout=2)
                if r.status_code == 200:
                    print(f"[Signer] Unidbg signer active on port {SIGN_PORT}")
                    return True
            except Exception:
                pass
    return False

def ensure_hongguo_signer_running():
    return ensure_unidbg_signer_running()

def call_hongguo_mobile_api(series_id: str, vid: str, force_refresh: bool = False) -> str:
    """
    Calls Hongguo V5 multi_video_model/preload/v1 API with pure-Python V5 Medusa/Helios
    signatures and anonymous device registration to obtain full-length 1080p streams.
    """
    vid_str = str(vid or "").strip()
    if vid_str and not vid_str.isdigit() and series_id and str(series_id).isdigit():
        item = (
            HONGGUO_ITEM_CACHE.get(str(series_id))
            or FANQIE_ITEM_CACHE.get(str(series_id))
            or fetch_hongguo_item_data(f"https://hongguoduanju.com/detail?series_id={series_id}")
        )
        if item and item.get("episodes"):
            for ep_obj in item["episodes"]:
                cand = str(ep_obj.get("vid") or ep_obj.get("url") or "")
                if cand.isdigit() and ep_obj.get("url") == vid_str:
                    vid_str = cand
                    break

    if vid_str.isdigit():
        if not force_refresh:
            cached = _get_cached_fanqie_stream(f"{series_id}_{vid_str}")
            if cached:
                return cached
        try:
            track = HONGGUO_V5_CLIENT.resolve_stream(vid_str, session=get_shared_session())
            if track and track.get("main_url"):
                main_url = track["main_url"]
                backup_url = track.get("backup_url", "")
                exp_ts = int(track.get("expire_time") or 0)
                meta_entry = {
                    "is_mobile": True,
                    "spade_a": track.get("spade_a", ""),
                    "kid": track.get("kid", ""),
                    "definition": track.get("definition", ""),
                    "codec_type": track.get("codec_type", ""),
                    "size": track.get("size", 0),
                    "duration": track.get("duration", 0.0),
                    "expire_time": exp_ts,
                    "backup_url": backup_url,
                }
                ENCRYPT_INFO[main_url] = meta_entry
                if backup_url:
                    ENCRYPT_INFO[backup_url] = dict(meta_entry, backup_url="")
                _set_cached_fanqie_stream(f"{series_id}_{vid_str}", main_url, exp_ts)
                print(
                    f"[Hongguo V5] Chosen {track.get('definition')} ({track.get('codec_type')}, "
                    f"{track.get('duration') or 0:.1f}s) for vid {vid_str}"
                )
                return main_url
        except Exception as exc:
            print(f"[Hongguo V5] V5 preload lookup error for {series_id}/{vid_str}: {exc}")

    return ""

def resolve_hongguo_episode_stream(series_id: str, vid: str, force_refresh: bool = False) -> str:
    return resolve_fanqie_episode_stream(series_id, vid, force_refresh=force_refresh)


DRAMAPOPS_PASSPHRASE = "aNXhq3c67fuBMc2ae942"
DRAMAPOPS_CDN_BASE = "https://image.verticalshortdrama.com/tos-sgcomm1-v-feadd6cf571b0a65-sg/"

def dramapops_headers(path, slug=""):
    import hmac, hashlib
    ts = str(int(time.time() * 1000))
    msg = f"{path}|{ts}"
    rs = hmac.new(DRAMAPOPS_PASSPHRASE.encode('utf-8'), msg.encode('utf-8'), hashlib.sha256).hexdigest()
    return {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
        'Referer': f'https://dramapops.co/watch/{slug}' if slug else 'https://dramapops.co/',
        'Origin': 'https://dramapops.co',
        'ts': ts,
        'rs': rs,
        'accept-language': 'en',
        'x-cdw-cid': '851994-web-client-session',
        'Accept': 'application/json, text/plain, */*',
    }

def fetch_dramapops_item_data(slug_or_id):
    slug = str(slug_or_id).replace("_", "-")
    path = f"/api/drama/wsid/{slug}"
    headers = dramapops_headers(path, slug)
    try:
        r = requests.get(f"https://dramapops.co{path}", headers=headers, timeout=15)
        if r.status_code != 200:
            path = f"/api/drama/{slug_or_id}"
            headers = dramapops_headers(path, slug)
            r = requests.get(f"https://dramapops.co{path}", headers=headers, timeout=15)
            if r.status_code != 200:
                return None
        data = r.json()
        drama_id = data.get("id", slug_or_id)
        web_safe_id = data.get("web_safe_id", slug)
        title = web_safe_id.replace("-", " ").title()
        poster_uri = data.get("poster_uri", "")
        cover = f"{DRAMAPOPS_CDN_BASE}{poster_uri}" if poster_uri else ""
        total_episodes = data.get("total_episode_count", 0)

        episodes = []
        for i in range(1, total_episodes + 1):
            episodes.append({
                "ep": i,
                "title": f"Episode {i}",
                "url": f"https://dramapops.co/watch/{web_safe_id}?ep={i}"
            })

        return {
            "id": drama_id,
            "title": title,
            "cover": cover,
            "description": f"DramaPops series: {title}",
            "final_url": f"https://dramapops.co/watch/{web_safe_id}",
            "slug": web_safe_id,
            "provider": "dramapops",
            "episodes": episodes
        }
    except Exception as e:
        print(f"Error fetching DramaPops item data for {slug_or_id}: {e}")
        return None

def resolve_dramapops_episode_stream(drama_id, ep):
    path = f"/api/drama/{drama_id}/{ep}?cdw_pi=true"
    slug = str(drama_id).replace("_", "-")
    headers = dramapops_headers(path, slug)
    try:
        r = requests.get(f"https://dramapops.co{path}", headers=headers, timeout=15)
        if r.status_code != 200:
            return None
        data = r.json()
        url_map = data.get("definitionUrlMap", {})
        if not url_map:
            return None
        for q in ["1080p", "720p", "540p", "480p", "360p"]:
            if q in url_map:
                stream_url = url_map[q]
                return stream_url.split("?")[0]
        chosen = next(iter(url_map.values()), None)
        return chosen.split("?")[0] if chosen else None
    except Exception as e:
        print(f"Error resolving DramaPops stream for {drama_id} ep {ep}: {e}")
        return None

def fetch_moboreels_show_data(drama_id, raw_url=""):
    try:
        detail_url = f"https://moboreels.dramafren.org/?api_route=detail&lang=en&id={drama_id}"
        r_det = smart_get(detail_url, subdomain="moboreels", timeout=20)
        m_det = re.search(r'\{.*\}', r_det.text, re.DOTALL)
        detail_data = json.loads(m_det.group(0)).get("data", {}) if m_det else {}
        
        title = detail_data.get("seriesName")
        if not title and raw_url:
            title = extract_title_from_url(raw_url).title()
        if not title:
            title = "MoboReels Drama"
            
        cover = detail_data.get("coverUrl", "")
        desc = detail_data.get("description", "")
        
        # Fetch episodes
        eps_url = f"https://moboreels.dramafren.org/?api_route=episodes&lang=en&id={drama_id}"
        r_eps = smart_get(eps_url, subdomain="moboreels", timeout=20)
        m_eps = re.search(r'\{.*\}', r_eps.text, re.DOTALL)
        eps_data = json.loads(m_eps.group(0)).get("data", {}) if m_eps else {}
        items = eps_data.get("items", [])
        
        episodes = []
        if isinstance(items, list) and items:
            for item in items:
                ep_num = item.get("episNum")
                if ep_num is not None:
                    episodes.append({
                        "ep": int(ep_num),
                        "title": f"Episode {ep_num}",
                        "url": f"https://moboreels.dramafren.org/index.php?page=watch&id={drama_id}&ep={ep_num}",
                        "vid": str(item.get("episId", ""))
                    })
        elif detail_data.get("chapterNum"):
            total_eps = int(detail_data["chapterNum"])
            for ep_num in range(1, total_eps + 1):
                episodes.append({
                    "ep": ep_num,
                    "title": f"Episode {ep_num}",
                    "url": f"https://moboreels.dramafren.org/index.php?page=watch&id={drama_id}&ep={ep_num}",
                    "vid": str(ep_num)
                })
        
        episodes.sort(key=lambda x: x["ep"])
        return {
            "id": str(drama_id),
            "title": title,
            "cover": cover,
            "description": desc,
            "episodes": episodes
        }
    except Exception as e:
        print(f"Error fetching MoboReels data for {drama_id}: {e}")
        return None

def resolve_moboreels_episode_stream(drama_id, ep_num):
    try:
        video_api_url = f"https://moboreels.dramafren.org/?api_route=video&lang=en&id={drama_id}&episNum={ep_num}"
        r = smart_get(video_api_url, subdomain="moboreels", timeout=20)
        m = re.search(r'\{.*\}', r.text, re.DOTALL)
        if m:
            data = json.loads(m.group(0))
            media_url = data.get("data", {}).get("mediaUrl")
            if media_url:
                import html
                return html.unescape(media_url)
    except Exception as e:
        print(f"Error resolving MoboReels stream for {drama_id} ep {ep_num}: {e}")
    return None

_DRAMANOVA_EP_MAP = {}

def fetch_dramanova_show_data(url_or_slug):
    try:
        if not url_or_slug.startswith("http"):
            url = f"https://dramanova.tv/drama/{url_or_slug}/"
        else:
            url = url_or_slug
        
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Referer": "https://dramanova.tv/"
        }
        r = requests.get(url, headers=headers, timeout=15)
        soup = BeautifulSoup(r.text, "html.parser")
        
        h1 = soup.find("h1")
        title = h1.text.strip() if h1 else "Dramanova Drama"
        
        cover = ""
        for img in soup.find_all("img"):
            src = img.get("src", "")
            if "wp-content/uploads" in src and any(ext in src.lower() for ext in [".jpg", ".png", ".webp", ".jpeg"]):
                cover = src
                break
                
        drama_id = ""
        m_id = re.search(r'/watch/(\d+)/', r.text)
        if m_id:
            drama_id = m_id.group(1)
            
        episodes = []
        seen_eps = set()
        for el in soup.find_all(attrs={"data-episode-id": True}):
            ep_id = el.get("data-episode-id")
            ep_num_str = el.get("data-episode-number")
            try:
                ep_num = int(ep_num_str) if ep_num_str else len(episodes) + 1
            except:
                ep_num = len(episodes) + 1
                
            if ep_num not in seen_eps:
                seen_eps.add(ep_num)
                episodes.append({
                    "ep": ep_num,
                    "title": f"Episode {ep_num}",
                    "url": f"https://dramanova.tv/watch/{drama_id}/{ep_id}/" if drama_id else "",
                    "vid": str(ep_id)
                })
                if drama_id:
                    _DRAMANOVA_EP_MAP[f"{drama_id}_{ep_num}"] = str(ep_id)
                    
        # Fallback to watch page if drama page had partial listing
        if not episodes and drama_id:
            watch_url = f"https://dramanova.tv/watch/{drama_id}/"
            r_w = requests.get(watch_url, headers=headers, timeout=15)
            soup_w = BeautifulSoup(r_w.text, "html.parser")
            for el in soup_w.find_all(attrs={"data-episode-id": True}):
                ep_id = el.get("data-episode-id")
                ep_num_str = el.get("data-episode-number")
                try: ep_num = int(ep_num_str)
                except: ep_num = len(episodes) + 1
                if ep_num not in seen_eps:
                    seen_eps.add(ep_num)
                    episodes.append({
                        "ep": ep_num,
                        "title": f"Episode {ep_num}",
                        "url": f"https://dramanova.tv/watch/{drama_id}/{ep_id}/",
                        "vid": str(ep_id)
                    })
                    _DRAMANOVA_EP_MAP[f"{drama_id}_{ep_num}"] = str(ep_id)

        episodes.sort(key=lambda x: x["ep"])
        return {
            "id": drama_id or "dramanova",
            "title": title,
            "cover": cover,
            "description": "",
            "episodes": episodes
        }
    except Exception as e:
        print(f"Error fetching Dramanova show data for {url_or_slug}: {e}")
        return None

def resolve_dramanova_stream(episode_id, drama_id=""):
    try:
        watch_url = f"https://dramanova.tv/watch/{drama_id}/{episode_id}/" if drama_id else "https://dramanova.tv/"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Referer": watch_url
        }
        r_w = requests.get(watch_url, headers=headers, timeout=15)
        m_nonce = re.search(r'window\.DramaNovaPlayerConfig\s*=\s*\{.*?"nonce"\s*:\s*"([^"]+)"', r_w.text)
        if not m_nonce:
            m_nonce = re.search(r'"nonce":"([^"]+)"', r_w.text)
        nonce = m_nonce.group(1) if m_nonce else ""
        
        auth_headers = {
            "User-Agent": headers["User-Agent"],
            "Referer": watch_url,
            "X-WP-Nonce": nonce,
            "Content-Type": "application/json"
        }
        r_auth = requests.post("https://dramanova.tv/wp-json/dramanova/v1/player/authorize",
                               headers=auth_headers,
                               json={"episode_id": int(episode_id)},
                               timeout=15)
        data = r_auth.json()
        return data.get("stream_url")
    except Exception as e:
        print(f"Error resolving Dramanova stream for ep_id {episode_id}: {e}")
        return None

def resolve_dramanova_stream_for_ep(show_id, ep_num, slug=None):
    key = f"{show_id}_{ep_num}"
    ep_id = _DRAMANOVA_EP_MAP.get(key)
    if not ep_id:
        fetch_dramanova_show_data(slug or show_id)
        ep_id = _DRAMANOVA_EP_MAP.get(key)
    if ep_id:
        return resolve_dramanova_stream(ep_id, show_id)
    return None

# ==============================================================================
# DRAMAORA ISOLATED EXTRACTOR MODULE
# ==============================================================================

DRAMAORA_KEY = "73a74wxa58179eef93"
DRAMAORA_PID = 1329
DRAMAORA_API_BASE = "https://vi.dramaora.tv/api/"
DRAMAORA_ITEM_CACHE = {}
DRAMAORA_STREAM_CACHE = {}

def get_dramaora_auth(ticket="", data_param=""):
    import hashlib
    import json
    import time
    import requests
    ts = str(int(time.time()))
    sign = hashlib.md5((DRAMAORA_KEY + ts).encode()).hexdigest()
    device_id = "fb8a2de311cd48a08691922fae364e2e"
    device_sig = hashlib.md5((device_id + str(DRAMAORA_PID) + DRAMAORA_KEY).encode()).hexdigest()
    payload = {
        "device": device_sig,
        "deviceId": device_id,
        "pageParamStorage": json.dumps({"cid": 0, "data": data_param}),
        "ticket": ticket,
        "sign": sign,
        "timestamp": ts,
        "lang": "en-us",
        "system_lang": "en-us",
        "pid": DRAMAORA_PID
    }
    headers = {
        "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15",
        "Referer": "https://vi.dramaora.tv/"
    }
    try:
        r = requests.post(f"{DRAMAORA_API_BASE}User/login", data=payload, headers=headers, timeout=12)
        res = r.json()
        if res.get("code") == 0:
            d = res.get("data", {})
            return d.get("token", ""), d.get("uid", 0)
    except Exception as e:
        print(f"[Dramaora] Auth error: {e}")
    return "", 0

def fetch_dramaora_item_data(target_url: str):
    import hashlib
    import json
    import re
    import time
    import requests
    from urllib.parse import urlparse, parse_qs

    clean_url = target_url.strip()
    if clean_url in DRAMAORA_ITEM_CACHE:
        return DRAMAORA_ITEM_CACHE[clean_url]

    parsed = urlparse(clean_url)
    qs = parse_qs(parsed.query)

    vid = qs.get("albumId", qs.get("vid", [""]))[0]
    eid = qs.get("episodeId", qs.get("eid", [""]))[0]
    data_param = qs.get("data", [""])[0]
    ticket = qs.get("ticket", [""])[0]

    if not vid:
        m_vid = re.search(r'albumId=(\d+)', clean_url) or re.search(r'vid=(\d+)', clean_url)
        if m_vid:
            vid = m_vid.group(1)

    if not eid:
        m_eid = re.search(r'episodeId=(\d+)', clean_url) or re.search(r'eid=(\d+)', clean_url)
        if m_eid:
            eid = m_eid.group(1)

    if not vid:
        return None

    token, uid = get_dramaora_auth(ticket, data_param)

    headers = {
        "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15",
        "Referer": clean_url
    }

    all_ep_items = []
    video_info = {}
    for page in range(1, 20):
        ts = str(int(time.time()))
        sign = hashlib.md5((DRAMAORA_KEY + ts).encode()).hexdigest()
        params = {
            "vid": str(vid),
            "eid": str(eid) if eid else "",
            "pagesize": 10,
            "page": page,
            "data": data_param,
            "token": token,
            "uid": uid,
            "sign": sign,
            "timestamp": ts,
            "lang": "en-us",
            "system_lang": "en-us",
            "pid": DRAMAORA_PID
        }
        try:
            r = requests.get(f"{DRAMAORA_API_BASE}Videocenter/getVideoDrama", params=params, headers=headers, timeout=12)
            res = r.json()
            if res.get("code") == 0:
                if not video_info and res.get("videoInfo"):
                    video_info = res["videoInfo"]
                page_items = res.get("list", [])
                if not page_items:
                    break
                all_ep_items.extend(page_items)
            else:
                break
        except Exception as e:
            print(f"[Dramaora] Failed fetching page {page} for vid {vid}: {e}")
            break

    title = video_info.get("vname", "Dramaora Series")
    cover = video_info.get("verticpic", "")
    intro = video_info.get("intro", "")

    episodes = []
    for idx, item in enumerate(all_ep_items, start=1):
        ep_num = item.get("episodeorder", idx)
        curr_eid = str(item.get("eid", ""))
        episodes.append({
            "ep": ep_num,
            "title": f"Episode {ep_num}",
            "url": clean_url,
            "vid": curr_eid,
            "eid": curr_eid,
            "data_param": data_param,
            "album_id": str(vid)
        })

    result = {
        "id": str(vid),
        "title": title,
        "cover": cover,
        "description": intro,
        "episodes": episodes,
        "data_param": data_param,
        "token": token,
        "uid": uid,
        "final_url": clean_url
    }
    DRAMAORA_ITEM_CACHE[clean_url] = result
    DRAMAORA_ITEM_CACHE[str(vid)] = result
    return result

def resolve_dramaora_episode_stream(drama_id: str, ep: int, target_url: str = None) -> str:
    import hashlib
    import time
    import requests
    cache_key = f"{drama_id}_{ep}"
    if cache_key in DRAMAORA_STREAM_CACHE:
        return DRAMAORA_STREAM_CACHE[cache_key]

    item_data = DRAMAORA_ITEM_CACHE.get(str(drama_id))
    if not item_data and target_url:
        item_data = fetch_dramaora_item_data(target_url)

    if not item_data:
        return None

    target_eid = None
    data_param = item_data.get("data_param", "")
    token = item_data.get("token", "")
    uid = item_data.get("uid", 0)

    for ep_obj in item_data.get("episodes", []):
        if ep_obj.get("ep") == ep:
            target_eid = ep_obj.get("eid")
            break

    if not target_eid and item_data.get("episodes"):
        try:
            target_eid = item_data["episodes"][ep - 1].get("eid")
        except:
            target_eid = None

    if not target_eid:
        return None

    if not token:
        token, uid = get_dramaora_auth("", data_param)

    headers = {
        "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15",
        "Referer": "https://vi.dramaora.tv/"
    }

    ts = str(int(time.time()))
    sign = hashlib.md5((DRAMAORA_KEY + ts).encode()).hexdigest()
    params = {
        "vid": str(drama_id),
        "eid": str(target_eid),
        "data": data_param,
        "token": token,
        "uid": uid,
        "sign": sign,
        "timestamp": ts,
        "lang": "en-us",
        "system_lang": "en-us",
        "pid": DRAMAORA_PID
    }

    try:
        r = requests.get(f"{DRAMAORA_API_BASE}Videocenter/getFreeVideoDrama", params=params, headers=headers, timeout=12)
        res = r.json()
        if res.get("code") == 0:
            for seg in res.get("data", []):
                seg_ep = seg.get("episodeorder")
                stream_url = seg.get("highUrl") or seg.get("sdUrl") or seg.get("url")
                if seg_ep and stream_url:
                    DRAMAORA_STREAM_CACHE[f"{drama_id}_{seg_ep}"] = stream_url
            if cache_key in DRAMAORA_STREAM_CACHE:
                return DRAMAORA_STREAM_CACHE[cache_key]
    except Exception as e:
        print(f"[Dramaora] Failed resolving stream for {drama_id} EP {ep}: {e}")

    return None



HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

SUBDOMAIN_COOKIES = {}
SUBDOMAIN_USER_AGENTS = {}
GLOBAL_DRAMAFREN_COOKIE = None
GLOBAL_DRAMAFREN_USER_AGENT = None
FLARESOLVERR_SESSION_ID = "df_session"

def get_headers_for_subdomain(subdomain):
    headers = HEADERS.copy()
    if subdomain == "toonspace":
        ts_auth = build_toonspace_auth_headers()
        headers["Origin"] = "https://toon.space"
        headers["Referer"] = "https://toon.space/"
        if "User-Agent" in ts_auth:
            headers["User-Agent"] = ts_auth["User-Agent"]
        elif "toonspace" in SUBDOMAIN_USER_AGENTS:
            headers["User-Agent"] = SUBDOMAIN_USER_AGENTS["toonspace"]
        if "Authorization" in ts_auth:
            headers["Authorization"] = ts_auth["Authorization"]
        if "Cookie" in ts_auth:
            headers["Cookie"] = ts_auth["Cookie"]
        return headers
    if subdomain:
        if subdomain in SUBDOMAIN_COOKIES:
            headers["Cookie"] = SUBDOMAIN_COOKIES[subdomain]
        elif GLOBAL_DRAMAFREN_COOKIE and subdomain not in ["fanqie", "qqvideo", "hongguo", "vibeshort", "toonspace", "meta_ads"]:
            headers["Cookie"] = GLOBAL_DRAMAFREN_COOKIE

        if subdomain in SUBDOMAIN_USER_AGENTS:
            headers["User-Agent"] = SUBDOMAIN_USER_AGENTS[subdomain]
        elif GLOBAL_DRAMAFREN_USER_AGENT and subdomain not in ["fanqie", "qqvideo", "hongguo", "vibeshort", "toonspace", "meta_ads"]:
            headers["User-Agent"] = GLOBAL_DRAMAFREN_USER_AGENT

        if subdomain == "fanqie":
            headers["Referer"] = "https://changdunovel.com/"
            headers["User-Agent"] = "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1"
        elif subdomain == "hongguo":
            headers["Referer"] = "https://changdunovel.com/"
            headers["User-Agent"] = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        elif subdomain == "vibeshort":
            headers["Referer"] = "https://vibeshort.org/"
        elif subdomain == "toonspace":
            headers["Referer"] = "https://toon.space/"
        elif subdomain == "meta_ads":
            headers["Referer"] = "https://www.facebook.com/"
        else:
            headers["Referer"] = f"https://{subdomain}.dramafren.org/"
    return headers

FLARESOLVERR_URL = os.getenv("FLARESOLVERR_URL", "http://localhost:8191/v1")

import socket
import time

def is_flaresolverr_running():
    try:
        with socket.create_connection(("127.0.0.1", 8191), timeout=1):
            return True
    except:
        return False

def ensure_flaresolverr_running():
    if is_flaresolverr_running():
        return True
    
    exe_path = os.path.join(BASE_DIR, "flaresolverr_bin", "flaresolverr.exe")
    if os.path.exists(exe_path):
        print("FlareSolverr is not running. Automatically launching FlareSolverr service in background...")
        try:
            creationflags = 0x08000000 if os.name == 'nt' else 0 # CREATE_NO_WINDOW
            fs_proc = subprocess.Popen(
                [exe_path],
                cwd=os.path.dirname(exe_path),
                creationflags=creationflags,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL
            )
            assign_subprocess_to_job(fs_proc)
            for _ in range(20):
                time.sleep(0.5)
                if is_flaresolverr_running():
                    print("FlareSolverr service successfully started!")
                    return True
        except Exception as e:
            print(f"Failed to auto-launch FlareSolverr: {e}")
    return False

def is_hongguo_signer_running():
    return True

def ensure_hongguo_signer_running():
    return True

class SmartResponse:
    def __init__(self, status_code, text, content=None, url=""):
        self.status_code = status_code
        self.text = text
        self.content = content if content is not None else text.encode("utf-8")
        self.url = url

    def json(self):
        import json, re
        t = self.text
        if "<pre>" in t:
            m = re.search(r'<pre>(.*?)</pre>', t, re.DOTALL | re.IGNORECASE)
            if m:
                t = m.group(1)
        return json.loads(t)

def solve_with_flaresolverr(target_url, subdomain=None):
    global GLOBAL_DRAMAFREN_COOKIE, GLOBAL_DRAMAFREN_USER_AGENT
    try:
        ensure_flaresolverr_running()
        headers = {"Content-Type": "application/json"}
        
        # Ensure persistent session exists to avoid cold-boot browser overhead
        payload = {
            "cmd": "request.get",
            "url": target_url,
            "session": FLARESOLVERR_SESSION_ID,
            "maxTimeout": 45000
        }
        try:
            r = requests.post(FLARESOLVERR_URL, json=payload, headers=headers, timeout=50)
            data = r.json()
        except Exception:
            data = {}

        # If session doesn't exist yet, create it and retry
        if data.get("status") != "ok" and "does not exist" in str(data.get("message", "")).lower():
            requests.post(FLARESOLVERR_URL, json={"cmd": "sessions.create", "session": FLARESOLVERR_SESSION_ID}, headers=headers, timeout=15)
            r = requests.post(FLARESOLVERR_URL, json=payload, headers=headers, timeout=50)
            data = r.json()
        elif data.get("status") != "ok":
            # Fallback to standard request.get
            r = requests.post(FLARESOLVERR_URL, json={"cmd": "request.get", "url": target_url, "maxTimeout": 45000}, headers=headers, timeout=50)
            data = r.json()

        if data.get("status") == "ok":
            sol = data["solution"]
            cookie_list = sol.get("cookies", [])
            cookie_str = "; ".join([f"{c['name']}={c['value']}" for c in cookie_list])
            ua = sol.get("userAgent")

            if cookie_str:
                if subdomain:
                    SUBDOMAIN_COOKIES[subdomain] = cookie_str
                # Global clearance cache for all *.dramafren.org subdomains
                if "dramafren.org" in target_url or (subdomain and subdomain not in ["fanqie", "qqvideo", "hongguo", "vibeshort", "toonspace"]):
                    GLOBAL_DRAMAFREN_COOKIE = cookie_str
            if ua:
                if subdomain:
                    SUBDOMAIN_USER_AGENTS[subdomain] = ua
                if "dramafren.org" in target_url or (subdomain and subdomain not in ["fanqie", "qqvideo", "hongguo", "vibeshort", "toonspace"]):
                    GLOBAL_DRAMAFREN_USER_AGENT = ua

            return SmartResponse(
                status_code=sol.get("status", 200),
                text=sol.get("response", ""),
                url=sol.get("url", target_url)
            )
    except Exception as e:
        print(f"FlareSolverr request failed for {target_url}: {e}")
    return None

def smart_get(url, params=None, subdomain=None, headers=None, session=None, timeout=60, allow_redirects=True, enable_flaresolverr=True, force_flaresolverr=False):
    if headers is None and subdomain:
        headers = get_headers_for_subdomain(subdomain)
    
    if params:
        from urllib.parse import urlencode
        full_url = f"{url}?{urlencode(params)}"
    else:
        full_url = url
        
    if session and hasattr(session, 'proxies') and session.proxies:
        proxies = session.proxies
    else:
        proxies = None

    try:
        if force_flaresolverr:
            res = SmartResponse(0, "") # Dummy to force fallback
        elif session:
            res = session.get(url, params=params, headers=headers, timeout=timeout, allow_redirects=allow_redirects, verify=False, proxies=proxies)
        else:
            res = requests.get(url, params=params, headers=headers, impersonate="chrome", timeout=timeout, allow_redirects=allow_redirects, verify=False, proxies=proxies)

            
        if force_flaresolverr or (enable_flaresolverr and (res.status_code in [403, 503] or "Just a moment..." in res.text or "challenges.cloudflare.com" in res.text)):
            if not force_flaresolverr:
                print(f"Cloudflare challenge detected on {full_url} (Status {res.status_code}). Attempting FlareSolverr fallback...")
            else:
                print(f"Forcing FlareSolverr for JS rendering on {full_url}...")
            fs_res = solve_with_flaresolverr(full_url, subdomain=subdomain)
            if fs_res and fs_res.status_code == 200:
                print(f"FlareSolverr successfully fetched {subdomain or full_url}!")
                return fs_res
        return res
    except Exception as e:
        if enable_flaresolverr:
            print(f"smart_get error on {full_url}: {e}. Trying FlareSolverr...")
            fs_res = solve_with_flaresolverr(full_url, subdomain=subdomain)
            if fs_res and fs_res.status_code == 200:
                return fs_res
        raise e


def extract_title_from_url(url):
    try:
        parsed = urlparse(url)
        path = parsed.path.strip("/")
        if not path:
            return ""
        
        segments = path.split("/")
        filtered = []
        for seg in segments:
            seg_lower = seg.lower()
            if seg.isdigit():
                continue
            if seg_lower in ["playlist", "movie", "watch", "detail", "index.php", "index.html"]:
                continue
            if "episode" in seg_lower:
                continue
            filtered.append(seg)
            
        if not filtered:
            return ""
            
        title_slug = max(filtered, key=len)
        title_slug = re.sub(r'[-_]\d+$', '', title_slug)
        title = title_slug.replace("-", " ").replace("_", " ").strip()
        return title
    except:
        return ""

class CookieRequest(BaseModel):
    subdomain: str
    cookie: str
    user_agent: Optional[str] = None

class SearchRequest(BaseModel):
    query: str

class ParseRequest(BaseModel):
    subdomain: str
    id: str
    slug: Optional[str] = None
    provider: Optional[str] = None

class DownloadRequest(BaseModel):
    subdomain: str
    id: str
    slug: Optional[str] = None
    provider: Optional[str] = None
    show_title: str
    original_title: Optional[str] = None
    description: Optional[str] = None
    cover: Optional[str] = None
    episodes: list[int]
    proxy: Optional[str] = None

# Queue status dictionary to track live progress
active_downloads = {}
active_tasks = {}
websocket_connections = set()

async def broadcast_status(data):
    for ws in list(websocket_connections):
        try:
            await ws.send_json(data)
        except:
            websocket_connections.remove(ws)

def clean_filename(name):
    return re.sub(r'[\\/*?:"<>|]', "", name).strip()

def map_domain_to_subdomain(url):
    parsed = urlparse(url)
    domain = parsed.netloc.lower()
    url_lower = url.lower()

    # Isolated Fanqie / Douyin / Changdu domain check
    if any(d in domain or d in url_lower for d in ["changdunovel.com", "fanqienovel.com", "fanqie.com", "fqnovel.com", "douyin.com", "iesdouyin.com", "novelquickapp.com", "applink.novelquickapp.com"]):
        return "fanqie"

    # Isolated Tencent / QQ Video domain check
    if any(d in domain or d in url_lower for d in ["v.qq.com", "m.v.qq.com", "qq.com/channel/mini_series", "video.qq.com"]):
        return "qqvideo"

    # Isolated VibeShort domain check
    if any(d in domain or d in url_lower for d in ["vibeshort.org", "vibeshort"]):
        return "vibeshort"

    # Isolated Hongguo domain check
    if any(d in domain or d in url_lower for d in ["hongguoduanju.com", "hongguo"]):
        return "hongguo"

    # Isolated Toon.Space domain check (prevents dramafren fallback)
    if ToonSpaceProvider.is_toonspace_url(url) or domain in ("toon.space", "www.toon.space"):
        return "toonspace"

    # Isolated Meta Ad Library check
    if MetaAdsProvider.is_supported_url(url):
        return "meta_ads"

    # Isolated Dramaora domain check
    if any(d in domain or d in url_lower for d in ["dramaora.tv", "dramaora"]):
        return "dramaora"

    # Check for direct subdomain
    for sub in SUBDOMAINS:
        if f"{sub}.dramafren.org" in domain:
            return sub
            
# Check for original platforms
    if "flickreels.net" in domain or "flickreels" in domain:
        return "flickreels"
    if "dramabox.com" in domain or "dramabox.app" in domain or "dramaboxapp.com" in domain or "dramaboxdb.com" in domain:
        return "dramabox"
    if "goodshort.com" in domain:
        return "goodshort"
    if "netshort.com" in domain:
        return "netshort"
    if "reelshort.com" in domain:
        return "reelshort"
    if "mydramawave.com" in domain or "dramawave.com" in domain or "dramawave" in domain:
        return "dramawave"
    if "shorttv.live" in domain or "shorttv" in domain or "shortmax.com" in domain or "shortmax" in domain:
        return "shortmax"
    if "stardusttv.com" in domain or "stardusttv.net" in domain or "stardusttv" in domain:
        return "stardusttv"
    if "flextv.cc" in domain or "flextv.tv" in domain:
        return "flextv"
    if "starshort.com" in domain or "starshort.tv" in domain:
        return "starshort"
    if "dramabite.media" in domain or "dramabite" in domain:
        return "dramabite"
    if "dramapops.co" in domain or "dramapops" in domain:
        return "dramapops"
    if "moboreels.com" in domain or "moboreels" in domain:
        return "moboreels"
    if "microdrama" in domain:
        return "microdrama"
    if "shortwave" in domain:
        return "shortwave"
    if "dramanova.tv" in domain or "dramanova" in domain:
        return "dramanova"
    if "reelfren" in domain:
        return "reelfren"
        
    return "flickreels"  # Fallback

async def search_subdomain_async(subdomain, title, request_headers=None):
    if subdomain == "vibeshort":
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, lambda: search_vibeshort(title))
    if subdomain == "toonspace":
        loop = asyncio.get_running_loop()
        ts_headers = build_toonspace_auth_headers(request_headers)
        try:
            return await loop.run_in_executor(
                None,
                lambda: TOONSPACE_PROVIDER.search_series(title, request_headers=ts_headers),
            )
        except Exception as e:
            print(f"[ToonSpace] Search failed: {e}")
            return []
    if subdomain in ["fanqie", "qqvideo", "hongguo"]:
        return []
    search_url = f"https://{subdomain}.dramafren.org/index.php"
    params = {
        "page": "search_result",
        "q": title,
        "lang": "en"
    }
    loop = asyncio.get_running_loop()
    try:
        r = await loop.run_in_executor(None, lambda: smart_get(search_url, params=params, subdomain=subdomain, timeout=10, enable_flaresolverr=False))
        if r.status_code != 200:
            return []
            
        soup = BeautifulSoup(r.text, "html.parser")
        links = soup.find_all("a")
        results = []
        seen = set()
        
        for link in links:
            href = link.get("href", "")
            text = link.get_text().strip()
            if href and "detail" in href:
                parsed_href = urlparse(href)
                query_params = parse_qs(parsed_href.query)
                drama_id = query_params.get("id", [None])[0]
                if drama_id and drama_id not in seen:
                    seen.add(drama_id)
                    text = " ".join(text.split())
                    # Clean fire emoji and segment counts from text
                    text = re.sub(r'^[^\w]*\d+\s*', '', text) # remove counts/emoji prefix
                    results.append({
                        "subdomain": subdomain,
                        "id": drama_id,
                        "title": text,
                        "url": f"https://{subdomain}.dramafren.org/index.php?page=detail&id={drama_id}&bookId={drama_id}&lang=en"
                    })
                    
        if not results:
            api_search_url = f"https://{subdomain}.dramafren.org/?api_route=search&lang=en&q={title}"
            r_api = await loop.run_in_executor(None, lambda: smart_get(api_search_url, subdomain=subdomain, timeout=10, enable_flaresolverr=False))
            if r_api.status_code == 200:
                api_text = r_api.text
                if "<pre>" in api_text:
                    m = re.search(r'<pre>(.*?)</pre>', api_text, re.DOTALL | re.IGNORECASE)
                    if m: api_text = m.group(1)
                try:
                    data = json.loads(api_text)
                    for d in data.get("dramas", []):
                        drama_id = str(d.get("id"))
                        d_title = d.get("title", "Unknown Drama")
                        if drama_id and drama_id not in seen:
                            seen.add(drama_id)
                            results.append({
                                "subdomain": subdomain,
                                "id": drama_id,
                                "title": d_title,
                                "url": f"https://{subdomain}.dramafren.org/index.php?page=detail&id={drama_id}&bookId={drama_id}&lang=en"
                            })
                except:
                    pass
                    
        return results
    except Exception as e:
        print(f"Error searching {subdomain}: {e}")
        return []

@app.get("/")
async def root():
    return FileResponse(
        os.path.join(BASE_DIR, "index.html"),
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
    )

@app.get("/favicon.ico")
async def favicon():
    return FileResponse(os.path.join(BASE_DIR, "favicon.ico"))

@app.get("/api/proxy_image")
async def proxy_image(url: str):
    if not url or not url.startswith("http") or "127.0.0.1" in url or "localhost" in url:
        raise HTTPException(status_code=400, detail="Invalid image URL")
    
    clean_url = url.split('|')[0].strip()
    if clean_url in IMAGE_CACHE:
        cached_content, cached_type = IMAGE_CACHE[clean_url]
        return Response(content=cached_content, media_type=cached_type, headers={
            "Cache-Control": "public, max-age=86400"
        })
        
    loop = asyncio.get_running_loop()
    
    def _fetch_image(target_u: str):
        from curl_cffi import requests as cffi_requests
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8"
        }
        # 1. Try curl_cffi with chrome impersonation
        try:
            r = cffi_requests.get(target_u, headers=headers, impersonate="chrome", timeout=12)
            if r.status_code == 200 and r.content and len(r.content) > 1000:
                media_type = r.headers.get("Content-Type", "image/jpeg")
                return r.content, media_type
        except Exception:
            pass

        # 2. Try standard requests
        try:
            r = requests.get(target_u, headers=headers, timeout=12)
            if r.status_code == 200 and r.content and len(r.content) > 1000:
                media_type = r.headers.get("Content-Type", "image/jpeg")
                return r.content, media_type
        except Exception:
            pass

        # 3. Try alternate scheme or host for ByteDance CDN
        if "byteimg.com" in target_u:
            if target_u.startswith("https://"):
                http_u = "http://" + target_u[len("https://"):]
                try:
                    r = requests.get(http_u, headers=headers, timeout=12)
                    if r.status_code == 200 and r.content and len(r.content) > 1000:
                        return r.content, r.headers.get("Content-Type", "image/jpeg")
                except Exception:
                    pass
            
            if "-sign" not in target_u:
                for alt_host in ["p3-novel.byteimg.com", "p6-novel.byteimg.com", "p9-novel.byteimg.com"]:
                    if alt_host not in target_u:
                        try:
                            alt_u = re.sub(r'p\d+(-[a-z]+)?\.byteimg\.com', alt_host, target_u)
                            r = requests.get(alt_u, headers=headers, timeout=10)
                            if r.status_code == 200 and r.content and len(r.content) > 1000:
                                return r.content, r.headers.get("Content-Type", "image/jpeg")
                        except Exception:
                            pass
            else:
                for alt_host in ["p9-novel-sign.byteimg.com", "p6-novel-sign.byteimg.com"]:
                    if alt_host not in target_u:
                        try:
                            alt_u = re.sub(r'p\d+(-[a-z]+)?\.byteimg\.com', alt_host, target_u)
                            r = requests.get(alt_u, headers=headers, timeout=10)
                            if r.status_code == 200 and r.content and len(r.content) > 1000:
                                return r.content, r.headers.get("Content-Type", "image/jpeg")
                        except Exception:
                            pass
        return None, None

    img_data, mime_type = await loop.run_in_executor(None, lambda: _fetch_image(clean_url))
    if img_data and mime_type:
        if len(IMAGE_CACHE) > 500:
            IMAGE_CACHE.clear()
        IMAGE_CACHE[clean_url] = (img_data, mime_type)
        return Response(content=img_data, media_type=mime_type, headers={
            "Cache-Control": "public, max-age=86400"
        })

    # SVG fallback poster if image host is completely unreachable
    svg_fallback = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="300" height="400" viewBox="0 0 300 400">'
        '<rect width="100%" height="100%" fill="#0f172a"/>'
        '<rect x="2" y="2" width="296" height="396" fill="none" stroke="#334155" stroke-width="2" rx="8"/>'
        '<circle cx="150" cy="180" r="36" fill="#1e293b"/>'
        '<polygon points="144,166 166,180 144,194" fill="#38bdf8"/>'
        '<text x="150" y="250" text-anchor="middle" fill="#94a3b8" font-family="sans-serif" font-size="15" font-weight="600">SHORT FILM</text>'
        '</svg>'
    )
    return Response(content=svg_fallback.encode('utf-8'), media_type="image/svg+xml", status_code=200)


class SettingsRequest(BaseModel):
    gemini_key: Optional[str] = None
    stability_key: Optional[str] = None

@app.post("/api/settings")
async def save_settings(req: SettingsRequest):
    if req.gemini_key is not None:
        clean_gem = req.gemini_key.strip()
        os.environ["GEMINI_API_KEY"] = clean_gem
        if ai_pipeline:
            ai_pipeline.GEMINI_API_KEY = clean_gem
    if req.stability_key is not None:
        clean_stab = req.stability_key.strip()
        os.environ["STABILITY_API_KEY"] = clean_stab
        if ai_pipeline:
            ai_pipeline.STABILITY_API_KEY = clean_stab
            
    # Save to .env in BASE_DIR and also local working directory
    env_path = os.path.join(BASE_DIR, ".env")
    try:
        with open(env_path, "w", encoding="utf-8") as f:
            f.write(f'GEMINI_API_KEY="{os.environ.get("GEMINI_API_KEY", "")}"\n')
            f.write(f'STABILITY_API_KEY="{os.environ.get("STABILITY_API_KEY", "")}"\n')
    except Exception as e:
        print(f"Error saving .env to {env_path}: {e}")
        
    return {"status": "success"}

@app.get("/api/settings")
async def get_settings():
    env_path = os.path.join(BASE_DIR, ".env")
    if os.path.exists(env_path):
        dotenv.load_dotenv(env_path, override=True)
    if ai_pipeline and os.environ.get("GEMINI_API_KEY"):
        ai_pipeline.GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY").strip()
    return {
        "gemini_key": os.environ.get("GEMINI_API_KEY", ""),
        "stability_key": os.environ.get("STABILITY_API_KEY", "")
    }

@app.post("/api/cookies")
async def save_cookies(req: CookieRequest):
    sub = req.subdomain.strip()
    cookie_str = req.cookie.strip()
    ua_str = req.user_agent.strip() if req.user_agent else None
    
    if cookie_str:
        SUBDOMAIN_COOKIES[sub] = cookie_str
    elif sub in SUBDOMAIN_COOKIES:
        del SUBDOMAIN_COOKIES[sub]
        
    if ua_str:
        SUBDOMAIN_USER_AGENTS[sub] = ua_str
    elif sub in SUBDOMAIN_USER_AGENTS:
        del SUBDOMAIN_USER_AGENTS[sub]
        
    return {"status": "ok", "message": f"Cookies updated for {sub}"}

@app.get("/api/cookies")
async def get_cookies():
    masked = {}
    for sub, cookie in SUBDOMAIN_COOKIES.items():
        if len(cookie) > 20:
            masked[sub] = cookie[:15] + "..." + cookie[-15:]
        else:
            masked[sub] = cookie
    return {"active_cookies": masked}

def extract_all_urls(text: str) -> list[str]:
    if not text:
        return []
    
    # 1. Regex find all standard URLs starting with http:// or https://
    found = re.findall(r'https?://[^\s,;"\'<>]+', text)
    
    # 2. Also check split tokens for bare domains if no full URLs found
    if not found:
        tokens = re.split(r'[\r\n,\s;]+', text)
        for tok in tokens:
            t = tok.strip().rstrip('.,;')
            if not t:
                continue
            if t.startswith("http://") or t.startswith("https://"):
                found.append(t)
            elif any(d in t.lower() for d in [
                "novelquickapp.com", "fqnovel.com", "changdunovel.com", "douyin.com",
                "dramafren.org", "flickreels.net", "dramaboxdb.com", "shortmax.org",
                "moboreels.com", "dramanova.tv", "vibeshort.com", "qq.com", "toon.space", "facebook.com/ads/library"
            ]):
                found.append("https://" + t)
    
    # Deduplicate while preserving ordering
    unique_urls = []
    seen = set()
    for u in found:
        cleaned = u.strip().rstrip('.,;')
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            unique_urls.append(cleaned)
    return unique_urls

async def resolve_url_to_results(raw_url: str, request_headers: Optional[dict] = None) -> list[dict]:
    raw_url = raw_url.strip()
    if not raw_url.startswith("http://") and not raw_url.startswith("https://"):
        raw_url = "https://" + raw_url
        
    subdomain = map_domain_to_subdomain(raw_url)
    loop = asyncio.get_running_loop()
    
    # Isolated Fanqie URL handler
    if subdomain == "fanqie":
        if not raw_url.startswith("http"):
            return []
        fanqie_item = await loop.run_in_executor(None, lambda: fetch_fanqie_item_data(raw_url))
        if fanqie_item:
            ep_count = len(fanqie_item.get("episodes", [])) or len(fanqie_item.get("chapter_ids", []))
            return [{
                "subdomain": "fanqie",
                "id": fanqie_item["id"],
                "title": fanqie_item["title"],
                "slug": raw_url,
                "provider": "fanqie",
                "url": fanqie_item.get("final_url", raw_url),
                "cover_url": fanqie_item.get("cover", ""),
                "episodes_count": ep_count
            }]
        return []

    # Isolated Tencent / QQ Video URL handler
    if subdomain == "qqvideo":
        if not raw_url.startswith("http"):
            return []
        if "channel/mini_series" in raw_url:
            qq_items = await loop.run_in_executor(None, fetch_qqvideo_channel_mini_series)
            return qq_items or []
        qq_item = await loop.run_in_executor(None, lambda: fetch_qqvideo_item_data(raw_url))
        if qq_item:
            return [{
                "subdomain": "qqvideo",
                "id": qq_item["id"],
                "title": qq_item["title"],
                "slug": raw_url,
                "provider": "qqvideo",
                "url": qq_item.get("final_url", raw_url),
                "cover_url": qq_item.get("cover", "")
            }]
        return []

    # Isolated Hongguo URL handler
    if subdomain == "hongguo":
        if not raw_url.startswith("http"):
            return []
        hongguo_item = await loop.run_in_executor(None, lambda: fetch_hongguo_item_data(raw_url))
        if hongguo_item:
            series_id = extract_hongguo_id(raw_url)
            ep_count = len(hongguo_item.get("episodes", []))
            return [{
                "subdomain": "hongguo",
                "id": series_id,
                "title": hongguo_item["title"],
                "slug": raw_url,
                "provider": "hongguo",
                "url": hongguo_item.get("final_url", raw_url),
                "cover_url": hongguo_item.get("cover", ""),
                "episodes_count": ep_count
            }]
        return []

    # Isolated VibeShort URL handler
    if subdomain == "vibeshort":
        if not raw_url.startswith("http"):
            return []
        vibe_item = await loop.run_in_executor(None, lambda: fetch_vibeshort_item_data(raw_url))
        if vibe_item:
            return [{
                "subdomain": "vibeshort",
                "id": vibe_item["id"],
                "title": vibe_item["title"],
                "slug": vibe_item["slug"],
                "provider": "vibeshort",
                "url": vibe_item.get("final_url", raw_url),
                "cover_url": vibe_item.get("cover", "")
            }]
        return []

    # Isolated Meta Ad Library URL handler
    if subdomain == "meta_ads":
        if not raw_url.startswith("http"):
            return []
        meta_item = await loop.run_in_executor(None, lambda: META_ADS_PROVIDER.scan_url(raw_url))
        if meta_item:
            return [{
                "subdomain": "meta_ads",
                "id": meta_item["id"],
                "title": meta_item["title"],
                "slug": meta_item["slug"],
                "provider": "meta_ads",
                "url": meta_item.get("final_url", raw_url),
                "cover_url": meta_item.get("cover", ""),
                "episodes_count": meta_item.get("episodes_count", 0),
            }]
        return []

    # Isolated Toon.Space URL handler (strict domain isolation — never falls back to dramafren)
    if subdomain == "toonspace":
        if not raw_url.startswith("http"):
            return []
        ts_headers = build_toonspace_auth_headers(request_headers)
        ts_item = await loop.run_in_executor(
            None,
            lambda: TOONSPACE_PROVIDER.scan_content(raw_url, request_headers=ts_headers),
        )
        if ts_item:
            return [{
                "subdomain": "toonspace",
                "id": ts_item["id"],
                "title": ts_item["title"],
                "slug": ts_item.get("final_url") or ts_item["slug"],
                "url_slug": ts_item["slug"],
                "tab": ts_item.get("tab", "movies"),
                "provider": "toonspace",
                "url": ts_item.get("final_url", raw_url),
                "cover_url": ts_item.get("cover", ""),
                "episodes_count": ts_item.get("episodes_count", 0),
                "catalogue_total": ts_item.get("catalogue_total", ts_item.get("episodes_count", 0)),
                "discovered_count": ts_item.get("discovered_count", ts_item.get("episodes_count", 0)),
                "downloadable_count": ts_item.get("downloadable_count", ts_item.get("ready_count", 0)),
                "missing_count": ts_item.get("missing_count", 0),
                "duplicate_count": ts_item.get("duplicate_count", 0),
                "movies_count": ts_item.get("movies_count", 0),
                "anime_count": ts_item.get("anime_count", 0),
                "comic_episodes_count": ts_item.get("comic_episodes_count", 0),
                "free_episodes_count": ts_item.get("free_episodes_count", 0),
                "premium_episodes_count": ts_item.get("premium_count", 0),
            }]
        return []

    # Isolated Dramaora URL handler
    if subdomain == "dramaora":
        if not raw_url.startswith("http"):
            return []
        dramaora_item = await loop.run_in_executor(None, lambda: fetch_dramaora_item_data(raw_url))
        if dramaora_item:
            return [{
                "subdomain": "dramaora",
                "id": dramaora_item["id"],
                "title": dramaora_item["title"],
                "slug": raw_url,
                "provider": "dramaora",
                "url": dramaora_item.get("final_url", raw_url),
                "cover_url": dramaora_item.get("cover", ""),
                "episodes_count": len(dramaora_item.get("episodes", []))
            }]
        return []

    # Isolated DramaPops URL handler
    if subdomain == "dramapops":
        if not raw_url.startswith("http"):
            return []
        m_pop = re.search(r'/(?:watch|drama)/([a-zA-Z0-9_\-]+)', raw_url)
        if m_pop:
            slug = m_pop.group(1)
            pop_item = await loop.run_in_executor(None, lambda: fetch_dramapops_item_data(slug))
            if pop_item:
                return [{
                    "subdomain": "dramapops",
                    "id": pop_item["id"],
                    "title": pop_item["title"],
                    "slug": slug,
                    "provider": "dramapops",
                    "url": raw_url,
                    "cover_url": pop_item.get("cover", "")
                }]
        return []

    # Isolated StardustTV primary URL handler
    if subdomain == "stardusttv":
        match_stardust = re.search(r'/episodes/(?:(\d+)-)?(.+?)-(\d+)(?:[/?#]|$)', raw_url)
        if match_stardust:
            drama_id = match_stardust.group(3)
            slug = match_stardust.group(2)
            return [{
                "subdomain": "stardusttv",
                "id": drama_id,
                "title": "URL Resolved Show",
                "slug": slug,
                "url": raw_url,
                "cover_url": ""
            }]

    # Isolated MoboReels URL handler
    if subdomain == "moboreels" or "moboreels.com" in raw_url:
        match_mobo = re.search(r'/drama/(?:.+?)-(\d+)', raw_url)
        if not match_mobo:
            match_mobo = re.search(r'id=(\d+)', raw_url)
        if match_mobo:
            drama_id = match_mobo.group(1)
            slug_match = re.search(r'/drama/(.+?)-\d+', raw_url)
            slug = slug_match.group(1) if slug_match else ""
            mobo_item = await loop.run_in_executor(None, lambda: fetch_moboreels_show_data(drama_id, raw_url))
            return [{
                "subdomain": "moboreels",
                "id": str(drama_id),
                "title": mobo_item.get("title", slug.replace("-", " ").title() if slug else "MoboReels Drama"),
                "slug": slug,
                "provider": "moboreels",
                "url": raw_url,
                "cover_url": mobo_item.get("cover", "") if mobo_item else ""
            }]

    # Isolated Dramanova URL handler
    if subdomain == "dramanova" or "dramanova.tv" in raw_url:
        match_slug = re.search(r'/drama/([^/?#]+)', raw_url)
        match_watch = re.search(r'/watch/(\d+)/(\d+)', raw_url)
        slug = match_slug.group(1) if match_slug else ("scrap-alpha" if "scrap-alpha" in raw_url else "")
        show_id = match_watch.group(1) if match_watch else slug
        nova_item = await loop.run_in_executor(None, lambda: fetch_dramanova_show_data(raw_url or slug))
        return [{
            "subdomain": "dramanova",
            "id": nova_item.get("id", show_id or slug) if nova_item else (show_id or slug),
            "title": nova_item.get("title", slug.replace("-", " ").title() if slug else "Dramanova Drama") if nova_item else "Dramanova Drama",
            "slug": slug,
            "provider": "dramanova",
            "url": raw_url,
            "cover_url": nova_item.get("cover", "") if nova_item else ""
        }]

    # If it is a direct dramafren detail link
    if "dramafren.org" in raw_url:
        parsed = urlparse(raw_url)
        query_params = parse_qs(parsed.query)
        drama_id = query_params.get("id", [None])[0]
        if not drama_id:
            drama_id = query_params.get("bookId", [None])[0]
        slug = query_params.get("slug", [None])[0]
        
        provider = None
        if not drama_id:
            match = re.search(r'/(?:drama|watch)/([^/]+)/(\d+)-([^?]+)', raw_url)
            if match:
                provider = match.group(1)
                drama_id = match.group(2)
                slug = match.group(3)

        if drama_id:
            return [{
                "subdomain": subdomain,
                "id": drama_id,
                "title": "URL Resolved Show",
                "slug": slug,
                "provider": provider,
                "url": raw_url,
                "cover_url": ""
            }]
            
    # If it is an original platform URL, resolve via input_raw
    resolve_url = f"https://{subdomain}.dramafren.org/index.php"
    params = {"input_raw": raw_url, "lang": "en"}
    try:
        r = await loop.run_in_executor(None, lambda: smart_get(resolve_url, params=params, subdomain=subdomain, allow_redirects=True, timeout=60, enable_flaresolverr=True))
        parsed_final = urlparse(r.url)
        query_params = parse_qs(parsed_final.query)
        drama_id = query_params.get("id", [None])[0]
        if not drama_id:
            drama_id = query_params.get("bookId", [None])[0]
        slug = query_params.get("slug", [None])[0]
        if drama_id:
            return [{
                "subdomain": subdomain,
                "id": drama_id,
                "slug": slug,
                "title": "URL Resolved Show",
                "url": r.url,
                "cover_url": ""
            }]
    except Exception as e:
        print(f"Redirection resolution failed for {raw_url}: {str(e)}")
        
    # For URL inputs, if exact resolution fails, try to fallback to title search
    extracted_title = extract_title_from_url(raw_url)
    if extracted_title:
        print(f"Exact resolution failed for {raw_url}, falling back to title search: {extracted_title}")
        tasks = [search_subdomain_async(sub, extracted_title) for sub in SUBDOMAINS]
        all_results = await asyncio.gather(*tasks, return_exceptions=True)
        flat = []
        for res in all_results:
            if isinstance(res, list):
                flat.extend(res)
        if flat:
            return flat

    return []

@app.post("/api/search")
async def search_drama(req: SearchRequest, request: Request = None):
    req_headers = build_toonspace_auth_headers(dict(request.headers), from_http_request=True) if request else None
    query = req.query.strip()
    if not query:
        raise HTTPException(status_code=400, detail="Query cannot be empty")
        
    urls = extract_all_urls(query)
    
    if len(urls) > 1:
        print(f"Batch searching {len(urls)} URLs concurrently...")
        tasks = [resolve_url_to_results(u, request_headers=req_headers) for u in urls]
        resolved = await asyncio.gather(*tasks, return_exceptions=True)
        results = []
        for r in resolved:
            if isinstance(r, list):
                results.extend(r)
            elif isinstance(r, Exception):
                print(f"Error resolving batch URL: {r}")
        return {
            "source": "multi_url",
            "results": results,
            "total_urls": len(urls)
        }
    elif len(urls) == 1:
        try:
            res = await resolve_url_to_results(urls[0], request_headers=req_headers)
        except ToonSpaceURLValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except ToonSpaceAPIError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except RuntimeError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        if res:
            return {
                "source": "url",
                "results": res
            }
        else:
            raise HTTPException(status_code=404, detail="Exact movie from this link could not be found. It might not be available on the platform yet.")
    else:
        # Search across all subdomains concurrently by text query
        print(f"Searching concurrently for '{query}' across all subdomains...")
        tasks = [search_subdomain_async(sub, query, request_headers=req_headers) for sub in SUBDOMAINS]
        all_results = await asyncio.gather(*tasks)
        flat_results = [item for sublist in all_results for item in sublist]
        return {
            "source": "search",
            "results": flat_results
        }

@app.post("/api/parse")
async def parse_drama(req: ParseRequest, request: Request = None):
    loop = asyncio.get_running_loop()
    req_headers = build_toonspace_auth_headers(dict(request.headers), from_http_request=True) if request else None
    # Call internal parser
    result = await _parse_drama_internal(req, request_headers=req_headers)
    
    # Run through AI Pipeline for Translation (skip Meta Ad Library advertiser pages)
    if ai_pipeline and req.subdomain != "meta_ads":
        try:
            result["original_title"] = result["title"]
            ai_data = await loop.run_in_executor(None, lambda: ai_pipeline.translate_and_generate_text(result["title"], result.get("description", "")))
            if ai_data:
                result["title"] = ai_data.get("title", result["title"])
                result["description"] = ai_data.get("description", result.get("description", ""))
        except Exception as e:
            print(f"AI Translation hook failed: {e}")
            
    return result

async def _parse_drama_internal(req: ParseRequest, request_headers: Optional[dict] = None):
    loop = asyncio.get_running_loop()
    title = ""
    cover_url = ""
    try:
        # Isolated Fanqie parser
        if req.subdomain == "fanqie":
            target_url = req.slug if (req.slug and req.slug.startswith("http")) else f"https://v.douyin.com/{req.id}/"
            fanqie_item = await loop.run_in_executor(None, lambda: fetch_fanqie_item_data(target_url))
            if not fanqie_item:
                raise HTTPException(status_code=404, detail="Exact episode or series from this link could not be found.")
            return {
                "id": fanqie_item["id"],
                "series_id": fanqie_item.get("series_id", ""),
                "title": fanqie_item["title"],
                "cover": fanqie_item["cover"],
                "description": fanqie_item["description"],
                "selected_episode_index": fanqie_item.get("selected_episode_index"),
                "episodes": fanqie_item["episodes"]
            }

        # Isolated Tencent / QQ Video parser
        if req.subdomain == "qqvideo":
            target_url = req.slug if (req.slug and req.slug.startswith("http")) else f"https://v.qq.com/x/cover/{req.id}.html"
            qq_item = await loop.run_in_executor(None, lambda: fetch_qqvideo_item_data(target_url))
            return {
                "title": qq_item["title"],
                "cover": qq_item.get("cover", ""),
                "description": qq_item.get("description", ""),
                "episodes": qq_item.get("episodes", [])
            }

        # Isolated Hongguo parser
        if req.subdomain == "hongguo":
            target_url = req.slug if (req.slug and req.slug.startswith("http")) else f"https://hongguoduanju.com/detail?series_id={req.id}"
            hongguo_item = await loop.run_in_executor(None, lambda: fetch_hongguo_item_data(target_url))
            if hongguo_item:
                return {
                    "title": hongguo_item["title"],
                    "cover": hongguo_item.get("cover", ""),
                    "description": hongguo_item.get("description", ""),
                    "episodes": hongguo_item.get("episodes", [])
                }
            raise HTTPException(status_code=404, detail="Failed to fetch Hongguo episodes")
                
        # Isolated VibeShort parser
        if req.subdomain == "vibeshort":
            target_url = req.slug if (req.slug and req.slug.startswith("http")) else f"https://vibeshort.org/watch/{req.slug or req.id}/1"
            vibe_item = await loop.run_in_executor(None, lambda: fetch_vibeshort_item_data(target_url))
            return {
                "title": vibe_item["title"],
                "cover": vibe_item.get("cover", ""),
                "description": vibe_item.get("description", ""),
                "episodes": vibe_item.get("episodes", [])
            }

        # Isolated Meta Ad Library parser
        if req.subdomain == "meta_ads":
            target_url = req.slug if (req.slug and req.slug.startswith("http")) else req.id
            try:
                meta_item = await loop.run_in_executor(None, lambda: META_ADS_PROVIDER.scan_url(target_url))
            except Exception as exc:
                raise HTTPException(status_code=404, detail=str(exc))
            return {
                "id": meta_item["id"],
                "slug": meta_item["slug"],
                "provider": "meta_ads",
                "title": meta_item["title"],
                "cover": meta_item.get("cover", ""),
                "description": meta_item.get("description", ""),
                "episodes_count": meta_item.get("episodes_count", 0),
                "episodes": meta_item.get("episodes", []),
            }

        # Isolated Toon.Space parser
        if req.subdomain == "toonspace":
            ts_headers = build_toonspace_auth_headers(request_headers)
            target_ref = req.slug if (req.slug and ToonSpaceProvider.is_toonspace_url(req.slug)) else (req.id or req.slug or "")
            try:
                ts_item = await loop.run_in_executor(
                    None,
                    lambda: TOONSPACE_PROVIDER.scan_content(target_ref, request_headers=ts_headers),
                )
            except ToonSpaceAPIError as exc:
                if req.slug and req.slug != target_ref:
                    try:
                        ts_item = await loop.run_in_executor(
                            None,
                            lambda: TOONSPACE_PROVIDER.scan_content(req.slug, request_headers=ts_headers),
                        )
                    except ToonSpaceURLValidationError as v_exc:
                        raise HTTPException(status_code=400, detail=str(v_exc))
                    except ToonSpaceAPIError as a_exc:
                        raise HTTPException(status_code=404, detail=str(a_exc))
                else:
                    raise HTTPException(status_code=404, detail=str(exc))
            except ToonSpaceURLValidationError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            return {
                "id": ts_item["id"],
                "toon_id": ts_item["toon_id"],
                "document_id": ts_item["document_id"],
                "slug": ts_item.get("final_url") or ts_item["slug"],
                "url_slug": ts_item["slug"],
                "url": ts_item.get("final_url", ""),
                "final_url": ts_item.get("final_url", ""),
                "provider": "toonspace",
                "content_kind": ts_item.get("content_kind", "movie"),
                "tab": ts_item.get("tab", "movies"),
                "title": ts_item["title"],
                "cover": ts_item.get("cover", ""),
                "description": ts_item.get("description", ""),
                "free_episodes_count": ts_item.get("free_episodes_count", 0),
                "premium_episodes_count": ts_item.get("premium_count", 0),
                "ready_count": ts_item.get("ready_count", 0),
                "downloadable_count": ts_item.get("downloadable_count", ts_item.get("ready_count", 0)),
                "authenticated": ts_item.get("authenticated", False),
                "upstream_entitlement_missing_count": ts_item.get("upstream_entitlement_missing_count", 0),
                "episodes_count": ts_item.get("episodes_count", 0),
                "catalogue_total": ts_item.get("catalogue_total", ts_item.get("episodes_count", 0)),
                "discovered_count": ts_item.get("discovered_count", ts_item.get("episodes_count", 0)),
                "missing_count": ts_item.get("missing_count", 0),
                "duplicate_count": ts_item.get("duplicate_count", 0),
                "movies_count": ts_item.get("movies_count", 0),
                "anime_count": ts_item.get("anime_count", 0),
                "comic_episodes_count": ts_item.get("comic_episodes_count", 0),
                "pagination": ts_item.get("pagination", {}),
                "selected_episode_index": ts_item.get("selected_episode_index"),
                "episodes": ts_item.get("episodes", []),
            }

        # Isolated Dramaora parser
        if req.subdomain == "dramaora":
            target_url = req.slug if (req.slug and req.slug.startswith("http")) else req.id
            dramaora_item = await loop.run_in_executor(None, lambda: fetch_dramaora_item_data(target_url))
            if dramaora_item:
                return {
                    "title": dramaora_item["title"],
                    "cover": dramaora_item.get("cover", ""),
                    "description": dramaora_item.get("description", ""),
                    "episodes": dramaora_item.get("episodes", [])
                }
            raise HTTPException(status_code=404, detail="Failed to fetch Dramaora episodes")

        # Isolated DramaPops parser
        if req.subdomain == "dramapops":
            pop_item = await loop.run_in_executor(None, lambda: fetch_dramapops_item_data(req.slug or req.id))
            if pop_item:
                return {
                    "title": pop_item["title"],
                    "cover": pop_item.get("cover", ""),
                    "description": pop_item.get("description", ""),
                    "episodes": pop_item.get("episodes", [])
                }


        # Isolated MoboReels parser
        if req.subdomain == "moboreels":
            loop = asyncio.get_running_loop()
            mobo_item = await loop.run_in_executor(None, lambda: fetch_moboreels_show_data(req.id, req.slug))
            if mobo_item:
                return {
                    "title": mobo_item["title"],
                    "cover": mobo_item.get("cover", ""),
                    "description": mobo_item.get("description", ""),
                    "episodes": mobo_item.get("episodes", [])
                }

        # Isolated Dramanova parser
        if req.subdomain == "dramanova":
            loop = asyncio.get_running_loop()
            nova_item = await loop.run_in_executor(None, lambda: fetch_dramanova_show_data(req.slug or req.id))
            if nova_item:
                return {
                    "title": nova_item["title"],
                    "cover": nova_item.get("cover", ""),
                    "description": nova_item.get("description", ""),
                    "episodes": nova_item.get("episodes", [])
                }

        # Direct Media Link parser
        if req.subdomain == "direct":
            return {
                "title": "Direct Media Stream",
                "cover": "",
                "description": "Custom media stream pasted by user.",
                "episodes": [{
                    "ep": 1,
                    "title": "Media Stream",
                    "url": req.slug,
                    "vid": "direct"
                }]
            }

        # First try detail page URL
        r = None
        if req.subdomain in ["reelfren", "dramanova"] and req.slug:
            # Reelfren/Dramanova uses specific SEO-friendly URLs on dramafren proxy
            paths_to_try = [f"drama/{req.provider}", f"watch/{req.provider}"] if req.provider else ["drama/raptdrama", "watch/dramanova", "drama/storyreel", "watch/storyreel"]
            for path in paths_to_try:
                test_url = f"https://{req.subdomain}.dramafren.org/{path}/{req.id}-{req.slug}?lang=en"
                r = await loop.run_in_executor(None, lambda: smart_get(test_url, subdomain=req.subdomain, timeout=60))
                if r.status_code == 200 and 'Node not found' not in r.text:
                    break
        
        if not r or r.status_code != 200 or 'Node not found' in r.text:
            detail_url = f"https://{req.subdomain}.dramafren.org/index.php"
            params = {"page": "detail", "id": req.id, "bookId": req.id, "lang": "en"}
            if req.slug:
                params["slug"] = req.slug
            r = await loop.run_in_executor(None, lambda: smart_get(detail_url, params=params, subdomain=req.subdomain, timeout=60))
        
        soup = BeautifulSoup(r.text, "html.parser") if r.status_code == 200 else None
        
        # Check if we got episodes or if we need to fetch main show URL
        def extract_episodes_from_soup(s):
            ep_list = []
            seen_eps = set()
            if not s:
                return ep_list
                
            # Strategy 1: Look for <a> links with page=watch or /watch/
            links = s.find_all("a")
            for link in links:
                href = link.get("href", "")
                text = link.get_text().strip()
                if href and ("page=watch" in href or "/watch/" in href):
                    parsed_href = urlparse(href)
                    query_params = parse_qs(parsed_href.query)
                    ep_num = None
                    if "no" in query_params:
                        try: ep_num = int(query_params["no"][0])
                        except: pass
                    elif "ep" in query_params:
                        try: ep_num = int(query_params["ep"][0])
                        except: pass
                    elif text.isdigit():
                        ep_num = int(text)
                        
                    if ep_num is not None and ep_num not in seen_eps:
                        seen_eps.add(ep_num)
                        full_url = f"https://{req.subdomain}.dramafren.org{href}" if href.startswith("/") else f"https://{req.subdomain}.dramafren.org/{href}"
                        ep_list.append({
                            "ep": ep_num,
                            "title": f"Episode {ep_num}",
                            "url": full_url
                        })
                        
            # Strategy 2: Look for button elements (e.g., ShortWave / MoboReels UI)
            buttons = s.find_all(["button", "a"], class_=lambda x: x and "ep-btn" in str(x))
            for b in buttons:
                txt = b.get_text().strip()
                match = re.search(r'\d+', txt)
                if match:
                    ep_num = int(match.group())
                    if ep_num not in seen_eps:
                        seen_eps.add(ep_num)
                        ep_list.append({
                            "ep": ep_num,
                            "title": f"Episode {ep_num}",
                            "url": f"https://{req.subdomain}.dramafren.org/index.php?page=watch&id={req.id}&bookId={req.id}&no={ep_num}"
                        })
            return sorted(ep_list, key=lambda x: x["ep"])

        eps = extract_episodes_from_soup(soup) if soup else []
        
        # Fallback to direct show URL if no episodes found
        if not eps:
            main_url = f"https://{req.subdomain}.dramafren.org/?id={req.id}&bookId={req.id}"
            r2 = await loop.run_in_executor(None, lambda: smart_get(main_url, subdomain=req.subdomain, timeout=60))
            if r2.status_code == 200:
                soup2 = BeautifulSoup(r2.text, "html.parser")
                eps = extract_episodes_from_soup(soup2)
                if soup2 and (not soup or soup.find("h1") is None or soup.find("h1").get_text().strip() == "Unknown Drama"):
                    soup = soup2
                    
        # --- SPA API Fallback START ---
        api_data = None
        if not eps:
            detail_api_url = f"https://{req.subdomain}.dramafren.org/?api_route=detail&lang=en&id={req.id}&bookId={req.id}"
            print("Trying SPA API fallback for detail page...")
            r_api = await loop.run_in_executor(None, lambda: smart_get(detail_api_url, subdomain=req.subdomain, timeout=60))
            if r_api.status_code == 200:
                api_text = r_api.text
                if "<pre>" in api_text:
                    m = re.search(r'<pre>(.*?)</pre>', api_text, re.DOTALL | re.IGNORECASE)
                    if m: api_text = m.group(1)
                try:
                    api_data = json.loads(api_text)
                    eps_list = api_data.get("episodes", [])
                    for e in eps_list:
                        ep_num = int(e.get("index", 0))
                        if ep_num > 0:
                            eps.append({
                                "ep": ep_num,
                                "title": f"Episode {ep_num}",
                                "url": f"https://{req.subdomain}.dramafren.org/index.php?page=watch&id={req.id}&bookId={req.id}&no={ep_num}&lang=en"
                            })
                    eps = sorted(eps, key=lambda x: x["ep"])
                except Exception as e:
                    print(f"SPA API fallback failed for {req.id}: {e}")
        # --- SPA API Fallback END ---
        
        # --- CinDraCin SPA API Fallback START ---
        if not eps:
            c_api_url = f"https://{req.subdomain}.dramafren.org/?api_path=/book/{req.id}/episodes&lang=en"
            print("Trying CinDraCin SPA API fallback...")
            c_api = await loop.run_in_executor(None, lambda: smart_get(c_api_url, subdomain=req.subdomain, timeout=60))
            if c_api.status_code == 200:
                c_text = c_api.text
                if "<pre>" in c_text:
                    m = re.search(r'<pre>(.*?)</pre>', c_text, re.DOTALL | re.IGNORECASE)
                    if m: c_text = m.group(1)
                try:
                    c_data = json.loads(c_text)
                    if "data" in c_data and "episodes" in c_data["data"]:
                        if "bookName" in c_data["data"] and c_data["data"]["bookName"]:
                            title = c_data["data"]["bookName"]
                        eps_list = c_data["data"]["episodes"]
                        for e in eps_list:
                            ep_num = int(e.get("chapterOrder", 0))
                            if ep_num > 0:
                                eps.append({
                                    "ep": ep_num,
                                    "title": e.get("chapterName", f"Episode {ep_num}"),
                                    "url": f"https://{req.subdomain}.dramafren.org/index.php?page=watch&id={req.id}&bookId={req.id}&ep={ep_num}&lang=en"
                                })
                        eps = sorted(eps, key=lambda x: x["ep"])
                except Exception as e:
                    print(f"CinDraCin SPA API fallback failed: {e}")
        # --- CinDraCin SPA API Fallback END ---

        # --- Reelfren New Global API Fallback START ---
        if not eps:
            numeric_id = re.sub(r'\D.*', '', str(req.id))
            provider = "dramanova" if req.subdomain == "reelfren" else req.subdomain
            new_api_url = f"https://api.dramafren.org/api/video?provider={provider}&id={numeric_id}&ep=1&lang=en&server=1&cv=v21"
            detail_api_url = f"https://api.dramafren.org/api/detail?provider={provider}&id={numeric_id}"
            print("Trying Reelfren New Global API fallback to get total episodes and cover...")
            try:
                # Get cover first
                try:
                    r_detail = await loop.run_in_executor(None, lambda: smart_get(detail_api_url, subdomain=req.subdomain, timeout=10, enable_flaresolverr=False))
                    if r_detail.status_code == 200:
                        detail_data = r_detail.json()
                        if detail_data.get("cover"):
                            cover_url = detail_data.get("cover")
                        if detail_data.get("title"):
                            title = detail_data.get("title")
                except Exception:
                    pass

                r_new_api = await loop.run_in_executor(None, lambda: smart_get(new_api_url, subdomain=req.subdomain, timeout=25, enable_flaresolverr=False))
                if r_new_api.status_code == 200:
                    api_data = r_new_api.json()
                    if api_data.get("title") and not title:
                        title = api_data.get("title")
                    total_eps = int(api_data.get("totalEpisodes", 0))
                    for ep_num in range(1, total_eps + 1):
                        eps.append({
                            "ep": ep_num,
                            "title": f"Episode {ep_num}",
                            "url": f"https://{req.subdomain}.dramafren.org/index.php?page=watch&id={req.id}&bookId={req.id}&ep={ep_num}&lang=en"
                        })
            except Exception as e:
                print(f"Reelfren New Global API fallback failed: {e}")
        # --- Reelfren New Global API Fallback END ---
        
        # --- Watch Page Fallback START ---
        if not eps:
            watch_url = f"https://{req.subdomain}.dramafren.org/index.php?page=watch&id={req.id}&bookId={req.id}&ep=1"
            print("Detail API fallback failed. Forcing JS rendering of watch page to extract total episodes...")
            r_watch = await loop.run_in_executor(None, lambda: smart_get(watch_url, subdomain=req.subdomain, timeout=60, force_flaresolverr=True))
            if r_watch.status_code == 200:
                match_total = re.search(r'(?:const|let|var)\s+totalEp\s*=\s*(\d+)', r_watch.text)
                if match_total:
                    total_eps = int(match_total.group(1))
                    for ep_num in range(1, total_eps + 1):
                        eps.append({
                            "ep": ep_num,
                            "title": f"Episode {ep_num}",
                            "url": f"https://{req.subdomain}.dramafren.org/index.php?page=watch&id={req.id}&bookId={req.id}&ep={ep_num}"
                        })
                # Overwrite soup with watch page HTML to extract correct metadata (title, cover)
                soup = BeautifulSoup(r_watch.text, "html.parser")
        # --- Watch Page Fallback END ---
                    
        if not soup and not api_data:
            raise HTTPException(status_code=404, detail="Show detail page not found.")
            
        # Get title
        if not title:
            title_tag = soup.find("h1") if soup else None
            title = title_tag.get_text().strip() if title_tag else "Unknown Drama"
            if title == "Unknown Drama" and soup and soup.title:
                t_str = soup.title.get_text().strip()
                if "-" in t_str:
                    title = t_str.split("-")[0].strip()
                else:
                    title = t_str
                
        # Get description / introduce
        intro = ""
        if soup:
            meta_desc = soup.find("meta", attrs={"name": "description"})
            if meta_desc and meta_desc.get("content"):
                intro = meta_desc.get("content").strip()
            elif soup.find("p", class_=lambda x: x and "text-slate" in x):
                intro = soup.find("p", class_=lambda x: x and "text-slate" in x).get_text().strip()
            else:
                paras = soup.find_all("p")
                if len(paras) > 0:
                    intro = paras[0].get_text().strip()
                
        # Get Cover Image
        if not cover_url and soup:
            meta_img = soup.find("meta", property="og:image")
            if meta_img:
                cover_url = meta_img.get("content", "")
                
        # Overlay with API Data if HTML scraping yielded empty results
        if api_data and api_data.get("drama"):
            if title == "Unknown Drama":
                title = api_data["drama"].get("title", title)
            if not intro:
                intro = api_data["drama"].get("description", intro)
            if not cover_url:
                cover_url = api_data["drama"].get("cover", cover_url)
            
        return {
            "title": title,
            "cover": cover_url,
            "description": intro,
            "episodes": eps
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to parse detail page: {str(e)}")

# Helper to extract video URL using multiple strategies across platforms
def extract_video_source(html_text):
    if not html_text:
        return None
        
    def clean_extracted_url(u):
        if not u:
            return None
        import html
        u = html.unescape(str(u)).replace('\\/', '/')
        if "action=proxy_video" in u and ("url=" in u or "url%3D" in u):
            m_proxy = re.search(r'url=([^&]+)', u)
            if m_proxy:
                return unquote(m_proxy.group(1))
            parsed_q = parse_qs(urlparse(u).query)
            target_u = parsed_q.get("url", [None])[0] or parsed_q.get("amp;url", [None])[0]
            if target_u:
                return unquote(target_u)
        return u

    # 1. Check window.videoData or player JSON objects
    for match in re.finditer(r'(?:window\.)?videoData\s*=\s*(\{.*?\});', html_text, re.DOTALL):
        try:
            data = json.loads(match.group(1))
            for key in ['video_url', 'play_url', 'url', 'src', 'stream_url', 'm3u8']:
                if key in data and data[key] and isinstance(data[key], str) and data[key].startswith("http"):
                    return clean_extracted_url(data[key])
        except Exception:
            pass
            
    # 2. Check var/let/const videoUrl = "..."
    for match_url in re.finditer(r'(?:(?:var|let|const)\s+)?videoUrl\s*=\s*(?:\"|\')(.*?)(?:\"|\')', html_text):
        url = match_url.group(1).replace('\\/', '/')
        if url.startswith("http"):
            return clean_extracted_url(url)

    # 2.5 Check encryptedSrc (Base64 + URL encoded) used by stardusttv
    for match_enc in re.finditer(r'(?:(?:var|let|const)\s+)?encryptedSrc\s*=\s*(?:\"|\')(.*?)(?:\"|\')', html_text):
        try:
            b64_str = match_enc.group(1)
            url = unquote(base64.b64decode(b64_str).decode('utf-8', errors='ignore'))
            if url.startswith("http"):
                return clean_extracted_url(url)
        except Exception:
            pass

    # 3. Check direct videoSrc variable string
    for match_src in re.finditer(r'(?:(?:var|let|const)\s+)?videoSrc\s*=\s*(?:\"|\')(.*?)(?:\"|\')', html_text):
        url = match_src.group(1).replace('\\/', '/')
        if url.startswith("http"):
            return clean_extracted_url(url)
            
    # 3.5. Check direct sourceUrl variable string
    for match_source_url in re.finditer(r'(?:(?:var|let|const)\s+)?sourceUrl\s*=\s*(?:\"|\')(.*?)(?:\"|\')', html_text):
        url = match_source_url.group(1).replace('\\/', '/')
        if url.startswith("http"):
            return clean_extracted_url(url)
            
    # 3.6. Check generic m3u8 in quotes
    for match_m3u8 in re.finditer(r'(?:\"|\')(https?://[^\"]+?\.m3u8.*?)(?:\"|\')', html_text):
        return clean_extracted_url(match_m3u8.group(1))
        
    # 3.7 Check availableQualities JSON array (used by starshort)
    for match_qual in re.finditer(r'availableQualities\s*=\s*(\[.*?\]);', html_text):
        try:
            qualities = json.loads(match_qual.group(1))
            if qualities and isinstance(qualities, list) and "url" in qualities[0]:
                url = qualities[0]["url"]
                if url.startswith("http"):
                    return clean_extracted_url(url)
        except Exception:
            pass

    # 4. Check HTML video tag or source tag
    soup = BeautifulSoup(html_text, "html.parser")
    video_tag = soup.find("video")
    if video_tag:
        src = video_tag.get("src")
        if src:
            if src.startswith("http"):
                return clean_extracted_url(src)
            elif src.startswith("/proxy=http"):
                return clean_extracted_url(src.replace("/proxy=", ""))
        source_tag = video_tag.find("source")
        if source_tag:
            src = source_tag.get("src")
            if src:
                if src.startswith("http"):
                    return clean_extracted_url(src)
                elif src.startswith("/proxy=http"):
                    return clean_extracted_url(src.replace("/proxy=", ""))
    return None

# Global semaphore for limiting concurrent episode downloads (max 6 parallel downloads)
EPISODE_SEM = asyncio.Semaphore(6)
# Semaphore for limiting concurrent fetching/proxy requests (12 parallel stream resolves)
FETCH_SEM = asyncio.Semaphore(12)
SV_LIST = [2, 3, 1, 4]

async def fetch_url_async(session, url, params=None, headers=None, timeout=25, max_retries=3, force_flaresolverr=False):
    loop = asyncio.get_running_loop()
    last_exc = None
    for attempt in range(max_retries):
        try:
            res = await loop.run_in_executor(None, lambda: smart_get(url, params=params, headers=headers, session=session, timeout=timeout, force_flaresolverr=force_flaresolverr))
            if res.status_code == 200:
                return res
            last_exc = Exception(f"HTTP status code {res.status_code}")
        except Exception as e:
            last_exc = e
            print(f"Fetch attempt {attempt+1} failed for {url}: {e}")
        await asyncio.sleep(0.5)
    raise last_exc or Exception(f"Failed to fetch {url} after {max_retries} attempts.")

# Async concurrent download segment helper
async def download_segment_async(session, ts_url, headers, filepath, sem):
    async with sem:
        loop = asyncio.get_running_loop()
        sess = get_shared_session()
        proxies = getattr(session, 'proxies', None) if session and hasattr(session, 'proxies') else None
        
        for attempt in range(4):
            try:
                res = await loop.run_in_executor(None, lambda: sess.get(ts_url, headers=headers, timeout=15, verify=False, proxies=proxies))
                if res.status_code == 200:
                    content_to_write = res.content
                    if content_to_write.startswith(b"shortmax"):
                        content_to_write = decrypt_shortmax_ts(content_to_write)
                    with open(filepath, "wb") as f:
                        f.write(content_to_write)
                    return True
                elif res.status_code == 403 and session:
                    res = await loop.run_in_executor(None, lambda: session.get(ts_url, headers=headers, timeout=15, verify=False, proxies=proxies))
                    if res.status_code == 200:
                        content_to_write = res.content
                        if content_to_write.startswith(b"shortmax"):
                            content_to_write = decrypt_shortmax_ts(content_to_write)
                        with open(filepath, "wb") as f:
                            f.write(content_to_write)
                        return True
            except Exception as e:
                print(f"Segment download attempt {attempt+1} failed: {e}")
                await asyncio.sleep(0.4)
        return False

async def run_ffmpeg_async(cmd):
    try:
        creationflags = 0x08000000 if os.name == 'nt' else 0
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=creationflags
        )
        stdout, stderr = await process.communicate()
        if process.returncode != 0:
            print(f"FFmpeg error: {stderr.decode('utf-8', errors='ignore')}")
            return False
        return True
    except asyncio.CancelledError:
        print("FFmpeg process cancelled by user.")
        if 'process' in locals():
            process.terminate()
            # wait a bit for graceful shutdown, then kill if still running
            try:
                await asyncio.wait_for(process.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                process.kill()
        raise
    except Exception as e:
        print(f"FFmpeg execution failed: {e}")
        return False

async def download_episode_task(subdomain: str, show_id: str, ep: int, show_title: str, slug: str = None, provider: str = None, cover: str = None, proxy: str = None, request_headers: dict = None, untrusted_payload: dict = None):
    job_id = f"{subdomain}_{show_id}_{ep}"
    
    active_downloads[job_id] = {
        "show_title": show_title,
        "episode": ep,
        "status": "loading",
        "progress": 0,
        "message": "Initializing...",
        "subdomain": subdomain,
        "show_id": show_id,
        "slug": slug,
        "provider": provider,
        "cover": cover
    }
    await broadcast_status({"type": "progress", "job_id": job_id, "data": active_downloads[job_id]})

    loop = asyncio.get_running_loop()
    active_proxy = proxy if subdomain == "qqvideo" else None
    session = requests.Session(impersonate="chrome")
    video_url = None
    is_hls = None
    ts_resolved_dl_headers = None
    fanqie_refresh_ref = None

    # =========================================================================
    # PHASE 1: Stream & Metadata Resolution (Governed by FETCH_SEM)
    # Runs continuously across all episodes ahead of time without waiting for downloads
    # =========================================================================
    async with FETCH_SEM:
        if job_id not in active_downloads:
            return False
        active_downloads[job_id]["message"] = "Fetching watch page..."
        await broadcast_status({"type": "progress", "job_id": job_id, "data": active_downloads[job_id]})
        
        try:
            if provider == "fanqie_native" and slug:
                loop = asyncio.get_running_loop()
                fanqie_refresh_ref = (str(show_id), str(slug))
                video_url = await loop.run_in_executor(None, lambda: resolve_hongguo_episode_stream(show_id, slug))
                is_hls = ".m3u8" in video_url.lower() if video_url else False
            # Fast path for direct media links
            elif subdomain == "direct" and slug:
                print(f"DEBUG: Fast path activated for Direct Media Link")
                video_url = slug
                is_hls = ".m3u8" in video_url.lower() or ".ts" in video_url.lower() or "/hls" in video_url.lower()
            # Fast path for Fanqie
            elif subdomain == "fanqie":
                target_url = slug if (slug and slug.startswith("http")) else f"https://v.douyin.com/{show_id}/"
                s_id = str(show_id)
                fanqie_item = FANQIE_ITEM_CACHE.get(s_id) or FANQIE_ITEM_CACHE.get(target_url)
                if not fanqie_item:
                    loop = asyncio.get_running_loop()
                    fanqie_item = await loop.run_in_executor(None, lambda: fetch_fanqie_item_data(target_url))
                
                chaps = fanqie_item.get("chapter_ids", []) if fanqie_item else []
                series_id = fanqie_item.get("series_id", s_id) if fanqie_item else s_id
                fanqie_refresh_ref = (series_id, chaps[ep - 1]) if (chaps and 0 < ep <= len(chaps)) else None
                
                if chaps and 0 < ep <= len(chaps):
                    chap_id = chaps[ep - 1]
                    video_url = await loop.run_in_executor(None, lambda: resolve_hongguo_episode_stream(series_id, chap_id))
                
                if not video_url and ep == 1 and fanqie_item:
                    cand_play = fanqie_item.get("play_url")
                    if cand_play and not _is_truncated_preview_url(cand_play):
                        video_url = cand_play
                    
                if video_url:
                    is_hls = ".m3u8" in video_url.lower()

            # Fast path for Tencent Video / QQ Video
            elif subdomain == "qqvideo":
                target_url = slug if (slug and slug.startswith("http")) else f"https://v.qq.com/x/cover/{show_id}.html"
                cid_str = str(show_id)
                qq_item = QQVIDEO_ITEM_CACHE.get(cid_str) or QQVIDEO_ITEM_CACHE.get(target_url)
                if not qq_item:
                    loop = asyncio.get_running_loop()
                    qq_item = await loop.run_in_executor(None, lambda: fetch_qqvideo_item_data(target_url))
                
                eps = qq_item.get("episodes", []) if qq_item else []
                target_vid = ""
                target_ep_url = ""
                if eps and 0 < ep <= len(eps):
                    target_vid = eps[ep - 1].get("vid", "")
                    target_ep_url = eps[ep - 1].get("url", "")
                
                if target_vid or target_ep_url:
                    video_url = await loop.run_in_executor(None, lambda: resolve_qqvideo_episode_stream(show_id, target_vid, target_ep_url, active_proxy))
                    
                if video_url:
                    is_hls = ".m3u8" in video_url.lower()

            # Fast path for VibeShort
            elif subdomain == "vibeshort":
                print(f"DEBUG: Fast path activated for VibeShort ID {show_id} EP {ep}")
                target_url = slug if (slug and slug.startswith("http")) else f"https://vibeshort.org/watch/{slug or show_id}/{ep}"
                loop = asyncio.get_running_loop()
                video_url = await loop.run_in_executor(None, lambda: resolve_vibeshort_episode_stream(slug or show_id, ep, target_url))
                if video_url:
                    is_hls = ".m3u8" in video_url.lower() or "/hls" in video_url.lower()

            # Fast path for Meta Ad Library
            elif subdomain == "meta_ads":
                loop = asyncio.get_running_loop()
                stream_info = await loop.run_in_executor(
                    None,
                    lambda: META_ADS_PROVIDER.resolve_episode_stream(show_id, ep, slug)
                )
                video_url = stream_info.get("stream_url")
                is_hls = bool(stream_info.get("is_hls", False))

            # Fast path for Toon.Space (Normal Authorized Playback — No Local Admin RBAC)
            elif subdomain == "toonspace":
                loop = asyncio.get_running_loop()
                effective_ts_headers = build_toonspace_auth_headers(request_headers)
                ts_stream_ref = slug if (slug and ToonSpaceProvider.is_toonspace_url(slug)) else (show_id or slug)
                try:
                    stream_grant = await loop.run_in_executor(
                        None,
                        lambda: TOONSPACE_PROVIDER.resolve_download_stream(
                            toon_id_or_slug=ts_stream_ref,
                            episode_index=ep,
                            request_headers=effective_ts_headers,
                        )
                    )
                    video_url = stream_grant.get("stream_url")
                    is_hls = bool(stream_grant.get("is_hls", False))
                    ts_resolved_dl_headers = stream_grant.get("download_headers") or (
                        build_media_download_headers(video_url, effective_ts_headers) if video_url else None
                    )
                except ToonSpaceDownloadError as ts_dl_exc:
                    if job_id in active_downloads:
                        active_downloads[job_id]["status"] = "failed"
                        active_downloads[job_id]["message"] = ts_dl_exc.display_message
                        active_downloads[job_id]["error_code"] = ts_dl_exc.error_code
                        active_downloads[job_id]["http_status"] = ts_dl_exc.http_status
                        active_downloads[job_id]["http_response"] = ts_dl_exc.http_response
                        active_downloads[job_id]["retryable"] = ts_dl_exc.retryable
                        await broadcast_status({"type": "progress", "job_id": job_id, "data": active_downloads[job_id]})
                    return False
                except ToonSpaceAPIError as ts_api_exc:
                    if ts_api_exc.status_code is not None:
                        mapped = classify_http_download_failure(ts_api_exc.status_code, ts_api_exc.response_body)
                    else:
                        mapped = ToonSpaceDownloadError(
                            "Connection failed",
                            error_code="connection_failed",
                            http_response=ts_api_exc.response_body or str(ts_api_exc),
                            retryable=True,
                        )
                    if job_id in active_downloads:
                        active_downloads[job_id]["status"] = "failed"
                        active_downloads[job_id]["message"] = mapped.display_message
                        active_downloads[job_id]["error_code"] = mapped.error_code
                        active_downloads[job_id]["http_status"] = mapped.http_status
                        active_downloads[job_id]["http_response"] = mapped.http_response
                        active_downloads[job_id]["retryable"] = mapped.retryable
                        await broadcast_status({"type": "progress", "job_id": job_id, "data": active_downloads[job_id]})
                    return False
                except ToonSpaceError as ts_exc:
                    if job_id in active_downloads:
                        active_downloads[job_id]["status"] = "failed"
                        active_downloads[job_id]["message"] = str(ts_exc)
                        await broadcast_status({"type": "progress", "job_id": job_id, "data": active_downloads[job_id]})
                    return False

            # Fast path for Dramaora
            elif subdomain == "dramaora":
                print(f"DEBUG: Fast path activated for Dramaora ID {show_id} EP {ep}")
                target_url = slug if (slug and slug.startswith("http")) else target_ep_url
                loop = asyncio.get_running_loop()
                video_url = await loop.run_in_executor(None, lambda: resolve_dramaora_episode_stream(show_id, ep, target_url))
                if video_url:
                    is_hls = ".m3u8" in video_url.lower() or "/hls" in video_url.lower()

            # Fast path for DramaPops
            elif subdomain == "dramapops":
                print(f"DEBUG: Fast path activated for DramaPops ID {show_id} EP {ep}")
                loop = asyncio.get_running_loop()
                raw_stream = await loop.run_in_executor(None, lambda: resolve_dramapops_episode_stream(show_id, ep))
                if raw_stream:
                    video_url = raw_stream
                    is_hls = True

            # Fast path for MoboReels
            elif subdomain == "moboreels":
                print(f"DEBUG: Fast path activated for MoboReels ID {show_id} EP {ep}")
                loop = asyncio.get_running_loop()
                raw_stream = await loop.run_in_executor(None, lambda: resolve_moboreels_episode_stream(show_id, ep))
                if raw_stream:
                    video_url = raw_stream
                    is_hls = False

            # Fast path for Dramanova
            elif subdomain == "dramanova":
                print(f"DEBUG: Fast path activated for Dramanova ID {show_id} EP {ep}")
                loop = asyncio.get_running_loop()
                raw_stream = await loop.run_in_executor(None, lambda: resolve_dramanova_stream_for_ep(show_id, ep, slug))
                if raw_stream:
                    video_url = raw_stream
                    is_hls = True


            # Fast path for DramaBite
            elif subdomain == "dramabite":
                print(f"DEBUG: Fast path activated for DramaBite ID {show_id} EP {ep}")
                db_headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'}
                try:
                    raw_v = None
                    # For ep > 1, preload_episode_links of previous episode(s) leaks full signed m3u8 streams
                    if ep > 1:
                        for prev_vid in [ep - 1] + list(range(max(1, ep - 5), ep)):
                            prev_url = f"https://dramabite.media/short_video/video_svr/episode_detail?cid={show_id}&vid={prev_vid}"
                            r_prev = session.get(prev_url, headers=db_headers, timeout=12)
                            if r_prev.status_code == 200:
                                preloads = r_prev.json().get("preload_episode_links", [])
                                target_p = next((p for p in preloads if p.get("vid") == ep), None)
                                if target_p:
                                    raw_v = target_p.get("video_link") or target_p.get("video_link_m3u8") or target_p.get("multi_rate_m3u8")
                                    if raw_v:
                                        break

                    # Direct check if ep == 1 or preloads didn't resolve
                    if not raw_v:
                        db_url = f"https://dramabite.media/short_video/video_svr/episode_detail?cid={show_id}&vid={ep}"
                        r_db = session.get(db_url, headers=db_headers, timeout=12)
                        if r_db.status_code == 200:
                            db_json = r_db.json()
                            li = db_json.get("link_info", {})
                            raw_v = li.get("video_link") or li.get("video_link_m3u8") or li.get("multi_rate_m3u8")
                            if not raw_v:
                                preloads = db_json.get("preload_episode_links", [])
                                target_p = next((p for p in preloads if p.get("vid") == ep), None)
                                if target_p:
                                    raw_v = target_p.get("video_link") or target_p.get("video_link_m3u8") or target_p.get("multi_rate_m3u8")

                    if raw_v:
                        video_url = "https://cdn-video.miniepisode.media/" + raw_v.lstrip("/")
                        is_hls = True
                    else:
                        active_downloads[job_id]["status"] = "failed"
                        active_downloads[job_id]["message"] = f"Failed to extract DramaBite stream for episode {ep}."
                        await broadcast_status({"type": "progress", "job_id": job_id, "data": active_downloads[job_id]})
                        return False
                except Exception as e:
                    print(f"DEBUG: DramaBite fast path error: {e}")

            # Fast path for Hongguo
            elif subdomain == "hongguo":
                target_url = slug if (slug and slug.startswith("http")) else f"https://hongguoduanju.com/detail?series_id={show_id}"
                s_id = str(show_id)
                hongguo_item = HONGGUO_ITEM_CACHE.get(s_id) or HONGGUO_ITEM_CACHE.get(target_url)
                if not hongguo_item:
                    loop = asyncio.get_running_loop()
                    hongguo_item = await loop.run_in_executor(None, lambda: fetch_hongguo_item_data(target_url))
                
                if hongguo_item and "episodes" in hongguo_item:
                    eps_list = hongguo_item["episodes"]
                    if 0 < ep <= len(eps_list):
                        ep_data = eps_list[ep - 1]
                        vid = ep_data.get("vid") or ep_data.get("url")
                        series_id = extract_hongguo_id(target_url) or s_id
                        fanqie_refresh_ref = (series_id, str(vid))
                        video_url = await loop.run_in_executor(None, lambda: resolve_hongguo_episode_stream(series_id, vid))
                
                if video_url:
                    is_hls = ".m3u8" in video_url.lower()

            # Fast path for Reelfren / Dramanova using Global API directly
            if subdomain in ["reelfren", "dramanova"] and not video_url:
                print("DEBUG: Fast path activated for Reelfren / Dramanova")
                used_provider = provider if provider else ("dramanova" if subdomain == "reelfren" else subdomain)
                import re as regex_lib
                numeric_id = regex_lib.sub(r"\D.*", "", str(show_id))
                fast_api_url = f"https://{subdomain}.dramafren.org/api/video?provider={used_provider}&id={numeric_id}&ep={ep}&lang=en&server=1&cv=v21"
                try:
                    new_api_r = await fetch_url_async(session, fast_api_url, headers=get_headers_for_subdomain(subdomain), timeout=45, force_flaresolverr=True)
                    
                    try:
                        new_api_data = new_api_r.json()
                    except:
                        m = re.search(r'<pre>(.*?)</pre>', new_api_r.text, re.DOTALL)
                        if m:
                            new_api_data = json.loads(m.group(1))
                        else:
                            new_api_data = {}
                    if new_api_data.get("videoUrl"):
                        candidate_url = new_api_data.get("videoUrl")
                        loop = asyncio.get_running_loop()
                        check_res = await loop.run_in_executor(None, lambda url=candidate_url: session.head(url, headers=get_headers_for_subdomain(subdomain), timeout=10, verify=False))
                        if check_res.status_code in [200, 206, 301, 302]:
                            video_url = candidate_url
                            is_hls = ".m3u8" in video_url.lower() or ".ts" in video_url.lower()
                except Exception as e:
                    print(f"DEBUG: Fast path failed: {e}")

            if not video_url and subdomain in ["fanqie", "qqvideo", "hongguo", "direct", "toonspace", "meta_ads"]:
                active_downloads[job_id]["status"] = "error"
                active_downloads[job_id]["message"] = f"Failed to extract native {subdomain} stream. Video may be locked or unavailable."
                await broadcast_status({"type": "progress", "job_id": job_id, "data": active_downloads[job_id]})
                return False

            if not video_url and subdomain not in ["fanqie", "qqvideo", "hongguo", "direct", "toonspace", "meta_ads"]:
                # Establish session cookies by opening detail page first and resolving exact episode URL
                detail_url = None
                watch_url = None
                if subdomain in ["reelfren", "dramanova"] and slug:
                    used_provider = provider if provider else "raptdrama"
                    detail_url = f"https://{subdomain}.dramafren.org/drama/{used_provider}/{show_id}-{slug}?lang=en"
                    watch_url = f"https://{subdomain}.dramafren.org/watch/{used_provider}/{show_id}-{slug}?ep={ep}&lang=en"
                elif subdomain == "stardusttv":
                    detail_url = None
                    watch_url = f"https://stardusttv.dramafren.org/index.php"
                    params = {"page": "watch", "id": show_id, "slug": slug or "", "ep": ep, "lang": "en"}
                else:
                    detail_url = f"https://{subdomain}.dramafren.org/index.php?page=detail&id={show_id}&bookId={show_id}&lang=en"
                    if slug:
                        detail_url = f"https://{subdomain}.dramafren.org/index.php?page=detail&id={show_id}&bookId={show_id}&slug={slug}&lang=en"
                    watch_url = f"https://{subdomain}.dramafren.org/index.php"
                    params = {"page": "watch", "id": show_id, "bookId": show_id, "ep": ep, "no": ep}
                    if slug:
                        params["slug"] = slug
                
                detail_res = None
                if detail_url:
                    try:
                        detail_res = await fetch_url_async(session, detail_url, headers=get_headers_for_subdomain(subdomain), timeout=25)
                    except Exception as e:
                        print(f"DEBUG: Detail page fetch failed: {e}")
    
                if detail_res and detail_res.status_code == 200:
                    soup = BeautifulSoup(detail_res.text, "html.parser")
                    links = soup.find_all("a")
                    for link in links:
                        href = link.get("href", "")
                        if href and "page=watch" in href:
                            p_href = urlparse(href)
                            q_params = parse_qs(p_href.query)
                            match_ep = None
                            if "no" in q_params:
                                try: match_ep = int(q_params["no"][0])
                                except: pass
                            elif "ep" in q_params:
                                try: match_ep = int(q_params["ep"][0])
                                except: pass
                            elif link.get_text().strip().isdigit():
                                match_ep = int(link.get_text().strip())
                                
                            if match_ep == ep:
                                watch_url = f"https://{subdomain}.dramafren.org/{href}"
                                params = None
                                break
                
                # Load watch page
                try:
                    if subdomain == "shortmax" and not video_url:
                        for server_key in ['server1', 'server2']:
                            vs_url = f"https://cdn-{subdomain}.dramafren.org/index.php?action=video_server&server={server_key}&id={show_id}&ep={ep}&lang=en"
                            try:
                                vs_r = await fetch_url_async(session, vs_url, headers=get_headers_for_subdomain(subdomain), timeout=15)
                                vs_text = vs_r.text
                                if "<pre>" in vs_text:
                                    m_vs = re.search(r'<pre>(.*?)</pre>', vs_text, re.DOTALL | re.IGNORECASE)
                                    if m_vs: vs_text = m_vs.group(1)
                                vs_data = json.loads(vs_text)
                                if vs_data.get("ok") and vs_data.get("server"):
                                    s_info = vs_data.get("server", {})
                                    if s_info.get("playUrl"):
                                        video_url = s_info.get("playUrl")
                                        is_hls = True
                                        if s_info.get("qualities"):
                                            def get_q(q):
                                                m_q = re.search(r'\d+', q.get("quality", "0"))
                                                return int(m_q.group(0)) if m_q else 0
                                            sorted_q = sorted(s_info["qualities"], key=get_q)
                                            if sorted_q and sorted_q[-1].get("url"):
                                                video_url = sorted_q[-1]["url"]
                                        print(f"DEBUG: Found shortmax video stream via video_server ({server_key}): {video_url[:60]}")
                                        break
                            except Exception as e:
                                print(f"DEBUG: shortmax video_server {server_key} check error: {e}")

                    if subdomain == "goodshort" and not video_url:
                        print(f"DEBUG: Goodshort domain detected, bypassing via SPA watch page")
                        watch_url_goodshort = f"https://goodshort.dramafren.org/index.php?page=watch&id={show_id}&ep=0&lang=en&sv=2"
                        r_gs = await fetch_url_async(session, watch_url_goodshort, headers=get_headers_for_subdomain(subdomain), timeout=60, force_flaresolverr=True)
                        chap_m = re.search(r'var chapterIds = \[([^\]]+)\]', r_gs.text)
                        if chap_m:
                            chaps = [x.strip("'").strip('"') for x in chap_m.group(1).split(',') if x.strip()]
                            match_idx = ep - 1
                            if 0 <= match_idx < len(chaps):
                                chap_id = chaps[match_idx]
                                api_url = f"https://goodshort.dramafren.org/index.php?action=get_video_url&id={show_id}&chap_id={chap_id}&sv=2&lang=en"
                                r_api = await fetch_url_async(session, api_url, headers=get_headers_for_subdomain(subdomain), timeout=60, force_flaresolverr=True)
                                api_text = r_api.text
                                if "<pre>" in api_text:
                                    m_pre = re.search(r'<pre>(.*?)</pre>', api_text, re.DOTALL | re.IGNORECASE)
                                    if m_pre: api_text = m_pre.group(1)
                                try:
                                    api_data = json.loads(api_text)
                                    if api_data.get("status") == "success" and api_data.get("video_url"):
                                        video_url = api_data.get("video_url")
                                        is_hls = True
                                        print(f"DEBUG: Found goodshort video: {video_url[:60]}")
                                except Exception as e:
                                    print(f"DEBUG: Failed to parse goodshort video json: {e}")
                    
                    if not video_url:
                        r = await fetch_url_async(session, watch_url, params=params, headers=get_headers_for_subdomain(subdomain), timeout=25)
    
                        # Check for isHlsUrl flag explicitly
                        match_hls = re.search(r'(?:(?:var|let|const)\s+)?isHlsUrl\s*=\s*(true|false)', r.text, re.IGNORECASE)
                        if match_hls:
                            is_hls = match_hls.group(1).lower() == 'true'
        
                        # Extract video source using robust extractor
                        video_url = extract_video_source(r.text)
                        if video_url and (is_hls is None or subdomain == "stardusttv"):
                            if ".m3u8" in video_url.lower() or "/hls" in video_url.lower():
                                is_hls = True
                            elif ".mp4" in video_url.lower():
                                is_hls = False
        
                        # If raw HTML bypassed CF natively but is a JS-rendered skeleton, force FlareSolverr
                        if not video_url:
                            if "videoSrc" not in r.text and "m3u8" not in r.text and "proxy?url=" not in r.text:
                                print(f"Watch page HTML seems incomplete. Forcing JS rendering with FlareSolverr...")
                                r = await fetch_url_async(session, watch_url, params=params, headers=get_headers_for_subdomain(subdomain), timeout=60, force_flaresolverr=True)
                                video_url = extract_video_source(r.text)
                                if video_url and (is_hls is None or subdomain == "stardusttv"):
                                    if ".m3u8" in video_url.lower() or "/hls" in video_url.lower():
                                        is_hls = True
                                    elif ".mp4" in video_url.lower():
                                        is_hls = False
                except Exception as e:
                    print(f"DEBUG: Watch page HTML fetch failed: {e}")

            # --- Strategy 2.5: Try api_route=video (for MoboReels-type SPA platforms) ---
            if not video_url and subdomain != "fanqie":
                try:
                    video_api_url = f"https://{subdomain}.dramafren.org/?api_route=video&lang=en&id={show_id}&episNum={ep}"
                    video_api_r = await fetch_url_async(session, video_api_url, headers=get_headers_for_subdomain(subdomain), timeout=25, force_flaresolverr=False)
                    video_api_text = video_api_r.text
                    if "<pre>" in video_api_text:
                        m = re.search(r'<pre>(.*?)</pre>', video_api_text, re.DOTALL | re.IGNORECASE)
                        if m: video_api_text = m.group(1)
                    video_api_data = json.loads(video_api_text)
                    media_url = video_api_data.get("data", {}).get("mediaUrl")
                    if media_url:
                        import html
                        media_url = html.unescape(media_url)
                        video_url = media_url  # Override whatever watch page returned
                        is_hls = ".m3u8" in video_url.lower() or ".ts" in video_url.lower() or "/hls" in video_url.lower()
                        print(f"Found video via api_route=video: {video_url[:80]}...")
                except Exception as e:
                    pass  # Silent — this API is optional, fall through to other strategies

            if not video_url:
                try:
                    detail_api_url = f"https://{subdomain}.dramafren.org/?api_route=detail&lang=en&id={show_id}&bookId={show_id}"
                    detail_r = await fetch_url_async(session, detail_api_url, headers=get_headers_for_subdomain(subdomain), timeout=25)
                    api_text = detail_r.text
                    if "<pre>" in api_text:
                        m = re.search(r'<pre>(.*?)</pre>', api_text, re.DOTALL | re.IGNORECASE)
                        if m: api_text = m.group(1)
                    detail_data = json.loads(api_text)
                    eps_list = detail_data.get("episodes", [])
                    target_ep = next((e for e in eps_list if str(e.get("index")) == str(ep)), None)
                    if target_ep and "chapter_id" in target_ep:
                        chapter_id = target_ep["chapter_id"]
                        unlock_api_url = f"https://{subdomain}.dramafren.org/?api_route=unlock&lang=en&drama_id={show_id}&chapter_id={chapter_id}"
                        unlock_r = await fetch_url_async(session, unlock_api_url, headers=get_headers_for_subdomain(subdomain), timeout=25)
                        unlock_text = unlock_r.text
                        if "<pre>" in unlock_text:
                            m2 = re.search(r'<pre>(.*?)</pre>', unlock_text, re.DOTALL | re.IGNORECASE)
                            if m2: unlock_text = m2.group(1)
                        unlock_data = json.loads(unlock_text)
                        data_block = unlock_data.get("data", {})
                        encoded_url = data_block.get("play_url_encoded")
                        play_url = data_block.get("play_url")
                        
                        if encoded_url:
                            video_url = base64.b64decode(encoded_url).decode('utf-8')
                            is_hls = ".m3u8" in video_url.lower() or ".ts" in video_url.lower() or "/hls" in video_url.lower()
                        elif play_url:
                            video_url = play_url
                            is_hls = ".m3u8" in video_url.lower() or ".ts" in video_url.lower() or "/hls" in video_url.lower()
                except Exception as e:
                    print(f"SPA API fallback failed for {show_id} EP {ep}: {e}")
                    
            if not video_url:
                try:
                    c_api_url = f"https://{subdomain}.dramafren.org/?api_path=/book/{show_id}/episodes&lang=en"
                    c_api = await fetch_url_async(session, c_api_url, headers=get_headers_for_subdomain(subdomain), timeout=25)
                    c_text = c_api.text
                    if "<pre>" in c_text:
                        m = re.search(r'<pre>(.*?)</pre>', c_text, re.DOTALL | re.IGNORECASE)
                        if m: c_text = m.group(1)
                    c_data = json.loads(c_text)
                    if "data" in c_data and "episodes" in c_data["data"]:
                        eps_list = c_data["data"]["episodes"]
                        target_ep = next((e for e in eps_list if str(e.get("chapterOrder")) == str(ep)), None)
                        if target_ep and "chapterId" in target_ep:
                            chapter_id = target_ep["chapterId"]
                            c_vid_url = f"https://{subdomain}.dramafren.org/?api_path=/book/{show_id}/chapter/{chapter_id}&lang=en"
                            c_vid_r = await fetch_url_async(session, c_vid_url, headers=get_headers_for_subdomain(subdomain), timeout=25)
                            c_vid_text = c_vid_r.text
                            if "<pre>" in c_vid_text:
                                m2 = re.search(r'<pre>(.*?)</pre>', c_vid_text, re.DOTALL | re.IGNORECASE)
                                if m2: c_vid_text = m2.group(1)
                            c_vid_data = json.loads(c_vid_text)
                            c_data_block = c_vid_data.get("data", {})
                            for key in ['playUrl', 'hdUrl', 'sdUrl', 'fdUrl', 'ldUrl', 'sd265Url', 'sd264Url']:
                                if key in c_data_block and c_data_block[key]:
                                    video_url = c_data_block[key]
                                    is_hls = ".m3u8" in video_url.lower() or ".ts" in video_url.lower() or "/hls" in video_url.lower()
                                    break
                except Exception as e:
                    print(f"CinDraCin SPA API fallback failed for {show_id} EP {ep}: {e}")
                    
            if not video_url:
                try:
                    # Strategy 3.5: Try get_video_url API which needs chapter_id
                    chapter_id = None
                    # Try to find chapterIds array in the watch page HTML
                    print(f"DEBUG: Extracting chapterIds from watch HTML. length of r.text: {len(r.text)}")
                    match_chaps = re.search(r'chapterIds\s*=\s*\[(.*?)\]', r.text, re.IGNORECASE)
                    if match_chaps:
                        try:
                            chaps_str = match_chaps.group(1)
                            chaps_list = [c.strip().strip("'").strip('"') for c in chaps_str.split(',')]
                            # clean empty strings
                            chaps_list = [c for c in chaps_list if c]
                            print(f"DEBUG: Found chaps_list with {len(chaps_list)} items. first item: {chaps_list[0] if chaps_list else 'none'}")
                            
                            # Determine if platform is 0-indexed or 1-indexed by looking at the page links
                            min_ep = 1
                            if 'ep=0&' in r.text or 'no=0&' in r.text or 'ep=0"' in r.text or "ep=0'" in r.text:
                                min_ep = 0
                                
                            idx = ep - min_ep
                            if 0 <= idx < len(chaps_list):
                                chapter_id = chaps_list[idx]
                                print(f"DEBUG: chapter_id set to {chapter_id} for ep {ep} (min_ep: {min_ep}, idx: {idx})")
                        except Exception as e:
                            print(f"DEBUG: Exception extracting chaps_list: {e}")
                    else:
                        print(f"DEBUG: chapterIds regex failed on r.text")
                    
                    if not chapter_id:
                        print(f"DEBUG: chapter_id still None, falling back to detail API")
                        # Fallback to detail API if not found in HTML
                        try:
                            detail_api_url = f"https://{subdomain}.dramafren.org/?api_route=detail&lang=en&id={show_id}&bookId={show_id}"
                            detail_r = await fetch_url_async(session, detail_api_url, headers=get_headers_for_subdomain(subdomain), timeout=25)
                            api_text = detail_r.text
                            if "<pre>" in api_text:
                                m = re.search(r'<pre>(.*?)</pre>', api_text, re.DOTALL | re.IGNORECASE)
                                if m: api_text = m.group(1)
                            detail_data = json.loads(api_text)
                            eps_list = detail_data.get("episodes", [])
                            target_ep = next((e for e in eps_list if str(e.get("index")) == str(ep)), None)
                            if target_ep:
                                if "videos" in target_ep and target_ep["videos"]:
                                    sorted_vids = sorted(target_ep["videos"], key=lambda x: int(x.get("height", 0) or 0))
                                    video_url = sorted_vids[-1]["url"]
                                    is_hls = ".m3u8" in video_url.lower() or ".ts" in video_url.lower() or "/hls" in video_url.lower()
                                elif "chapter_id" in target_ep:
                                    chapter_id = target_ep["chapter_id"]
                        except Exception as e:
                            print(f"DEBUG: Exception extracting from detail API: {e}")
                        
                    if not video_url and chapter_id:
                        for sv in SV_LIST:
                            gvu_api_url = f"https://{subdomain}.dramafren.org/index.php?action=get_video_url&id={show_id}&bookId={show_id}&chap_id={chapter_id}&sv={sv}&lang=en"
                            print(f"DEBUG: Trying Video API logic SV={sv}...")
                            try:
                                gvu_r = await fetch_url_async(session, gvu_api_url, headers=get_headers_for_subdomain(subdomain), timeout=25)
                                gvu_text = gvu_r.text
                                if "<pre>" in gvu_text:
                                    m = re.search(r'<pre>(.*?)</pre>', gvu_text, re.DOTALL | re.IGNORECASE)
                                    if m: gvu_text = m.group(1)
                                gvu_data = json.loads(gvu_text)
                                
                                if gvu_data.get("status") == "success" and gvu_data.get("video_url"):
                                    candidate_url = gvu_data.get("video_url")
                                    loop = asyncio.get_running_loop()
                                    check_res = await loop.run_in_executor(None, lambda url=candidate_url: session.get(url, headers={"Range": "bytes=0-100", **get_headers_for_subdomain(subdomain)}, timeout=10, verify=False))
                                    if check_res.status_code in [200, 206, 301, 302]:
                                        video_url = candidate_url
                                        is_hls = ".m3u8" in video_url.lower() or ".ts" in video_url.lower()
                                        if not is_hls and "#EXTM3U" in check_res.text:
                                            is_hls = True
                                        break
                            except Exception as e:
                                print(f"DEBUG: SPA get_video_url fallback failed for {show_id} EP {ep}: {e}")
                except Exception as e:
                    print(f"DEBUG: SPA get_video_url fallback failed for {show_id} EP {ep}: {e}")

            if not video_url:
                try:
                    # --- Cross-CDN Direct API Fallback START ---
                    # 1. Try video_server action used by domains like shortmax
                    for server_key in ['server1', 'server2']:
                        vs_url = f"https://cdn-{subdomain}.dramafren.org/index.php?action=video_server&server={server_key}&id={show_id}&ep={ep}&lang=en"
                        print(f"DEBUG: Trying video_server API {server_key}...")
                        try:
                            vs_r = await fetch_url_async(session, vs_url, headers=get_headers_for_subdomain(subdomain), timeout=25)
                            vs_text = vs_r.text
                            if "<pre>" in vs_text:
                                m = re.search(r'<pre>(.*?)</pre>', vs_text, re.DOTALL | re.IGNORECASE)
                                if m: vs_text = m.group(1)
                            vs_data = json.loads(vs_text)
                            if vs_data.get("ok") and vs_data.get("server"):
                                server_info = vs_data.get("server", {})
                                if server_info.get("playUrl"):
                                    video_url = server_info.get("playUrl")
                                    is_hls = ".m3u8" in video_url.lower() or ".ts" in video_url.lower() or "/hls" in video_url.lower()
                                    if server_info.get("qualities") and len(server_info["qualities"]) > 0:
                                        def get_q(q):
                                            m = re.search(r'\d+', q.get("quality", "0"))
                                            return int(m.group(0)) if m else 0
                                        sorted_q = sorted(server_info["qualities"], key=get_q)
                                        if sorted_q[-1].get("url"):
                                            video_url = sorted_q[-1]["url"]
                                            is_hls = ".m3u8" in video_url.lower() or ".ts" in video_url.lower() or "/hls" in video_url.lower()
                                    break
                        except Exception as e:
                            print(f"DEBUG: video_server fallback failed for {server_key}: {e}")

                    if not video_url:
                        # 2. Try get_video action fallback (original logic)
                        for sv in SV_LIST:
                            cdn_api_url = f"https://cdn-{subdomain}.dramafren.org/index.php?action=get_video&id={show_id}&bookId={show_id}&ep={ep}&lang=en&sv={sv}"
                            print(f"DEBUG: Trying CDN API logic SV={sv} (Fallback)...")
                            try:
                                cdn_r = await fetch_url_async(session, cdn_api_url, headers=get_headers_for_subdomain(subdomain), timeout=25)
                                cdn_data = cdn_r.json()
                                if cdn_data and cdn_data.get("ok") and cdn_data.get("videoUrl"):
                                    candidate_url = cdn_data.get("videoUrl")
                                    loop = asyncio.get_running_loop()
                                    check_res = await loop.run_in_executor(None, lambda url=candidate_url: session.head(url, headers=get_headers_for_subdomain(subdomain), timeout=10, verify=False))
                                    if check_res.status_code in [200, 206, 301, 302]:
                                        video_url = candidate_url
                                        is_hls = ".m3u8" in video_url.lower() or ".ts" in video_url.lower() or cdn_data.get("isHls", False)
                                        break
                            except Exception:
                                pass
                        
                        if not video_url:
                            print(f"CDN API fallback failed for {show_id} EP {ep}: No working server found")

                    if not video_url:
                        # 3. Try the new global api.dramafren.org API
                        numeric_id = re.sub(r'\D.*', '', show_id)
                        provider = "dramanova" if subdomain == "reelfren" else subdomain
                        new_api_url = f"https://api.dramafren.org/api/video?provider={provider}&id={numeric_id}&ep={ep}&lang=en&server=1&cv=v21"
                        print(f"DEBUG: Trying new global API {new_api_url} ...")
                        try:
                            # Must use FlareSolverr if it's blocked by Cloudflare. Wait, the user fetched it directly?
                            # Let's try regular fetch, then force flaresolverr.
                            new_api_r = await fetch_url_async(session, new_api_url, headers=get_headers_for_subdomain(subdomain), timeout=25)
                            new_api_data = new_api_r.json()
                            if new_api_data.get("videoUrl"):
                                candidate_url = new_api_data.get("videoUrl")
                                loop = asyncio.get_running_loop()
                                check_res = await loop.run_in_executor(None, lambda url=candidate_url: session.head(url, headers=get_headers_for_subdomain(subdomain), timeout=10, verify=False))
                                if check_res.status_code in [200, 206, 301, 302]:
                                    video_url = candidate_url
                                    is_hls = ".m3u8" in video_url.lower() or ".ts" in video_url.lower()
                        except Exception as e:
                            print(f"DEBUG: New global API failed: {e}")
                except Exception as e:
                    print(f"CDN API fallback failed for {show_id} EP {ep}: {e}")

            if not video_url:
                if job_id in active_downloads:
                    active_downloads[job_id]["status"] = "failed"
                    active_downloads[job_id]["message"] = "No video stream found."
                    await broadcast_status({"type": "progress", "job_id": job_id, "data": active_downloads[job_id]})
                return False

            out_dir = os.path.join(BASE_DIR, "downloads", clean_filename(show_title))
            if not os.path.exists(out_dir):
                os.makedirs(out_dir, exist_ok=True)
            output_mp4 = os.path.join(out_dir, f"EP{ep}.mp4")

            # Save drama cover thumbnail image from local static if applicable
            info_dir = os.path.join(out_dir, "info")
            os.makedirs(info_dir, exist_ok=True)
            cover_file = os.path.join(info_dir, "cover.jpg")
            if not os.path.exists(cover_file) and cover and cover.startswith("/static/"):
                try:
                    local_src = os.path.join(BASE_DIR, cover.replace("/static/", "").replace("/", os.sep))
                    if os.path.exists(local_src):
                        shutil.copyfile(local_src, cover_file)
                except Exception:
                    pass

        except Exception as e:
            print(f"Fetch failed for EP {ep}: {e}")
            if job_id in active_downloads:
                active_downloads[job_id]["status"] = "failed"
                active_downloads[job_id]["message"] = f"Fetch Error: {str(e)}"
                await broadcast_status({"type": "progress", "job_id": job_id, "data": active_downloads[job_id]})
            return False

    if not video_url:
        if job_id in active_downloads:
            active_downloads[job_id]["status"] = "failed"
            active_downloads[job_id]["message"] = "No video stream found."
            await broadcast_status({"type": "progress", "job_id": job_id, "data": active_downloads[job_id]})
        return False

    # =========================================================================
    # PHASE 2: Video Downloading & Transcoding (Governed by EPISODE_SEM = 6)
    # Runs simultaneously with Phase 1 fetching
    # =========================================================================
    if job_id not in active_downloads:
        return False
    active_downloads[job_id]["message"] = "Waiting in download queue..."
    await broadcast_status({"type": "progress", "job_id": job_id, "data": active_downloads[job_id]})

    async with EPISODE_SEM:
        if job_id not in active_downloads:
            return False
        try:
            # Check if video_url is a direct MP4 file
            if subdomain == "stardusttv" and video_url:
                if ".m3u8" in video_url.lower() or "/hls" in video_url.lower():
                    is_hls = True
                    is_mp4 = False
                elif ".mp4" in video_url.lower():
                    is_hls = False
                    is_mp4 = True
            else:
                is_mp4 = False
                if is_hls is not None:
                    is_mp4 = not is_hls
                else:
                    is_mp4 = ".mp4" in video_url.lower() or (".m3u8" not in video_url.lower() and not re.search(r'\.\d{3,4}p', video_url.lower()))
                    if is_mp4:
                        try:
                            loop = asyncio.get_running_loop()
                            probe_base_hdrs = (
                                dict(ts_resolved_dl_headers)
                                if (subdomain == "toonspace" and ts_resolved_dl_headers)
                                else get_headers_for_subdomain(subdomain)
                            )
                            check_res = await loop.run_in_executor(None, lambda url=video_url, bh=probe_base_hdrs: session.get(url, headers={"Range": "bytes=0-100", **bh}, timeout=10, verify=False))
                            if check_res.status_code in [200, 206] and "#EXTM3U" in check_res.text:
                                is_mp4 = False
                                is_hls = True
                        except: pass
            
            if is_mp4:
                if job_id not in active_downloads:
                    return False
                active_downloads[job_id]["status"] = "downloading"
                active_downloads[job_id]["message"] = "Downloading direct MP4 file..."
                await broadcast_status({"type": "progress", "job_id": job_id, "data": active_downloads[job_id]})
                
                loop = asyncio.get_running_loop()
                cancelling_flag = [False]
                def download_direct_mp4():
                    active_url = video_url
                    refresh_pair = fanqie_refresh_ref

                    def _prepare_headers_and_enc(cur_url: str):
                        if subdomain == "toonspace" and ts_resolved_dl_headers:
                            hdrs = dict(ts_resolved_dl_headers)
                        elif subdomain == "toonspace":
                            hdrs = build_media_download_headers(cur_url, build_toonspace_auth_headers(request_headers))
                        else:
                            hdrs = get_headers_for_subdomain(subdomain).copy()
                        e_info = ENCRYPT_INFO.get(cur_url, {})
                        mob = e_info.get("is_mobile", False)
                        if "a=8662" in cur_url or mob:
                            hdrs.pop("Referer", None)
                        else:
                            if "qznovelvod.com" in cur_url:
                                hdrs["Referer"] = "https://hongguoduanju.com/"
                            elif "fqnovel.com" in cur_url:
                                hdrs["Referer"] = "https://changdunovel.com/"
                            elif subdomain in ["fanqie", "hongguo"]:
                                hdrs["Referer"] = "https://hongguoduanju.com/"
                        return hdrs, e_info

                    dl_headers, enc_info = _prepare_headers_and_enc(active_url)
                    exp_ts = int(enc_info.get("expire_time") or _extract_stream_expiry(active_url) or 0)
                    if exp_ts > 0 and (time.time() + 60) >= exp_ts and subdomain in ("fanqie", "hongguo") and refresh_pair:
                        refreshed = resolve_hongguo_episode_stream(refresh_pair[0], refresh_pair[1], force_refresh=True)
                        if refreshed:
                            active_url = refreshed
                            dl_headers, enc_info = _prepare_headers_and_enc(active_url)

                    spade_a = enc_info.get("spade_a", "")
                    target_file = output_mp4 + ".tmp"
                    sess = get_shared_session()

                    def _probe_or_failover():
                        nonlocal active_url, dl_headers, enc_info, spade_a
                        t_len = 0
                        probe_status = 0
                        if "X-Amz-Signature=" not in active_url:
                            try:
                                h_res = sess.head(active_url, headers=dl_headers, timeout=6, verify=False)
                                probe_status = h_res.status_code
                                if h_res.status_code in [200, 206]:
                                    t_len = int(h_res.headers.get('content-length', 0))
                            except Exception:
                                probe_status = -1
                        if t_len == 0 and probe_status not in (403, 410):
                            try:
                                g_probe = sess.get(active_url, headers=dl_headers, stream=True, timeout=6, verify=False)
                                try:
                                    probe_status = g_probe.status_code
                                    if g_probe.status_code in [200, 206]:
                                        t_len = int(g_probe.headers.get('content-length', 0))
                                finally:
                                    g_probe.close()
                            except Exception:
                                probe_status = -1

                        if probe_status in (403, 410, -1) and subdomain in ("fanqie", "hongguo"):
                            b_url = enc_info.get("backup_url", "")
                            if b_url:
                                active_url = b_url
                                dl_headers, enc_info = _prepare_headers_and_enc(active_url)
                                spade_a = enc_info.get("spade_a", "")
                            elif refresh_pair:
                                refreshed = resolve_hongguo_episode_stream(refresh_pair[0], refresh_pair[1], force_refresh=True)
                                if refreshed and refreshed != active_url:
                                    active_url = refreshed
                                    dl_headers, enc_info = _prepare_headers_and_enc(active_url)
                                    spade_a = enc_info.get("spade_a", "")
                            if "X-Amz-Signature=" not in active_url:
                                try:
                                    h2 = sess.head(active_url, headers=dl_headers, timeout=6, verify=False)
                                    if h2.status_code in [200, 206]:
                                        t_len = int(h2.headers.get('content-length', 0))
                                except Exception:
                                    pass
                        return t_len

                    total_len = _probe_or_failover()
                            
                    NUM_WORKERS = 4
                    use_multithread = total_len > (20 * 1024 * 1024)
                    
                    if use_multithread:
                        chunk_size = total_len // NUM_WORKERS
                        ranges = []
                        for i in range(NUM_WORKERS):
                            start = i * chunk_size
                            end = (start + chunk_size - 1) if i < NUM_WORKERS - 1 else (total_len - 1)
                            ranges.append((i, start, end))
                            
                        with open(target_file, 'wb') as f:
                            f.seek(total_len - 1)
                            f.truncate(total_len)
                            
                        def fetch_part(part_id, start_b, end_b):
                            if job_id not in active_downloads:
                                return False
                            if job_id in active_tasks and active_tasks[job_id].cancelled():
                                return False
                            r_headers = dl_headers.copy()
                            r_headers["Range"] = f"bytes={start_b}-{end_b}"
                            res = sess.get(active_url, headers=r_headers, stream=True, timeout=30, verify=False)
                            if res.status_code not in [200, 206]:
                                if subdomain == "toonspace":
                                    raw_err = ""
                                    try:
                                        raw_err = res.text[:500]
                                    except Exception:
                                        pass
                                    raise classify_http_download_failure(res.status_code, raw_err, media_url=active_url)
                                raise Exception(f"Chunk {part_id} HTTP error: {res.status_code}")
                            with open(target_file, "r+b") as fp:
                                fp.seek(start_b)
                                for chunk in res.iter_content(chunk_size=512*1024):
                                    if job_id not in active_downloads:
                                        return False
                                    if job_id in active_tasks and active_tasks[job_id].cancelled():
                                        return False
                                    if chunk:
                                        fp.write(chunk)
                            return True
                            
                        from concurrent.futures import ThreadPoolExecutor, as_completed
                        with ThreadPoolExecutor(max_workers=NUM_WORKERS) as executor:
                            futures = [executor.submit(fetch_part, pid, sb, eb) for pid, sb, eb in ranges]
                            for future in as_completed(futures):
                                future.result()
                    else:
                        res = sess.get(active_url, headers=dl_headers, stream=True, timeout=30, verify=False)
                        if res.status_code in (403, 410) and subdomain in ("fanqie", "hongguo") and refresh_pair:
                            refreshed = resolve_hongguo_episode_stream(refresh_pair[0], refresh_pair[1], force_refresh=True)
                            if refreshed:
                                active_url = refreshed
                                dl_headers, enc_info = _prepare_headers_and_enc(active_url)
                                spade_a = enc_info.get("spade_a", "")
                                res = sess.get(active_url, headers=dl_headers, stream=True, timeout=30, verify=False)
                        if res.status_code not in [200, 206]:
                            if subdomain == "toonspace":
                                raw_err = ""
                                try:
                                    raw_err = res.text[:500]
                                except Exception:
                                    pass
                                raise classify_http_download_failure(res.status_code, raw_err, media_url=active_url)
                            raise Exception(f"CDN returned HTTP {res.status_code} while downloading stream")
                        aborted = False
                        with open(target_file, 'wb') as f:
                            downloaded_b = 0
                            last_update = time.time()
                            for chunk in res.iter_content(chunk_size=512*1024):
                                if job_id not in active_downloads or cancelling_flag[0]:
                                    aborted = True
                                    break
                                if job_id in active_tasks and active_tasks[job_id].cancelled():
                                    aborted = True
                                    break
                                if chunk:
                                    f.write(chunk)
                                    downloaded_b += len(chunk)
                                    now = time.time()
                                    if total_len > 0 and (now - last_update > 0.4):
                                        last_update = now
                                        pct = int((downloaded_b / total_len) * 95)
                                        if job_id in active_downloads:
                                            active_downloads[job_id]["progress"] = pct
                                            asyncio.run_coroutine_threadsafe(
                                                broadcast_status({"type": "progress", "job_id": job_id, "data": active_downloads[job_id]}),
                                                loop
                                            )
                        if aborted or cancelling_flag[0] or job_id not in active_downloads or (job_id in active_tasks and active_tasks[job_id].cancelled()):
                            try:
                                if os.path.exists(target_file):
                                    os.remove(target_file)
                            except Exception:
                                pass
                            return False
                                    
                    # --- Instant Stream Copy & In-Memory DRM Decryption ---
                    if spade_a:
                        try:
                            from signer.spade import offline_decrypt
                            dec_res = offline_decrypt.offline_decrypt(spade_a, target_file, output_mp4)
                            if not dec_res or not os.path.exists(output_mp4) or os.path.getsize(output_mp4) == 0:
                                raise Exception("offline_decrypt failed to produce valid output file")
                            try: os.remove(target_file)
                            except: pass
                        except Exception as e:
                            print(f"Spade decryption error: {e}")
                            raise Exception(f"Failed to decrypt spade DRM key: {e}")
                    else:
                        if os.path.exists(output_mp4):
                            try: os.remove(output_mp4)
                            except: pass
                        os.rename(target_file, output_mp4)
                        
                    return True
                    
                try:
                    dl_ok = await loop.run_in_executor(None, download_direct_mp4)
                except asyncio.CancelledError:
                    cancelling_flag[0] = True
                    raise
                if not dl_ok:
                    return False
                
                if job_id in active_downloads:
                    active_downloads[job_id]["progress"] = 100
                    active_downloads[job_id]["status"] = "completed"
                    active_downloads[job_id]["message"] = (
                        "Completed"
                        if subdomain == "toonspace"
                        else f"Finished! Saved to downloads/{clean_filename(show_title)}/EP{ep}.mp4"
                    )
                    active_downloads[job_id]["save_path"] = os.path.abspath(output_mp4)
                    await broadcast_status({"type": "progress", "job_id": job_id, "data": active_downloads[job_id]})
            else:
                # Handle HLS .m3u8 download
                hls_url = video_url
                active_downloads[job_id]["status"] = "downloading"
                active_downloads[job_id]["message"] = "Downloading HLS stream via FFmpeg..."
                await broadcast_status({"type": "progress", "job_id": job_id, "data": active_downloads[job_id]})
                
                # Attempt direct FFmpeg stream download (handles master playlists, variant audio & AES-128 natively)
                user_agent = SUBDOMAIN_USER_AGENTS.get(subdomain, "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
                ffmpeg_direct_cmd = [
                    get_ffmpeg_bin(), "-y"
                ]
                if active_proxy:
                    ffmpeg_direct_cmd.extend(["-http_proxy", active_proxy])
                elif subdomain == "qqvideo" and QQ_PROXY_URL:
                    ffmpeg_direct_cmd.extend(["-http_proxy", QQ_PROXY_URL])
                    
                ffmpeg_hdr_lines = [f"User-Agent: {user_agent}"]
                if subdomain == "toonspace":
                    eff_hls_hdrs = dict(ts_resolved_dl_headers) if ts_resolved_dl_headers else build_media_download_headers(hls_url, build_toonspace_auth_headers(request_headers))
                    user_agent = eff_hls_hdrs.get("User-Agent", user_agent)
                    ffmpeg_hdr_lines = [f"{hk}: {hv}" for hk, hv in eff_hls_hdrs.items() if hk.lower() != "accept"]
                ffmpeg_direct_cmd.extend([
                    "-headers", "\r\n".join(ffmpeg_hdr_lines) + "\r\n",
                    "-f", "hls",
                    "-i", hls_url,
                    "-c", "copy",
                    "-movflags", "+faststart",
                    output_mp4
                ])
                
                success = False
                if subdomain not in ["qqvideo", "shorttv"] and "shorttv.live" not in hls_url and "shortmax" not in hls_url:
                    success = await run_ffmpeg_async(ffmpeg_direct_cmd)
                
                if not success:
                    print("Direct FFmpeg stream download failed. Falling back to segment parsing loop...")
                    active_downloads[job_id]["message"] = "Downloading playlist..."
                    await broadcast_status({"type": "progress", "job_id": job_id, "data": active_downloads[job_id]})
                    
                    # Fetch HLS playlist text
                    if subdomain == "toonspace":
                        hls_headers = dict(ts_resolved_dl_headers) if ts_resolved_dl_headers else build_media_download_headers(hls_url, build_toonspace_auth_headers(request_headers))
                    else:
                        hls_headers = get_headers_for_subdomain(subdomain).copy()
                        if "Referer" in hls_headers:
                            del hls_headers["Referer"]
                    hls_res = await fetch_url_async(session, hls_url, headers=hls_headers, timeout=25)
                        
                    m3u8_text = hls_res.text
                    
                    # Check if this is a Master Playlist (#EXT-X-STREAM-INF)
                    if "#EXT-X-STREAM-INF" in m3u8_text or "#EXT-X-MEDIA" in m3u8_text:
                        print("Master playlist detected. Resolving variant stream playlist...")
                        parsed_master = urlparse(hls_url)
                        master_query = parsed_master.query
                        base_master_path = hls_url.rsplit('/', 1)[0] + '/'
                        stream_url = None
                        
                        lines = [l.strip() for l in m3u8_text.splitlines() if l.strip()]
                        for i, line in enumerate(lines):
                            if line.startswith("#EXT-X-STREAM-INF"):
                                if i + 1 < len(lines) and not lines[i+1].startswith("#"):
                                    sub_path = lines[i+1]
                                    if sub_path.startswith("http"):
                                        stream_url = sub_path
                                    elif sub_path.startswith("/"):
                                        stream_url = f"{parsed_master.scheme}://{parsed_master.netloc}{sub_path}"
                                    else:
                                        stream_url = base_master_path + sub_path
                                    
                                    if master_query and "?" not in stream_url:
                                        stream_url += f"?{master_query}"
                                    elif master_query and "X-Amz-Signature=" not in stream_url:
                                        stream_url += f"&{master_query}"
                                    break
                        
                        if stream_url:
                            hls_url = stream_url
                            hls_res = await fetch_url_async(session, hls_url, headers=hls_headers, timeout=25)
                            m3u8_text = hls_res.text
                            
                    ts_files = []
                    for line in m3u8_text.splitlines():
                        line = line.strip()
                        if line and not line.startswith("#"):
                            ts_files.append(line)
                            
                    if not ts_files:
                        raise Exception("No segments found in the playlist.")
                        
                    total_segments = len(ts_files)
                    active_downloads[job_id]["message"] = f"Downloading 0/{total_segments} segments..."
                    await broadcast_status({"type": "progress", "job_id": job_id, "data": active_downloads[job_id]})
                    
                    # Create temp folder
                    temp_dir = f"temp_{show_id}_{ep}"
                    if not os.path.exists(temp_dir):
                        os.makedirs(temp_dir)
                        
                    parsed_hls = urlparse(hls_url)
                    base_path = hls_url.rsplit('/', 1)[0] + '/'
                    query_str = parsed_hls.query
                    
                    sem = asyncio.Semaphore(24)
                    segment_paths = []
                    download_tasks = []
                    downloaded_count = 0
                    last_broadcast = 0
                    lock = asyncio.Lock()
                    
                    for idx, ts_file in enumerate(ts_files):
                        ts_url = ts_file
                        if not ts_url.startswith("http"):
                            ts_url = base_path + ts_file
                            if query_str and "?" not in ts_url:
                                ts_url += f"?{query_str}"
                            elif query_str and "X-Amz-Signature=" not in ts_url:
                                ts_url += f"&{query_str}"
                                
                        segment_path = os.path.join(temp_dir, f"seg_{idx:04d}.ts")
                        segment_paths.append(segment_path)
                        
                        async def d_task(url=ts_url, path=segment_path, current_idx=idx):
                            nonlocal downloaded_count, last_broadcast
                            if job_id not in active_downloads:
                                return
                            if subdomain == "toonspace":
                                seg_headers = build_media_download_headers(url, ts_resolved_dl_headers or build_toonspace_auth_headers(request_headers))
                            else:
                                seg_headers = get_headers_for_subdomain(subdomain).copy()
                                if "Referer" in seg_headers:
                                    del seg_headers["Referer"]
                            succ = await download_segment_async(session, url, seg_headers, path, sem)
                            if not succ:
                                raise Exception(f"Failed to download segment index {current_idx+1}")
                            async with lock:
                                downloaded_count += 1
                                cur = downloaded_count
                            now = loop.time()
                            if now - last_broadcast > 0.35 or cur == total_segments:
                                last_broadcast = now
                                percent = int((cur / total_segments) * 90)
                                if job_id in active_downloads:
                                    active_downloads[job_id]["progress"] = percent
                                    active_downloads[job_id]["message"] = f"Downloading {cur}/{total_segments} segments..."
                                    await broadcast_status({"type": "progress", "job_id": job_id, "data": active_downloads[job_id]})
                            
                        download_tasks.append(d_task())
                        
                    await asyncio.gather(*download_tasks)
                    
                    concat_ts_path = os.path.join(temp_dir, "concat.ts")
                    with open(concat_ts_path, "wb") as outfile:
                        for seg_path in segment_paths:
                            with open(seg_path, "rb") as infile:
                                outfile.write(infile.read())
                                
                    ffmpeg_cmd = [
                        get_ffmpeg_bin(), "-y",
                        "-i", concat_ts_path,
                        "-c:v", "copy",
                        "-c:a", "aac",
                        "-movflags", "+faststart",
                        output_mp4
                    ]
                    
                    if job_id in active_downloads:
                        active_downloads[job_id]["progress"] = 92
                        active_downloads[job_id]["message"] = "Processing video container..."
                        await broadcast_status({"type": "progress", "job_id": job_id, "data": active_downloads[job_id]})
                    
                    succ = await run_ffmpeg_async(ffmpeg_cmd)
                    if not succ:
                        raise Exception("FFmpeg failed to concatenate and process video segments.")
                        
                if job_id in active_downloads:
                    active_downloads[job_id]["progress"] = 100
                    active_downloads[job_id]["status"] = "completed"
                    active_downloads[job_id]["message"] = (
                        "Completed"
                        if subdomain == "toonspace"
                        else f"Finished! Saved to downloads/{clean_filename(show_title)}/EP{ep}.mp4"
                    )
                    active_downloads[job_id]["save_path"] = os.path.abspath(output_mp4)
                    await broadcast_status({"type": "progress", "job_id": job_id, "data": active_downloads[job_id]})
            
            # Delete temp folder if exists
            temp_dir = f"temp_{show_id}_{ep}"
            shutil.rmtree(temp_dir, ignore_errors=True)
            
        except asyncio.CancelledError:
            if job_id in active_downloads:
                active_downloads[job_id]["status"] = "cancelled"
                active_downloads[job_id]["message"] = "Cancelled"
                await broadcast_status({"type": "progress", "job_id": job_id, "data": active_downloads[job_id]})
            temp_dir = f"temp_{show_id}_{ep}"
            shutil.rmtree(temp_dir, ignore_errors=True)
            if 'output_mp4' in locals():
                for candidate_path in (output_mp4 + ".tmp", output_mp4):
                    if os.path.exists(candidate_path):
                        try:
                            os.remove(candidate_path)
                        except Exception:
                            pass
            raise
        except ToonSpaceDownloadError as ts_dl_exc:
            if job_id in active_downloads:
                active_downloads[job_id]["status"] = "failed"
                active_downloads[job_id]["message"] = ts_dl_exc.display_message
                active_downloads[job_id]["error_code"] = ts_dl_exc.error_code
                active_downloads[job_id]["http_status"] = ts_dl_exc.http_status
                active_downloads[job_id]["http_response"] = ts_dl_exc.http_response
                active_downloads[job_id]["retryable"] = ts_dl_exc.retryable
                await broadcast_status({"type": "progress", "job_id": job_id, "data": active_downloads[job_id]})
            temp_dir = f"temp_{show_id}_{ep}"
            shutil.rmtree(temp_dir, ignore_errors=True)
        except Exception as e:
            print(f"Download failed for EP {ep}: {e}")
            if job_id in active_downloads:
                active_downloads[job_id]["status"] = "failed"
                if subdomain == "toonspace":
                    import requests as _std_req
                    if isinstance(e, (_std_req.exceptions.RequestException, OSError, TimeoutError, ConnectionError)):
                        active_downloads[job_id]["message"] = "Connection failed"
                        active_downloads[job_id]["error_code"] = "connection_failed"
                        active_downloads[job_id]["http_response"] = str(e)
                        active_downloads[job_id]["retryable"] = True
                    else:
                        active_downloads[job_id]["message"] = str(e)
                else:
                    active_downloads[job_id]["message"] = f"Error: {str(e)}"
                await broadcast_status({"type": "progress", "job_id": job_id, "data": active_downloads[job_id]})
            # Cleanup if temp dir exists
            temp_dir = f"temp_{show_id}_{ep}"
            shutil.rmtree(temp_dir, ignore_errors=True)
        finally:
            active_tasks.pop(job_id, None)
            global AUTO_SHUTDOWN_PC
            active = [job for job in active_downloads.values() if job.get("status") not in ["completed", "failed", "error"]]
            if not active and AUTO_SHUTDOWN_PC:
                print("All tasks completed. Triggering PC shutdown...")
                AUTO_SHUTDOWN_PC = False
                os.system("shutdown /s /t 60 /c \"All downloads completed. Shutting down in 60 seconds.\"")
                AUTO_SHUTDOWN_PC = False
                os.system("shutdown /s /t 60 /c \"All downloads completed. Shutting down in 60 seconds.\"")

async def process_cover_task(show_title: str, cover_url: str):
    if not cover_url or not show_title:
        return
        
    loop = asyncio.get_running_loop()
    clean_title = clean_filename(show_title)
    download_dir = os.path.join(BASE_DIR, "downloads", clean_title)
    os.makedirs(download_dir, exist_ok=True)
    
    info_dir = os.path.join(download_dir, "info")
    os.makedirs(info_dir, exist_ok=True)
    
    urls = cover_url.split("|")
    for i, url in enumerate(urls):
        filename = "cover.jpg" if i == 0 else f"cover{i+1}.jpg"
        orig_path = os.path.join(info_dir, filename)
        
        try:
            if not os.path.exists(orig_path):
                if url.startswith("/static/"):
                    local_src = os.path.join(BASE_DIR, url.replace("/static/", "").replace("/", os.sep))
                    if os.path.exists(local_src):
                        shutil.copyfile(local_src, orig_path)
                else:
                    target_u = url if url.startswith("http") else f"http://127.0.0.1:8000{url}"
                    r = await loop.run_in_executor(None, lambda u=target_u: requests.get(u, timeout=15))
                    if r.status_code == 200:
                        with open(orig_path, 'wb') as f:
                            f.write(r.content)
            
            # Apply text overlay directly to the file
            if ai_pipeline:
                await loop.run_in_executor(None, ai_pipeline.process_cover_image, orig_path, show_title)
        except Exception as e:
            print(f"Error downloading cover {url}: {e}")

_STREAM_PREP_LOCKS = {}

def _resolve_playable_episode_mp4_sync(subdomain: str, show_id: str, ep: int, slug: Optional[str] = None) -> str:
    """
    Resolves, downloads, and decrypts (if Spade-protected) the complete MP4 for an episode
    into a persistent local stream cache so HTML5 <video> and Range seekers receive
    full-episode media with instant random-access seeking.
    """
    cache_dir = os.path.join(BASE_DIR, "downloads", ".stream_cache")
    os.makedirs(cache_dir, exist_ok=True)
    safe_sub = re.sub(r'[^a-zA-Z0-9_-]', '', str(subdomain))
    safe_id = re.sub(r'[^a-zA-Z0-9_-]', '', str(show_id))
    cached_mp4 = os.path.join(cache_dir, f"{safe_sub}_{safe_id}_EP{ep}.mp4")
    if os.path.exists(cached_mp4) and os.path.getsize(cached_mp4) > 65536:
        return cached_mp4

    if subdomain in ("fanqie", "hongguo"):
        target_url = slug if (slug and slug.startswith("http")) else (
            f"https://hongguoduanju.com/detail?series_id={show_id}"
        )
        item = (
            FANQIE_ITEM_CACHE.get(str(show_id))
            or HONGGUO_ITEM_CACHE.get(str(show_id))
            or (fetch_fanqie_item_data(target_url) if subdomain == "fanqie" else fetch_hongguo_item_data(target_url))
        )
        if not item:
            raise HTTPException(status_code=404, detail="Series metadata not found.")
        series_id = str(item.get("series_id") or item.get("id") or show_id)
        eps_list = item.get("episodes") or []
        chaps = item.get("chapter_ids") or []
        chap_id = ""
        if chaps and 0 < ep <= len(chaps):
            chap_id = str(chaps[ep - 1])
        elif eps_list and 0 < ep <= len(eps_list):
            chap_id = str(eps_list[ep - 1].get("vid") or eps_list[ep - 1].get("url") or "")
        if not chap_id:
            raise HTTPException(status_code=404, detail=f"Episode {ep} not found in series {series_id}.")

        stream_url = resolve_hongguo_episode_stream(series_id, chap_id)
        if not stream_url:
            raise HTTPException(status_code=502, detail="Full episode stream could not be resolved from upstream.")

        enc_info = ENCRYPT_INFO.get(stream_url, {})
        spade_a = enc_info.get("spade_a", "")
        sess = get_shared_session()
        dl_hdrs = {}
        if not ("a=8662" in stream_url or enc_info.get("is_mobile", False)):
            dl_hdrs["Referer"] = "https://hongguoduanju.com/"

        tmp_raw = cached_mp4 + f".{os.getpid()}.raw.mp4"
        tmp_out = cached_mp4 + f".{os.getpid()}.tmp.mp4"
        try:
            resp = sess.get(stream_url, headers=dl_hdrs, stream=True, timeout=30, verify=False)
            if resp.status_code in (403, 410):
                stream_url = resolve_hongguo_episode_stream(series_id, chap_id, force_refresh=True)
                enc_info = ENCRYPT_INFO.get(stream_url, {})
                spade_a = enc_info.get("spade_a", "")
                resp = sess.get(stream_url, headers=dl_hdrs, stream=True, timeout=30, verify=False)
            if resp.status_code not in (200, 206):
                raise HTTPException(status_code=502, detail=f"Upstream media CDN returned HTTP {resp.status_code}.")
            with open(tmp_raw, "wb") as fp:
                for chunk in resp.iter_content(chunk_size=512 * 1024):
                    if chunk:
                        fp.write(chunk)
            if spade_a:
                from signer.spade import offline_decrypt
                dec_res = offline_decrypt.offline_decrypt(spade_a, tmp_raw, tmp_out)
                if not dec_res or not os.path.exists(tmp_out) or os.path.getsize(tmp_out) == 0:
                    raise HTTPException(status_code=500, detail="Failed to decrypt episode media stream.")
                os.replace(tmp_out, cached_mp4)
            else:
                os.replace(tmp_raw, cached_mp4)
            return cached_mp4
        finally:
            for p in (tmp_raw, tmp_out):
                if os.path.exists(p):
                    try:
                        os.remove(p)
                    except Exception:
                        pass

    raise HTTPException(status_code=400, detail=f"Direct playback streaming not supported for subdomain '{subdomain}'.")

@app.get("/api/stream/{subdomain}/{show_id}/{ep}")
async def stream_episode_media(subdomain: str, show_id: str, ep: int, request: Request, slug: Optional[str] = None):
    lock_key = f"{subdomain}_{show_id}_{ep}"
    lock = _STREAM_PREP_LOCKS.setdefault(lock_key, asyncio.Lock())
    async with lock:
        mp4_path = await asyncio.to_thread(_resolve_playable_episode_mp4_sync, subdomain, show_id, ep, slug)

    file_size = os.path.getsize(mp4_path)
    range_header = request.headers.get("range") or request.headers.get("Range")
    if range_header:
        m_range = re.match(r"bytes=(\d*)-(\d*)", range_header.strip())
        if not m_range:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{file_size}"})
        start_s, end_s = m_range.group(1), m_range.group(2)
        if start_s == "" and end_s != "":
            suffix_len = int(end_s)
            start = max(0, file_size - suffix_len)
            end = file_size - 1
        else:
            start = int(start_s) if start_s else 0
            end = int(end_s) if end_s else (file_size - 1)
        if start >= file_size or start < 0 or end < start:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{file_size}"})
        end = min(end, file_size - 1)
        chunk_len = end - start + 1
        with open(mp4_path, "rb") as fp:
            fp.seek(start)
            payload_bytes = fp.read(chunk_len)
        return Response(
            content=payload_bytes,
            status_code=206,
            media_type="video/mp4",
            headers={
                "Content-Range": f"bytes {start}-{end}/{file_size}",
                "Accept-Ranges": "bytes",
                "Content-Length": str(chunk_len),
                "Cache-Control": "public, max-age=3600",
            },
        )

    return FileResponse(
        mp4_path,
        media_type="video/mp4",
        headers={
            "Accept-Ranges": "bytes",
            "Content-Length": str(file_size),
            "Cache-Control": "public, max-age=3600",
        },
    )

@app.post("/api/download")
async def start_download(req: DownloadRequest, request: Request):
    raw_req_headers = dict(request.headers) if request else {}
    req_headers = (
        build_toonspace_auth_headers(raw_req_headers, from_http_request=bool(request))
        if req.subdomain == "toonspace"
        else raw_req_headers
    )
    untrusted_payload = req.model_dump() if hasattr(req, "model_dump") else req.dict()

    if req.subdomain == "toonspace":
        if not req.episodes:
            raise HTTPException(status_code=400, detail="Select at least one episode to download.")
        loop = asyncio.get_running_loop()
        ts_dl_headers = req_headers
        try:
            meta = await loop.run_in_executor(
                None,
                lambda: TOONSPACE_PROVIDER.scan_content(
                    req.slug if (req.slug and ToonSpaceProvider.is_toonspace_url(req.slug)) else (req.id or req.slug or ""),
                    request_headers=ts_dl_headers,
                )
            )
            known_eps = {int(e["ep"]) for e in meta.get("episodes", [])}
        except ToonSpaceURLValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except ToonSpaceAPIError as exc:
            status = exc.status_code if exc.status_code in (401, 403, 404) else 502
            mapped = classify_http_download_failure(exc.status_code, exc.response_body) if exc.status_code else None
            raise HTTPException(status_code=status, detail=mapped.display_message if mapped else "Connection failed")
        for ep_idx in req.episodes:
            if int(ep_idx) not in known_eps:
                raise HTTPException(status_code=404, detail="Media file not found")

    clean_title = clean_filename(req.show_title)
    download_dir = os.path.join(BASE_DIR, "downloads", clean_title)
    os.makedirs(download_dir, exist_ok=True)
    
    info_dir = os.path.join(download_dir, "info")
    os.makedirs(info_dir, exist_ok=True)
    
    # Write metadata text file
    if req.original_title or req.description:
        meta_path = os.path.join(info_dir, "info.txt")
        with open(meta_path, "w", encoding="utf-8") as f:
            f.write(f"original title : {req.original_title or 'N/A'}\n")
            f.write(f"Khmer Title: {req.show_title}\n")
            f.write(f"Description in Khmer: {req.description or 'N/A'}\n")

    if req.cover:
        asyncio.create_task(process_cover_task(req.show_title, req.cover))
        

    for ep in req.episodes:
        job_id = f"{req.subdomain}_{req.id}_{ep}"
        # Skip if already running or completed
        if job_id in active_downloads and active_downloads[job_id]["status"] in ["loading", "downloading"]:
            continue
        active_downloads[job_id] = {
            "status": "loading",
            "progress": 0,
            "message": "Queued...",
            "show_title": req.show_title,
            "episode": ep,
            "show_id": req.id,
            "subdomain": req.subdomain,
            "slug": req.slug,
            "provider": req.provider,
            "cover": req.cover
        }
        task = asyncio.create_task(download_episode_task(req.subdomain, req.id, ep, req.show_title, req.slug, req.provider, req.cover, req.proxy, req_headers, untrusted_payload))
        active_tasks[job_id] = task

    return {"status": "enqueued", "count": len(req.episodes)}

class OpenFolderRequest(BaseModel):
    path: str

@app.post("/api/open_folder")
async def open_folder(req: OpenFolderRequest):
    try:
        if os.path.exists(req.path):
            subprocess.Popen(f'explorer /select,"{req.path}"')
            return {"status": "ok"}
        return {"status": "error", "message": "File not found"}
    except Exception as e:
        return {"status": "error", "message": str(e)}

@app.post("/api/queue/clear_completed")
async def clear_completed_queue():
    for job_id in list(active_downloads.keys()):
        if active_downloads.get(job_id, {}).get("status") in ["completed", "failed", "error"]:
            active_downloads.pop(job_id, None)
            active_tasks.pop(job_id, None)
    await broadcast_status({"type": "queue_sync", "downloads": active_downloads})
    return {"status": "ok"}

@app.post("/api/queue/clear_all")
async def clear_all_queue():
    for task in list(active_tasks.values()):
        if not task.done():
            task.cancel()
    active_tasks.clear()
    active_downloads.clear()
    await broadcast_status({"type": "queue_sync", "downloads": active_downloads})
    return {"status": "ok"}




class FanqieEpisodeItem(BaseModel):
    ep: int
    vid: str
    series_id: str

class FanqieSeriesRequest(BaseModel):
    title: str
    series_id: str
    episodes: list[FanqieEpisodeItem]

@app.post("/api/enqueue_fanqie_series")
async def enqueue_fanqie_series(req: FanqieSeriesRequest):
    enqueued = 0
    clean_title = clean_filename(req.title)
    out_dir = os.path.join(BASE_DIR, "downloads", clean_title)
    if not os.path.exists(out_dir):
        os.makedirs(out_dir, exist_ok=True)

    for item in req.episodes:
        ep = item.ep
        job_id = f"fanqie_{req.series_id}_{ep}"
        if job_id not in active_downloads:
            active_downloads[job_id] = {
                "show_title": clean_title,
                "episode": ep,
                "status": "loading",
                "progress": 0,
                "message": f"Queued (Series: {clean_title})",
                "subdomain": "fanqie",
                "show_id": item.series_id,
                "slug": item.vid,
                "provider": "fanqie_native"
            }
            task = asyncio.create_task(download_episode_task("fanqie", item.series_id, ep, clean_title, slug=item.vid, provider="fanqie_native"))
            active_tasks[job_id] = task
            enqueued += 1

    await broadcast_status({"type": "queue_sync", "downloads": active_downloads})
    return {"status": "ok", "enqueued": enqueued, "title": clean_title}



@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    websocket_connections.add(websocket)
    try:
        # Send current download states upon connection
        await websocket.send_json({"type": "init", "downloads": active_downloads})
        while True:
            # Keep connection open
            await websocket.receive_text()
    except WebSocketDisconnect:
        websocket_connections.remove(websocket)
    except Exception as e:
        print("WebSocket error:", e)
        if websocket in websocket_connections:
            websocket_connections.remove(websocket)

if __name__ == '__main__':
    import threading
    import webbrowser
    import time
    import subprocess
    import os
    import multiprocessing

    def open_browser():
        time.sleep(1.5)
        webbrowser.open('http://127.0.0.1:8000')

    threading.Thread(target=open_browser, daemon=True).start()

    fs_bin = os.path.join(BASE_DIR, 'flaresolverr_bin', 'flaresolverr.exe')
    if os.path.exists(fs_bin):
        try:
            fs_p = subprocess.Popen([fs_bin], cwd=os.path.dirname(fs_bin), creationflags=0x08000000)
            assign_subprocess_to_job(fs_p)
        except Exception as e:
            print('Could not start flaresolverr:', e)

    multiprocessing.freeze_support()

    import uvicorn
    uvicorn.run(app, host='127.0.0.1', port=8000, reload=False, workers=1)
