# viewer.py
# 2026-12-23  Jonghyun Park w/ Claude  - 신규: 페이지 캡처를 브라우저에서 날짜별, 폴더별로 비교해 보는 뷰어
#
# 캡처 폴더의 run_web.bat 이 이 파일을 실행한다. 추가 설치 없이 Python 3.9 이상이면 된다.
# 캡처 파일은 읽기만 한다 (지우기, 고치기, 옮기기 없음).
import argparse
import ctypes
import datetime as dt
import json
import os
import re
import sys
import threading
import time
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
import zipfile
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

# ════ 사용자가 바꿀 수 있는 부분 ════
PORT = 8511                 # 이미 쓰는 중이면 다음 번호를 찾는다
PORT_TRIES = 10
OPEN_BROWSER = True
KEEP_DOWNLOADED = 60        # 뷰어가 내려받은 온라인 전용 파일을 PC 에 남겨 두는 최대 개수 (넘으면 오래된 것부터 온라인 전용으로)
DOWNLOAD_TRIES = 3          # 온라인 전용 파일을 못 받았을 때 시도 횟수
REPORT_NAME = "_daily_report.xlsx"   # 캠페인 폴더 안의 일일 리포트
CN_DOMAIN_SUFFIX = (".com.cn", ".cn")   # 이 도메인은 sitecode 를 CN 으로 본다

# ════ 내부 사용 ════
HERE = Path(__file__).resolve().parent
APP_ID = "page-capture-viewer"
IMAGE_EXTS = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}
NAME_RE = re.compile(r"^(.+?)_(PC|MO)_(.+)_(\d{6}|\d{4})\.(?:jpe?g|png)$", re.I)
FOLDER_YM_RE = re.compile(r"^(\d{2})(\d{2})(?!\d)")
XL = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
ATTR_OFFLINE, ATTR_PINNED, ATTR_UNPINNED, ATTR_RECALL = 0x1000, 0x80000, 0x100000, 0x400000
STATE_FILE = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "page_capture_viewer" / "downloaded.json"

ROOT = HERE.parent


# ─── 날짜 ───
def to_date(text, folder_ym, mtime):
    """파일명의 MMDD 또는 YYMMDD → 'YYYYMMDD'. MMDD 는 폴더명 앞 YYMM, 없으면 파일 수정일로 연도를 정한다."""
    try:
        if len(text) == 6:
            return dt.date(2000 + int(text[:2]), int(text[2:4]), int(text[4:])).strftime("%Y%m%d")
        mm, dd = int(text[:2]), int(text[2:])
        base = dt.date(folder_ym[0], folder_ym[1], 15) if folder_ym else dt.date.fromtimestamp(mtime)
        cands = []
        for y in (base.year - 1, base.year, base.year + 1):
            try:
                cands.append(dt.date(y, mm, dd))
            except ValueError:
                pass
        return min(cands, key=lambda d: abs((d - base).days)).strftime("%Y%m%d")
    except (ValueError, OSError):
        return None


def folder_ym(name):
    m = FOLDER_YM_RE.match(name)
    if m and 1 <= int(m.group(2)) <= 12:
        return 2000 + int(m.group(1)), int(m.group(2))
    return None


# ─── 일일 리포트 (xlsx 를 표준 라이브러리로만 읽는다) ───
def col_index(ref):
    n = 0
    for ch in ref:
        if not ch.isalpha():
            break
        n = n * 26 + ord(ch.upper()) - 64
    return n - 1


def read_sheet(path):
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        shared = []
        if "xl/sharedStrings.xml" in names:
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")).iter(XL + "si"):
                shared.append("".join(t.text or "" for t in si.iter(XL + "t")))
        sheet = sorted(n for n in names if n.startswith("xl/worksheets/sheet"))[0]
        for row in ET.fromstring(z.read(sheet)).iter(XL + "row"):
            out = {}
            for c in row.iter(XL + "c"):
                kind = c.get("t")
                if kind == "inlineStr":
                    v = "".join(t.text or "" for t in c.iter(XL + "t"))
                else:
                    e = c.find(XL + "v")
                    v = e.text if e is not None else None
                    if kind == "s" and v is not None:
                        v = shared[int(v)]
                if v not in (None, ""):
                    out[col_index(c.get("r", "A"))] = v
            yield out


def norm_key(site, page):
    return re.sub(r"[^0-9a-z]+", "", f"{site}|{page}".lower().replace("|", "zzz"))


