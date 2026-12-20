import datetime
import hashlib
import http.cookiejar
import json
import mimetypes
import os
import random
import re
import socket
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import yt_dlp

socket.setdefaulttimeout(60)

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.json"
HISTORY_FILE = BASE_DIR / "sent_history.json"
COOKIE_FILE = Path(tempfile.gettempdir()) / "mydot_cookie.txt"

BASE_API = "https://api.mydot.one/mydot/api/v1"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

SSL_CONTEXT = ssl.create_default_context()
SSL_CONTEXT.check_hostname = False
SSL_CONTEXT.verify_mode = ssl.CERT_NONE


def log_out(text: str) -> None:
    now = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=3, minutes=30)
    print(f"[{now.strftime('%Y-%m-%d %H:%M:%S')} IRST] {text}", flush=True)


def load_json(path: Path, default):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return default


def save_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def file_sha256(filepath: Path) -> str:
    h = hashlib.sha256()
    with open(filepath, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def build_shorts_url(raw_channel: str) -> str:
    ch = (raw_channel or "").strip()
    if ch.startswith(("http://", "https://")):
        return ch.rstrip("/") if "/shorts" in ch else ch.rstrip("/") + "/shorts"
    ch = ch.lstrip("@").strip("/")
    return f"https://www.youtube.com/@{ch}/shorts"


def clean_channel_label(raw_channel: str) -> str:
    ch = (raw_channel or "").strip()
    ch = re.sub(r"^https?://(www\.)?youtube\.com/", "", ch, flags=re.IGNORECASE)
    ch = ch.split("?")[0].strip("/").split("/")[0].lstrip("@")
    return re.sub(r"[^a-zA-Z0-9_.-]", "", ch) or "yt_channel"


def build_clean_caption(raw_title: str, remove_terms: list, hashtags: str) -> str:
    text = (raw_title or "").strip()
    for term in remove_terms or []:
        t = (term or "").strip()
        if t:
            text = re.sub(re.escape(t), "", text, flags=re.IGNORECASE)

    out_lines = []
    for ln in text.splitlines():
        ln = re.sub(r"[ \t]+", " ", ln).strip()
        if ln:
            out_lines.append(ln)

    cleaned = "\n".join(out_lines).strip()
    hashtags = (hashtags or "").strip()
    if cleaned and hashtags:
        return f"{cleaned}\n\n{hashtags}"
    return cleaned or hashtags


def prepare_yt_cookies(raw_text: str, out_path: Path) -> Path | None:
    text = (raw_text or "").lstrip("\ufeff").strip()
    if not text:
        return None

    if text.startswith("["):
        try:
            items = json.loads(text)
            if isinstance(items, list):
                lines = ["# Netscape HTTP Cookie File"]
                count = 0
                for c in items:
                    if not isinstance(c, dict):
                        continue
                    domain = str(c.get("domain") or "").strip()
                    name = str(c.get("name") or "").strip()
                    value = str(c.get("value") or "")
                    if not domain or not name:
                        continue
                    if not c.get("hostOnly", False) and not domain.startswith("."):
                        domain = "." + domain
                    flag = "TRUE" if domain.startswith(".") else "FALSE"
                    path = str(c.get("path") or "/")
                    secure = "TRUE" if c.get("secure") else "FALSE"
                    try:
                        exp = int(float(c.get("expirationDate") or 0))
                    except (ValueError, TypeError):
                        exp = 0
                    lines.append(f"{domain}\t{flag}\t{path}\t{secure}\t{exp}\t{name}\t{value}")
                    count += 1
                if count > 0:
                    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
                    log_out(f"[YT] کوکی یوتیوب از فرمت JSON بارگذاری شد ({count} رکورد).")
                    return out_path
        except Exception as e:
            log_out(f"[WARN] خطا در خواندن JSON کوکی یوتیوب: {e}")

    normalized_lines = [ln.rstrip("\r") for ln in text.splitlines() if ln.strip()]
    has_header = any(
        ln.startswith("# Netscape") or ln.startswith("# HTTP Cookie File")
        for ln in normalized_lines[:3]
    )
    if not has_header:
        normalized_lines.insert(0, "# Netscape HTTP Cookie File")

    valid_rows = sum(
        1 for ln in normalized_lines
        if not ln.startswith("#") and len(ln.split("\t")) >= 7
    )
    if valid_rows == 0:
        log_out("[WARN] متن YT_COOKIES_TXT ساختار معتبر ندارد؛ ادامه بدون کوکی.")
        return None

    out_path.write_text("\n".join(normalized_lines) + "\n", encoding="utf-8")
    log_out(f"[YT] کوکی یوتیوب بارگذاری شد ({valid_rows} رکورد معتبر).")
    return out_path


# ======================= ۱. کلاینت مستقیم API مای‌دات =======================

def is_throttled_response(res: dict) -> bool:
    raw = (res.get("raw") or "").lower()
    return res.get("code") == 429 or "throttled" in raw or "expected available in" in raw


def extract_throttle_seconds(res: dict) -> int:
    jitter = random.randint(3, 8)
    data = res.get("data")
    if isinstance(data, dict) and data.get("retry_after") is not None:
        try:
            return int(float(data["retry_after"])) + jitter
        except (ValueError, TypeError):
            pass
    raw_text = res.get("raw") or ""
    match = re.search(r"Expected available in\s+(\d+(?:\.\d+)?)\s+seconds?", raw_text, re.IGNORECASE)
    if match:
        return int(float(match.group(1))) + jitter
    return 60 + jitter


class MyDotSession:
    def __init__(self, username: str, password: str, cookie_path: Path):
        self.username = username
        self.password = password
        self.cookie_path = str(cookie_path)
        self.cj = http.cookiejar.MozillaCookieJar(self.cookie_path)
        if os.path.exists(self.cookie_path):
            try:
                self.cj.load(ignore_discard=True, ignore_expires=True)
            except Exception:
                pass
        https_handler = urllib.request.HTTPSHandler(context=SSL_CONTEXT)
        cookie_handler = urllib.request.HTTPCookieProcessor(self.cj)
        self.opener = urllib.request.build_opener(https_handler, cookie_handler)

    def reset_cookies(self) -> None:
        self.cj.clear()
        if os.path.exists(self.cookie_path):
            try:
                os.remove(self.cookie_path)
            except Exception:
                pass

    def _get_csrf_token(self) -> str:
        for cookie in self.cj:
            if cookie.name in ("csrftoken", "csrf_token"):
                return cookie.value
        return ""

    def save_cookies(self) -> None:
        try:
            self.cj.save(ignore_discard=True, ignore_expires=True)
        except Exception:
            pass

    def call_api(self, endpoint: str, method: str = "GET", body: dict = None) -> dict:
        url = endpoint if endpoint.startswith("http") else (BASE_API + endpoint)
        m_upper = method.upper()
        for attempt in range(3):
            headers = {
                "Accept": "application/json, text/plain, */*",
                "User-Agent": USER_AGENT,
                "Origin": "https://mydot.one",
                "Referer": "https://mydot.one/",
            }
            csrf = self._get_csrf_token()
            if csrf:
                headers["X-CSRFToken"] = csrf
            data_bytes = None
            if m_upper in ("POST", "PATCH", "PUT"):
                headers["Content-Type"] = "application/json"
                data_bytes = json.dumps(body if body is not None else {}, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(url, data=data_bytes, headers=headers, method=m_upper)
            try:
                with self.opener.open(req, timeout=35) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    self.save_cookies()
                    try:
                        parsed = json.loads(raw)
                    except Exception:
                        parsed = None
                    return {"code": resp.getcode(), "data": parsed, "raw": raw}
            except urllib.error.HTTPError as e:
                raw = e.read().decode("utf-8", errors="replace")
                self.save_cookies()
                try:
                    parsed = json.loads(raw)
                except Exception:
                    parsed = None
                return {"code": e.code, "data": parsed, "raw": raw}
            except (urllib.error.URLError, socket.timeout, ConnectionError, OSError) as net_err:
                log_out(f"[WARN] اختلال شبکه ({attempt + 1}/3): {net_err}")
                time.sleep(5)
        return {"code": 0, "data": None, "raw": "Network error"}

    def put_presigned_file(self, upload_url: str, filepath: Path, mime_type: str = "video/mp4") -> tuple:
        file_bytes = filepath.read_bytes()
        for attempt in range(3):
            headers = {
                "Content-Type": mime_type,
                "Content-Length": str(len(file_bytes)),
                "User-Agent": USER_AGENT,
            }
            req = urllib.request.Request(upload_url, data=file_bytes, headers=headers, method="PUT")
            try:
                with urllib.request.urlopen(req, context=SSL_CONTEXT, timeout=240) as resp:
                    return resp.getcode() in (200, 201, 204), f"HTTP {resp.getcode()}"
            except urllib.error.HTTPError as e:
                return False, f"HTTP {e.code}: {e.read().decode('utf-8', errors='replace')[:180]}"
            except (urllib.error.URLError, socket.timeout, ConnectionError, OSError) as net_err:
                log_out(f"[WARN] خطای شبکه در آپلود ({attempt + 1}/3): {net_err}")
                time.sleep(5)
        return False, "Upload network timeout"

    def ensure_login(self, force: bool = False) -> bool:
        if force:
            self.reset_cookies()
        log_out(f"[AUTH] در حال ورود به مای‌دات با حساب ({self.username})...")
        login_res = self.call_api("/auth/login/", "POST", {
            "identifier": self.username,
            "password": self.password,
        })
        if login_res["code"] == 200:
            ldata = login_res.get("data") or {}
            uobj = ldata.get("user") if isinstance(ldata.get("user"), dict) else ldata
            log_out(f"[OK] ورود موفق به پیج @{uobj.get('username') or self.username} انجام شد.")
            return True
        log_out(f"[ERR] خطا در لاگین: کد {login_res['code']} | پاسخ: {(login_res.get('raw') or '')[:180]}")
        return False

    def upload_and_publish_video(self, video_path: Path, caption: str) -> tuple:
        file_size = video_path.stat().st_size
        ext = video_path.suffix.lower() or ".mp4"
        mime_type = mimetypes.guess_type(str(video_path))[0] or "video/mp4"
        if not mime_type.startswith("video/"):
            mime_type = "video/mp4"

        presign_payload = {
            "file_name": f"yt_{int(time.time())}{ext}",
            "mime_type": mime_type,
            "media_type": "video",
            "size": file_size,
        }

        while True:
            pre_res = self.call_api("/media/presign/", "POST", presign_payload)
            if is_throttled_response(pre_res):
                wait_sec = extract_throttle_seconds(pre_res)
                if wait_sec > 360:
                    return "throttled", f"Throttle {wait_sec}s in presign"
                time.sleep(wait_sec)
                continue
            if pre_res["code"] == 401:
                self.ensure_login(force=True)
                continue
            break

        raw_pre = (pre_res.get("raw") or "")[:200]
        if pre_res["code"] in (400, 413, 415, 422):
            return "reject", f"Presign HTTP {pre_res['code']}: {raw_pre}"
        if pre_res["code"] not in (200, 201) or not isinstance(pre_res.get("data"), dict):
            return "retry", f"Presign HTTP {pre_res['code']}: {raw_pre}"

        pre_data = pre_res["data"]
        upload_url = pre_data.get("upload_url") or pre_data.get("presigned_url") or pre_data.get("url")
        media_id = str(pre_data.get("media_id") or pre_data.get("id") or "")
        if not upload_url or not media_id:
            return "retry", "Invalid presign response"

        log_out(f"[UPLOAD] آپلود ویدیو ({round(file_size / (1024 * 1024), 2)} MB | Media ID: {media_id[:12]}...)...")
        put_ok, put_msg = self.put_presigned_file(upload_url, video_path, mime_type=mime_type)
        if not put_ok:
            return "retry", put_msg

        while True:
            conf_res = self.call_api(f"/media/{media_id}/confirm/", "PATCH", {})
            if is_throttled_response(conf_res):
                wait_sec = extract_throttle_seconds(conf_res)
                if wait_sec > 360:
                    return "throttled", f"Throttle {wait_sec}s in confirm"
                time.sleep(wait_sec)
                continue
            if conf_res["code"] == 401:
                self.ensure_login(force=True)
                continue
            break

        raw_conf = (conf_res.get("raw") or "")[:200]
        if conf_res["code"] in (400, 413, 415, 422):
            return "reject", f"Confirm HTTP {conf_res['code']}: {raw_conf}"
        if conf_res["code"] not in (200, 201, 204):
            return "retry", f"Confirm HTTP {conf_res['code']}: {raw_conf}"

        post_payload = {
            "dot_type": "dot",
            "content": caption,
            "media_ids": [media_id],
            "reply_permission": "everyone",
        }

        for attempt in range(3):
            while True:
                post_res = self.call_api("/dots/", "POST", post_payload)
                if is_throttled_response(post_res):
                    wait_sec = extract_throttle_seconds(post_res)
                    if wait_sec > 360:
                        return "throttled", f"Throttle {wait_sec}s in publish"
                    time.sleep(wait_sec)
                    continue
                if post_res["code"] == 401:
                    self.ensure_login(force=True)
                    continue
                break

            if post_res["code"] in (200, 201):
                post_id = (post_res.get("data") or {}).get("id") or "-"
                log_out(f"[OK] پست ویدیویی منتشر شد! (Post ID: {post_id})")
                return "ok", str(post_id)

            raw_post = (post_res.get("raw") or "")[:200]
            if post_res["code"] == 400 and any(k in raw_post.lower() for k in ("process", "ready", "pending")) and attempt < 2:
                time.sleep(6)
                continue
            if post_res["code"] in (400, 422):
                return "reject", f"Post HTTP {post_res['code']}: {raw_post}"
            return "retry", f"Post HTTP {post_res['code']}: {raw_post}"

        return "retry", "Max attempts reached"


# ======================= ۲. بررسی آخرین شورت + آرشیو قدیمی‌تر یوتیوب =======================

def _fetch_flat_shorts(shorts_url: str, limit: int | None, yt_cookie_file: Path | None) -> list:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "extract_flat": True,
        "ignoreerrors": True,
    }
    if limit and limit > 0:
        opts["playlistend"] = limit
    if yt_cookie_file and yt_cookie_file.exists():
        opts["cookiefile"] = str(yt_cookie_file)

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(shorts_url, download=False)

    items = []
    for entry in (info or {}).get("entries") or []:
        if not isinstance(entry, dict):
            continue
        vid = str(entry.get("id") or "").strip()
        if not vid:
            continue
        items.append({
            "id": vid,
            "post_key": f"yt:{vid}",
            "title": str(entry.get("title") or "").strip(),
            "duration": entry.get("duration"),
            "url": f"https://www.youtube.com/shorts/{vid}",
        })
    return items


def collect_short_candidates(
    channel: str,
    max_needed: int,
    recent_limit: int,
    archive_limit: int,
    sent_urls: set,
    yt_cookie_file: Path | None,
) -> list:
    shorts_url = build_shorts_url(channel)
    log_out(f"[YT] بررسی آخرین شورت‌های کانال {shorts_url} ...")

    try:
        recent_items = _fetch_flat_shorts(shorts_url, recent_limit, yt_cookie_file)
    except Exception as e:
        log_out(f"[ERR] خطا در خواندن لیست شورت‌های {shorts_url}: {e}")
        return []

    if not recent_items:
        log_out(f"[WARN] هیچ شورتی از {shorts_url} پیدا نشد.")
        return []

    candidates = []
    seen_ids = set()

    latest_item = recent_items[0]
    if latest_item["post_key"] not in sent_urls:
        log_out(f"[YT] آخرین ویدیوی کانال جدید است: {latest_item['id']} | {latest_item['title'][:55]}")
    else:
        log_out("[YT] آخرین ویدیوی کانال قبلاً ارسال شده است؛ بررسی بقیه جدیدها و آرشیو قدیمی‌تر...")

    for item in recent_items:
        if item["post_key"] not in sent_urls and item["id"] not in seen_ids:
            seen_ids.add(item["id"])
            item["source_tier"] = "جدید"
            candidates.append(item)

    if len(candidates) < max_needed:
        limit_label = "کل کانال" if archive_limit <= 0 else f"{archive_limit} شورت"
        log_out(
            f"[YT] تعداد ویدیوهای جدید ({len(candidates)}) کمتر از نیاز ({max_needed}) است؛ "
            f"جستجو در آرشیو قدیمی‌تر ({limit_label})..."
        )
        try:
            archive_items = _fetch_flat_shorts(
                shorts_url,
                archive_limit if archive_limit > 0 else None,
                yt_cookie_file,
            )
            older_added = 0
            for item in archive_items:
                if item["post_key"] not in sent_urls and item["id"] not in seen_ids:
                    seen_ids.add(item["id"])
                    item["source_tier"] = "قدیمی‌تر"
                    candidates.append(item)
                    older_added += 1
            log_out(f"[YT] تعداد {older_added} ویدیوی ارسال‌نشده از آرشیو قدیمی‌تر پیدا شد.")
        except Exception as e:
            log_out(f"[WARN] خطا در خواندن آرشیو قدیمی‌تر {shorts_url}: {e}")

    return candidates


def download_single_short(
    item: dict,
    save_dir: Path,
    max_video_mb: int,
    max_duration_sec: int,
    yt_cookie_file: Path | None,
) -> tuple:
    """خروجی: (filepath_or_None, full_title, reason)"""
    vid = item["id"]

    # بررسی سریع مدت‌زمان اگر در لیست اولیه موجود بود
    flat_dur = item.get("duration")
    if flat_dur is not None and max_duration_sec > 0 and float(flat_dur) > max_duration_sec:
        log_out(f"[SKIP] ویدیوی {vid} طولانی است ({int(float(flat_dur))}s > {max_duration_sec}s)؛ رد شد.")
        return None, item["title"], "too_long"

    skipped_info = {"too_long": False, "duration": None}

    def duration_filter(info_dict, *args, **kwargs):
        dur = info_dict.get("duration")
        if dur is not None and max_duration_sec > 0 and float(dur) > max_duration_sec:
            skipped_info["too_long"] = True
            skipped_info["duration"] = int(float(dur))
            return f"duration {int(float(dur))}s exceeds {max_duration_sec}s"
        return None

    dl_opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "format": "bv*[vcodec^=avc1][height<=1080]+ba[acodec^=mp4a]/b[ext=mp4]/bv*+ba/b",
        "merge_output_format": "mp4",
        "outtmpl": str(save_dir / f"yt_{vid}.%(ext)s"),
        "max_filesize": max_video_mb * 1024 * 1024,
        "match_filter": duration_filter,
    }
    if yt_cookie_file and yt_cookie_file.exists():
        dl_opts["cookiefile"] = str(yt_cookie_file)

    try:
        with yt_dlp.YoutubeDL(dl_opts) as ydl:
            vinfo = ydl.extract_info(item["url"], download=True)

        if skipped_info["too_long"]:
            log_out(f"[SKIP] ویدیوی {vid} طولانی است ({skipped_info['duration']}s > {max_duration_sec}s)؛ بدون دانلود رد شد.")
            return None, item["title"], "too_long"

        full_title = str((vinfo or {}).get("title") or "").strip() or item["title"]

        fpath = None
        if isinstance(vinfo, dict):
            req_dls = vinfo.get("requested_downloads") or []
            if req_dls and isinstance(req_dls[0], dict):
                cand = req_dls[0].get("filepath")
                if cand and os.path.exists(cand):
                    fpath = Path(cand)

        if not fpath:
            for p in save_dir.glob(f"yt_{vid}.*"):
                if p.suffix.lower() not in (".part", ".ytdl"):
                    fpath = p
                    break

        if not fpath or not fpath.exists():
            log_out(f"[WARN] فایل ویدیو برای {vid} ساخته نشد (احتمالاً حجم بالای {max_video_mb}MB).")
            return None, full_title, "no_file"

        if fpath.stat().st_size < 10000:
            fpath.unlink(missing_ok=True)
            return None, full_title, "too_small"

        return fpath, full_title, "ok"
    except Exception as dl_err:
        log_out(f"[WARN] خطا در دانلود شورت {vid}: {dl_err}")
        for p in save_dir.glob(f"yt_{vid}.*"):
            p.unlink(missing_ok=True)
        return None, item["title"], "error"