def url_key(url):
    """캡처 코드의 파일명 규칙과 같은 방식으로 URL → (site, page) 비교용 키."""
    p = urlparse(url)
    parts = [x for x in p.path.split("/") if x]
    if (p.hostname or "").endswith(CN_DOMAIN_SUFFIX):
        site, rest = "CN", parts
    else:
        site, rest = (parts[0].upper() if parts else "GLOBAL"), parts[1:]
    page = "_".join(rest) or "page"
    if p.fragment:
        page += "_" + p.fragment
    page += "_page"
    if p.query:
        page += "_" + p.query.replace("=", "-").replace("&", "_")
    return norm_key(site, page)


def read_report(folder, ym):
    """{페이지 키: {'url':…, 'st': {날짜: [PC 결과, MO 결과, 이슈]}}}"""
    path = ROOT / folder / REPORT_NAME
    if not path.is_file():
        return {}
    try:
        mtime = path.stat().st_mtime
        rows = read_sheet(path)
        head = next(rows)
        next(rows, None)
        blocks = [(i, to_date(re.sub(r"\D", "", str(v)).zfill(4), ym, mtime)) for i, v in sorted(head.items()) if i]
        out = {}
        for r in rows:
            url = r.get(0)
            if not url or not str(url).startswith("http"):
                continue
            st = {}
            for i, d in blocks:
                v = [r.get(i), r.get(i + 1), r.get(i + 2)]
                if d and any(v):
                    st[d] = v
            out[url_key(url)] = {"url": url, "st": st}
        return out
    except Exception as e:
        print(f"[알림] 리포트를 읽지 못해 상태 표시 없이 보여줍니다: {folder} ({type(e).__name__}: {e})")
        return {}


# ─── 목록 ───
def list_folders():
    out = []
    for e in os.scandir(ROOT):
        if e.is_dir() and not e.name.startswith(("_", ".")):
            out.append(e.name)
    return sorted(out, reverse=True)


_index_cache = {}
_index_lock = threading.Lock()


def build_index(folder):
    ym = folder_ym(folder)
    pages, dates = {}, set()

    def walk(d, depth):
        with os.scandir(d) as it:
            for e in it:
                if e.is_dir(follow_symlinks=False):
                    if depth < 3:
                        walk(e.path, depth + 1)
                    continue
                m = NAME_RE.match(e.name)
                if not m:
                    continue
                st = e.stat()
                day = to_date(m.group(4), ym, st.st_mtime)
                if not day:
                    continue
                site, dev, page = m.group(1).upper(), m.group(2).lower(), m.group(3)
                p = pages.setdefault((site, page), {"site": site, "page": page, "pc": {}, "mo": {}})
                rel = os.path.relpath(e.path, ROOT).replace("\\", "/")
                online = 1 if getattr(st, "st_file_attributes", 0) & (ATTR_OFFLINE | ATTR_RECALL) else 0
                p[dev][day] = [rel, online, f"{st.st_size:x}{int(st.st_mtime):x}"]
                dates.add(day)

    walk(ROOT / folder, 0)
    rep = read_report(folder, ym)
    for (site, page), p in pages.items():
        r = rep.get(norm_key(site, page))
        p["url"] = r["url"] if r else ""
        p["st"] = r["st"] if r else {}
        dates.update(d for d in p["st"] if any(p["st"][d][:2]))
    items = sorted(pages.values(), key=lambda p: (p["site"], -(len(p["pc"]) + len(p["mo"])), p["page"]))
    return {"folder": folder, "dates": sorted(dates), "pages": items}


def get_index(folder, refresh=False):
    with _index_lock:
        if refresh or folder not in _index_cache:
            _index_cache[folder] = json.dumps(build_index(folder), ensure_ascii=False).encode("utf-8")
        return _index_cache[folder]


# ─── 온라인 전용(OneDrive) 파일 ───
# 온라인 전용 파일은 읽는 순간 내려받아진다. 뷰어가 내려받게 만든 것만 기억했다가 온라인 전용으로 되돌린다.
_dl = OrderedDict()
_dl_lock = threading.Lock()


def attrs_of(path):
    return getattr(os.stat(path), "st_file_attributes", 0)


def make_online_only(path):
    if os.name != "nt":
        return
    try:
        a = attrs_of(path)
        ctypes.windll.kernel32.SetFileAttributesW(str(path), (a & 0x7FFF & ~ATTR_OFFLINE & ~ATTR_PINNED) | ATTR_UNPINNED)
    except OSError:
        pass


def save_downloaded():
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(list(_dl), ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def remember_downloaded(path):
    drop = []
    with _dl_lock:
        _dl[path] = 1
        _dl.move_to_end(path)
        while len(_dl) > KEEP_DOWNLOADED:
            drop.append(_dl.popitem(last=False)[0])
        save_downloaded()
    for p in drop:
        make_online_only(p)


def release_all():
    with _dl_lock:
        paths = list(_dl)
        _dl.clear()
        for p in paths:
            make_online_only(p)
        save_downloaded()
    return len(paths)


def release_leftover():
    """지난번에 창을 그냥 닫아 되돌리지 못한 파일을 정리한다."""
    try:
        for p in json.loads(STATE_FILE.read_text(encoding="utf-8")):
            if Path(p).is_file():
                make_online_only(p)
        STATE_FILE.unlink()
    except (OSError, ValueError):
        pass


# ─── 서버 ───
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def send(self, code, body, ctype, cache="no-store"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, obj, code=200):
        self.send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def do_GET(self):
        # 이 PC 의 브라우저가 localhost 로 연 요청만 받는다
        if (self.headers.get("Host") or "").split(":")[0] not in ("localhost", "127.0.0.1"):
            return self.send(403, b"forbidden", "text/plain")
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if u.path == "/":
                return self.send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
            if u.path == "/api/ping":
                return self.send_json({"app": APP_ID, "root": str(ROOT)})
            if u.path == "/api/folders":
                return self.send_json({"root": ROOT.name, "folders": list_folders()})
            if u.path == "/api/index":
                f = q.get("folder", "")
                if f not in list_folders():
                    return self.send_json({"error": "폴더를 찾지 못했습니다"}, 404)
                return self.send(200, get_index(f, q.get("refresh") == "1"), "application/json; charset=utf-8")
            if u.path.startswith("/img/"):
                return self.image(unquote(u.path[5:]))
            return self.send(404, b"not found", "text/plain")
        except (BrokenPipeError, ConnectionError):
            pass
        except Exception as e:
            print(f"[오류] {u.path}: {type(e).__name__}: {e}")
            try:
                self.send_json({"error": f"{type(e).__name__}"}, 500)
            except OSError:
                pass

    def image(self, rel):
        path = (ROOT / rel).resolve()
        ctype = IMAGE_EXTS.get(path.suffix.lower())
        if not ctype or ROOT.resolve() not in path.parents or not path.is_file():
            return self.send(404, b"not found", "text/plain")
        online = attrs_of(path) & (ATTR_OFFLINE | ATTR_RECALL)
        # 온라인 전용 파일은 읽는 순간 OneDrive 가 내려받는다. 일시적인 실패는 잠시 뒤 다시 읽는다
        for n in range(DOWNLOAD_TRIES):
            try:
                body = path.read_bytes()
                break
            except OSError as e:
                print(f"[알림] 내려받기 실패 {n + 1}/{DOWNLOAD_TRIES}: {path.name} ({e})")
                if n + 1 == DOWNLOAD_TRIES:
                    return self.send(503, b"download failed", "text/plain")
                time.sleep(2)
        if online:
            remember_downloaded(str(path))
        self.send(200, body, ctype, "private, max-age=604800, immutable")


def running_viewer(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=1) as r:
            d = json.load(r)
            return d.get("app") == APP_ID and d.get("root") == str(ROOT)
    except Exception:
        return False


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False   # 윈도우에서 같은 포트를 둘이 잡는 것 방지

    def handle_error(self, request, client_address):
        # 브라우저가 창을 닫거나 다음 화면으로 넘어가며 끊은 연결은 오류로 찍지 않는다
        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(request, client_address)


def main():
    global ROOT
    ap = argparse.ArgumentParser(description="페이지 캡처 뷰어")
    ap.add_argument("--root", help="캡처 폴더 (안 쓰면 이 파일이 든 폴더의 상위)")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()
    ROOT = Path(a.root).resolve() if a.root else HERE.parent
    if not ROOT.is_dir():
        sys.exit(f"[오류] 캡처 폴더가 없습니다: {ROOT}")
    show = OPEN_BROWSER and not a.no_browser
    srv = None
    for port in range(a.port, a.port + PORT_TRIES):
        if running_viewer(port):
            print(f"이미 켜져 있습니다: http://localhost:{port}")
            if show:
                webbrowser.open(f"http://localhost:{port}")
            return
        try:
            srv = Server(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    if srv is None:
        sys.exit("[오류] 쓸 수 있는 포트가 없습니다.")
    release_leftover()
    url = f"http://localhost:{port}"
    print(f"페이지 캡처 뷰어: {url}\n캡처 폴더: {ROOT}\n끄려면 이 창에서 Ctrl+C 를 누르거나 창을 닫으세요.")
    if show:
        threading.Timer(0.5, webbrowser.open, (url,)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    n = release_all()
    print(f"종료했습니다. 온라인 전용으로 되돌린 파일 {n}개")


if __name__ == "__main__":
    main()