# ======================= ۳. اجرای اصلی =======================

def append_unique(lst: list, value: str, max_len: int = 5000) -> list:
    if value and value not in lst:
        lst.append(value)
    return lst[-max_len:]


def main() -> None:
    cfg = load_json(CONFIG_FILE, {})
    history = load_json(HISTORY_FILE, {"hashes": [], "urls": []})
    hashes_list = list(history.get("hashes", []))
    urls_list = list(history.get("urls", []))
    sent_hashes = set(hashes_list)
    sent_urls = set(urls_list)

    mydot_user = os.environ.get("MYDOT_USER", "").strip()
    mydot_pass = os.environ.get("MYDOT_PASS", "").strip()
    if not mydot_user or not mydot_pass:
        log_out("[ERR] MYDOT_USER و MYDOT_PASS در GitHub Secrets تنظیم نشده‌اند!")
        sys.exit(1)

    override_page = os.environ.get("OVERRIDE_PAGE", "").strip()
    raw_channels = [override_page] if override_page else list(cfg.get("youtube_channels", ["@KhandeBazi"]))
    channels = [c.strip() for c in raw_channels if c and c.strip()]
    if not channels:
        log_out("[ERR] هیچ کانال یوتیوبی در config.json تعریف نشده است.")
        sys.exit(1)

    max_per_run = int(os.environ.get("OVERRIDE_MAX_VIDEOS") or cfg.get("max_videos_per_run", 5))
    recent_limit = int(cfg.get("recent_check_limit", 10))
    archive_limit = int(cfg.get("archive_fetch_limit", 500))
    max_video_mb = int(cfg.get("max_video_mb", 50))
    max_duration_sec = int(cfg.get("max_duration_sec", 138))
    min_delay = float(cfg.get("min_post_delay", 40))
    max_delay = float(cfg.get("max_post_delay", 75))
    remove_terms = cfg.get("remove_terms", ["#shorts", "#short", "@KhandeBazi"])
    hashtags = cfg.get("hashtags", "#کمدی\nحمایت از دوستان:\n#۳۶۰ #عروسی")

    mydot = MyDotSession(mydot_user, mydot_pass, COOKIE_FILE)
    if not mydot.ensure_login():
        sys.exit(1)

    total_published = 0
    raw_yt_cookies = (
        os.environ.get("YT_COOKIES_TXT", "").strip()
        or os.environ.get("YT_COOKIES", "").strip()
    )

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        yt_cookie_file = prepare_yt_cookies(raw_yt_cookies, tmp_dir / "yt_cookies.txt")
        if not yt_cookie_file:
            log_out("[INFO] کوکی یوتیوب تنظیم نشده است؛ تلاش بدون کوکی...")

        for ch in channels:
            if total_published >= max_per_run:
                break
            needed = max_per_run - total_published
            ch_dir = tmp_dir / clean_channel_label(ch)
            ch_dir.mkdir(exist_ok=True)

            candidates = collect_short_candidates(
                ch, needed, recent_limit, archive_limit, sent_urls, yt_cookie_file
            )
            if not candidates:
                log_out(f"[INFO] همه شورت‌های بررسی‌شده در {ch} قبلاً ارسال شده‌اند.")
                continue

            for item in candidates:
                if total_published >= max_per_run:
                    break

                vid = item["id"]
                post_key = item["post_key"]
                tier = item.get("source_tier", "جدید")
                log_out(f"[DL] بررسی و دانلود شورت ({tier}): {vid} | {item['title'][:55]}")

                video_path, full_title, dl_reason = download_single_short(
                    item, ch_dir, max_video_mb, max_duration_sec, yt_cookie_file
                )
                if not video_path:
                    if dl_reason == "too_long":
                        urls_list = append_unique(urls_list, post_key)
                        sent_urls.add(post_key)
                        save_json(HISTORY_FILE, {"hashes": hashes_list, "urls": urls_list})
                    continue

                vhash = file_sha256(video_path)
                if vhash in sent_hashes:
                    log_out(f"[SKIP] ویدیوی {vid} تکراری (هش یکسان) است و رد شد.")
                    urls_list = append_unique(urls_list, post_key)
                    sent_urls.add(post_key)
                    save_json(HISTORY_FILE, {"hashes": hashes_list, "urls": urls_list})
                    video_path.unlink(missing_ok=True)
                    continue

                final_caption = build_clean_caption(full_title, remove_terms, hashtags)
                status, detail = mydot.upload_and_publish_video(video_path, final_caption)

                if status == "ok":
                    total_published += 1
                    hashes_list = append_unique(hashes_list, vhash)
                    urls_list = append_unique(urls_list, post_key)
                    sent_hashes.add(vhash)
                    sent_urls.add(post_key)
                    save_json(HISTORY_FILE, {"hashes": hashes_list, "urls": urls_list})
                    video_path.unlink(missing_ok=True)

                    if total_published < max_per_run:
                        delay = round(random.uniform(min_delay, max_delay), 1)
                        log_out(f"[WAIT] مکث طبیعی تا پست بعدی: {delay} ثانیه...")
                        time.sleep(delay)

                elif status == "reject":
                    log_out(f"[REJECT] ویدیو رد شد: {detail}")
                    hashes_list = append_unique(hashes_list, vhash)
                    urls_list = append_unique(urls_list, post_key)
                    sent_hashes.add(vhash)
                    sent_urls.add(post_key)
                    save_json(HISTORY_FILE, {"hashes": hashes_list, "urls": urls_list})
                    video_path.unlink(missing_ok=True)

                elif status == "throttled":
                    log_out(f"[LIMIT] محدودیت طولانی مای‌دات ({detail})؛ توقف این نوبت.")
                    save_json(HISTORY_FILE, {"hashes": hashes_list, "urls": urls_list})
                    video_path.unlink(missing_ok=True)
                    return

                else:
                    log_out(f"[WARN] خطای موقت در آپلود ({detail})؛ رفتن به ویدیوی بعدی.")
                    video_path.unlink(missing_ok=True)

    log_out(f"[DONE] پایان نوبت | تعداد شورت‌های منتشرشده در مای‌دات: {total_published}")


if __name__ == "__main__":
    main()
