# viewer.py
# 2026-12-31  Jonghyun Park w/ Claude  - 요소 보기: an-la 가 아닌 태깅(중국 행사 링크, data-an-la, data-omni 종류별)도 콜값 표시
# 2026-12-24  Jonghyun Park w/ Claude  - 목록을 읽은 뒤 폴더 정리로 옮겨진 캡처도 같은 이름으로 찾아서 염
#
# 캡처 폴더의 run_web.bat 이 이 파일을 실행한다. 추가 설치 없이 Python 3.9 이상이면 된다.
# 캡처 파일은 읽기만 한다 (지우기, 고치기, 옮기기 없음).
import argparse
import ctypes
import datetime as dt
import email
import hashlib
import html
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
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urljoin, urlparse

# ════ 사용자가 바꿀 수 있는 부분 ════
PORT = 8511                 # 이미 쓰는 중이면 다음 번호를 찾는다
PORT_TRIES = 10
OPEN_BROWSER = True
KEEP_DOWNLOADED = 60        # 뷰어가 내려받은 온라인 전용 파일을 PC 에 남겨 두는 최대 개수 (넘으면 오래된 것부터 온라인 전용으로)
DOWNLOAD_TRIES = 3          # 온라인 전용 파일을 못 받았을 때 시도 횟수
REPORT_NAME = "_daily_report.xlsx"   # 캠페인 폴더 안의 일일 리포트
NAMES_NAME = "_page_names.json"      # 캠페인 폴더 안의 URL 별 pagename (캡처 스크립트가 남긴다)
KEEP_PAGES = 4              # 메모리에 펼쳐 두는 MHTML 개수
LOAD_FONTS = True           # 요소 위치를 맞추려고 원본 사이트의 글꼴 파일을 받을지 (받은 글꼴은 PC 에 남겨 다시 받지 않음)
CN_DOMAIN_SUFFIX = (".com.cn", ".cn")   # 이 도메인은 sitecode 를 CN 으로 본다

# ════ 내부 사용 ════
HERE = Path(__file__).resolve().parent
APP_ID = "page-capture-viewer"
VERSION = "1.8"             # index.html 의 UI_V 와 같게 올린다 (다르면 화면에 다시 실행하라고 나옴)
IMAGE_EXTS = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}
NAME_RE = re.compile(r"^(.+?)_(PC|MO)_(.+)_(\d{6}|\d{4})\.(?:jpe?g|png)$", re.I)
FOLDER_YM_RE = re.compile(r"^(\d{2})(\d{2})(?!\d)")
XL = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
ATTR_OFFLINE, ATTR_PINNED, ATTR_UNPINNED, ATTR_RECALL = 0x1000, 0x80000, 0x100000, 0x400000
DATA_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "page_capture_viewer"
STATE_FILE = DATA_DIR / "downloaded.json"
MAX_POST = 8_000_000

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


def read_names(folder):
    """{페이지 키: {'name':…, 'src': 'page' 또는 'sheet'}}. 파일이 없으면 빈 값"""
    path = ROOT / folder / NAMES_NAME
    try:
        return {url_key(u): v for u, v in json.loads(path.read_text(encoding="utf-8")).items()} if path.is_file() else {}
    except (OSError, ValueError, AttributeError) as e:
        print(f"[알림] pagename 을 읽지 못함: {folder} ({type(e).__name__})")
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
    pages, dates, mhtml = {}, set(), {}

    def walk(d, depth):
        with os.scandir(d) as it:
            for e in it:
                if e.is_dir(follow_symlinks=False):
                    if depth < 3:
                        walk(e.path, depth + 1)
                    continue
                if e.name.lower().endswith(".mhtml"):
                    st = e.stat()
                    mhtml[e.path[:-6]] = 2 if getattr(st, "st_file_attributes", 0) & (ATTR_OFFLINE | ATTR_RECALL) else 1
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
    # 이미지 옆에 같은 이름의 MHTML 이 있으면 1(PC 에 있음) 또는 2(온라인 전용), 없으면 0
    for p in pages.values():
        for dev in ("pc", "mo"):
            for x in p[dev].values():
                x.append(mhtml.get(os.path.splitext(os.path.join(ROOT, x[0].replace("/", os.sep)))[0], 0))
    rep, names = read_report(folder, ym), read_names(folder)
    for (site, page), p in pages.items():
        r = rep.get(norm_key(site, page))
        p["url"] = r["url"] if r else ""
        p["st"] = r["st"] if r else {}
        n = names.get(norm_key(site, page)) or {}
        p["pn"], p["pns"] = n.get("name", ""), n.get("src", "")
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


def locate(rel, suffix=None):
    """목록의 상대 경로를 실제 파일로 바꾼다. 캡처 폴더 밖이거나 없으면 None.
    목록을 읽은 뒤 폴더 정리가 파일을 site 폴더로 옮겼을 수 있어, 제자리에 없으면 같은 캠페인 폴더에서 같은 이름을 찾는다."""
    try:
        root = ROOT.resolve()
        p = (root / rel).resolve()
        if root not in p.parents:
            return None
        if suffix:
            p = p.with_suffix(suffix)
        if p.is_file():
            return p
        parts = p.relative_to(root).parts
        if len(parts) < 2:
            return None
        top = root / parts[0]
        for d in [top] + [Path(e.path) for e in os.scandir(top) if e.is_dir()]:
            if (d / p.name).is_file():
                return d / p.name
    except (OSError, ValueError):
        pass
    return None


def read_file(path):
    """파일을 읽는다. 온라인 전용이면 읽는 순간 OneDrive 가 내려받는다. 일시적인 실패는 잠시 뒤 다시 읽는다."""
    online = attrs_of(path) & (ATTR_OFFLINE | ATTR_RECALL)
    for n in range(DOWNLOAD_TRIES):
        try:
            body = path.read_bytes()
            break
        except OSError as e:
            print(f"[알림] 내려받기 실패 {n + 1}/{DOWNLOAD_TRIES}: {path.name} ({e})")
            if n + 1 == DOWNLOAD_TRIES:
                raise
            time.sleep(2)
    if online:
        remember_downloaded(str(path))
    return body


# ─── MHTML ───
# 캡처와 같이 저장된 MHTML 을 브라우저의 보이지 않는 틀에 그려서 요소 위치와 태깅 속성을 읽는다.
# 스크립트는 실행하지 않고, 글꼴 말고는 바깥 주소로 나가지 않는다 (PAGE_CSP).
PAGE_CSP = "default-src 'self' data: 'unsafe-inline'; script-src 'none'; frame-src 'none'; form-action 'none'"
_pages = OrderedDict()
_pages_lock = threading.Lock()


IMG_NAME = re.compile(r"/([^/?\s,]+\.(?:jpe?g|png|webp|gif|avif|svg|mp4))", re.I)
_content_lock = threading.Lock()
SIG_V = "1"                 # 내용 추출 기준을 바꾸면 올린다 (저장된 결과를 버림)


class Content(HTMLParser):
    """페이지에 든 글자, 링크, 이미지 파일명. 화면에 떴는지와 상관없이 html 에 있으면 모은다 (캡처 때 로딩이 덜 돼도 같게 나온다)."""
    SKIP = {"script", "style", "noscript", "template", "svg", "header", "footer"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.t, self.l, self.i, self.skip = set(), set(), set(), 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        if self.skip:
            return
        a = dict(attrs)
        if tag == "a" and a.get("href"):
            self.l.add(re.sub(r"[0-9a-f]{16,}", "", re.sub(r"^https?://[^/]+", "", a["href"]).split("?")[0]))
        for k in ("an-la", "data-omni"):
            if a.get(k):
                self.l.add(k + ":" + a[k])
        if tag in ("img", "source", "video"):
            for k, v in attrs:
                if "src" in k or k == "poster":
                    self.i.update(IMG_NAME.findall(v or ""))

    def handle_startendtag(self, tag, attrs):
        if tag not in self.SKIP:
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1

    def handle_data(self, d):
        d = re.sub(r"\s+", " ", d).strip()
        # 후기 수처럼 숫자만 있는 글자는 매일 바뀌어 뺀다. 통화 기호가 붙은 가격은 남는다
        if not self.skip and len(d) > 1 and not re.fullmatch(r"[\d.,()/\s★:%+-]+", d):
            self.t.add(d)


def content_of(path):
    with _content_lock:         # 막대와 색 표시가 같은 날짜를 동시에 물어도 한 번만 읽는다
        return _content_of(path)


def _content_of(path):
    st = path.stat()
    f = DATA_DIR / "content" / (hashlib.sha1(f"{path}|{st.st_size}|{int(st.st_mtime)}|{SIG_V}".encode("utf-8")).hexdigest() + ".json")
    if f.is_file():
        return json.loads(f.read_text(encoding="utf-8"))
    main = next(x for x in email.message_from_bytes(read_file(path)).walk() if x.get_content_type() == "text/html")
    c = Content()
    c.feed(main.get_payload(decode=True).decode("utf-8", "replace"))
    d = {k: sorted(getattr(c, k)) for k in "tli"}
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        tmp.replace(f)
    except OSError as e:
        print(f"[알림] 읽은 내용을 저장하지 못함 (다음에 다시 읽음): {e}")
    return d


def change_of(a, b):
    """두 페이지의 내용 차이. s = 달라진 항목 수 / 전체 항목 수"""
    out, diff, every = {}, 0, 0
    for k in "tli":
        x, y = set(a[k]), set(b[k])
        out[k] = [len(x - y), len(y - x)]
        diff += len(x ^ y)
        every += len(x | y)
    out["s"] = round(diff / max(1, every), 4)
    return out


def parse_mhtml(raw, key):
    parts, loc, base = [], {}, {}
    for x in email.message_from_bytes(raw).walk():
        if x.is_multipart():
            continue
        i = len(parts)
        parts.append([x.get_content_type(), x.get_payload(decode=True) or b""])
        u = (x["Content-Location"] or "").strip()
        if u:
            loc.setdefault(u, i)
            base[i] = u
        if x["Content-ID"]:
            loc.setdefault("cid:" + x["Content-ID"].strip("<> "), i)
    main = next(i for i, p in enumerate(parts) if p[0] == "text/html")

    def rewrite(i):
        def link(u):
            v = html.unescape(u.strip())
            try:
                full = urljoin(base.get(i, ""), v)
            except ValueError:
                return None
            n = loc.get(v, loc.get(full))
            if n is None and LOAD_FONTS and re.search(r"\.woff2?(?:$|\?)", full) and full.startswith("https://"):
                n = loc[full] = len(parts)
                parts.append(["font/woff2", full])      # 글꼴은 MHTML 에 안 들어 있어 필요할 때 받는다
            return None if n is None else f"/part/{key}/{n}"

        def css(m):
            u = link(m[2])
            return f"url({m[1]}{u}{m[1]})" if u else m[0]

        def attr(m):
            u = link(m[2])
            return f'{m[1]}"{u}"' if u else m[0]

        def srcset(m):
            out = []
            for c in re.split(r",\s+", m[2].strip()):
                w = c.split()
                if w:
                    out.append(" ".join([link(w[0]) or w[0]] + w[1:]))
            return f'{m[1]}"{", ".join(out)}"'

        s = parts[i][1].decode("utf-8", "replace")
        s = re.sub(r"""url\((["']?|&quot;)([^)"']+?)\1\)""", css, s)
        if parts[i][0] == "text/html":
            # 주소를 바꾸기 전에 원래 이미지 파일명을 남겨 둔다 (화면에서 이미지가 바뀌었는지 볼 때 씀)
            s = re.sub(r"<(?:img|source|video)\s[^>]*>", lambda t: re.sub(r"\s", f' data-pcv="{html.escape(" ".join(dict.fromkeys(IMG_NAME.findall(t[0]))))}" ', t[0], count=1), s)
            # 링크(a) 의 주소는 화면에 보여줄 값이라 바꾸지 않는다
            s = re.sub(r"<(?!a\s)[a-zA-Z][^>]*>", lambda t: re.sub(r'(\s(?:src|href|poster)=)"([^"]*)"', attr, re.sub(r'(\ssrcset=)"([^"]*)"', srcset, t[0])), s)
            s = re.sub(r'\sloading="?lazy"?', "", s)
            s = s.replace("</head>", "<style>html::-webkit-scrollbar{display:none}*{animation:none!important;transition:none!important}</style></head>", 1)
        parts[i][1] = s.encode("utf-8")

    for i in range(len(parts)):
        if parts[i][0] in ("text/html", "text/css"):
            rewrite(i)
    return {"main": main, "parts": parts}


def get_page(path):
    st = path.stat()
    key = hashlib.sha1(f"{path}|{st.st_size}|{int(st.st_mtime)}".encode("utf-8")).hexdigest()[:16]
    with _pages_lock:
        if key in _pages:
            _pages.move_to_end(key)
            return key, _pages[key]
    page = parse_mhtml(read_file(path), key)
    with _pages_lock:
        _pages[key] = page
        while len(_pages) > KEEP_PAGES:
            _pages.popitem(last=False)
    return key, page


def load_font(url):
    f = DATA_DIR / "fonts" / hashlib.sha1(url.encode("utf-8")).hexdigest()
    if f.is_file():
        return f.read_bytes()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=8) as r:
            b = r.read()
    except (OSError, ValueError):
        return b""                      # 못 받으면 기본 글꼴로 그리고, 위치는 화면에서 보정한다
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b)
    return b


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
                return self.send_json({"app": APP_ID, "root": str(ROOT), "v": VERSION})
            if u.path == "/api/folders":
                return self.send_json({"root": ROOT.name, "folders": list_folders()})
            if u.path == "/api/index":
                f = q.get("folder", "")
                if f not in list_folders():
                    return self.send_json({"error": "폴더를 찾지 못했습니다"}, 404)
                return self.send(200, get_index(f, q.get("refresh") == "1"), "application/json; charset=utf-8")
            if u.path in ("/api/content", "/api/change"):
                fs = [self.mhtml_path(q.get(k, "")) for k in (("rel",) if u.path == "/api/content" else ("a", "b"))]
                if None in fs:
                    return self.send_json({"error": "MHTML 없음"}, 404)
                c = [content_of(f) for f in fs]
                return self.send_json(c[0] if len(c) == 1 else change_of(*c))
            if u.path == "/api/slots":
                f = HERE / "tag_slots.json"
                return self.send(200, f.read_bytes() if f.is_file() else b"{}", "application/json; charset=utf-8")
            if u.path == "/api/elements":
                f = self.element_file(q)
                if not f.is_file():
                    return self.send(204, b"", "application/json")
                return self.send(200, f.read_bytes(), "application/json; charset=utf-8")
            if u.path.startswith("/page/"):
                return self.page(unquote(u.path[6:]))
            if u.path.startswith("/part/"):
                return self.part(*u.path.split("/")[2:4])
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

    def do_POST(self):
        """화면에서 읽은 요소 목록을 PC 에 남긴다. 다음에는 MHTML 을 다시 받지 않아도 된다."""
        u = urlparse(self.path)
        host = self.headers.get("Host") or ""
        n = int(self.headers.get("Content-Length") or 0)
        if host.split(":")[0] not in ("localhost", "127.0.0.1") or self.headers.get("Origin") != f"http://{host}":
            self.close_connection = True
            return self.send(403, b"forbidden", "text/plain")
        if u.path != "/api/elements" or not 0 < n <= MAX_POST:
            self.close_connection = True
            return self.send(404, b"not found", "text/plain")
        body = self.rfile.read(n)
        try:
            json.loads(body)
            f = self.element_file({k: x[0] for k, x in parse_qs(u.query).items()})
            f.parent.mkdir(parents=True, exist_ok=True)
            tmp = f.with_suffix(f".{threading.get_ident()}.tmp")
            tmp.write_bytes(body)
            tmp.replace(f)
        except (OSError, ValueError) as e:
            print(f"[알림] 요소 목록 저장 실패: {e}")
            return self.send(400, b"bad request", "text/plain")
        self.send(204, b"", "application/json")

    @staticmethod
    def element_file(q):
        k = "|".join([str(ROOT), q.get("rel", ""), q.get("v", ""), q.get("x", "")])
        return DATA_DIR / "elements" / (hashlib.sha1(k.encode("utf-8")).hexdigest() + ".json")

    @staticmethod
    def mhtml_path(rel):
        """캡처 이미지와 같은 이름의 MHTML. 캡처 폴더 밖이거나 없으면 None"""
        return locate(rel, ".mhtml")

    def page(self, rel):
        path = self.mhtml_path(rel)
        if not path:
            return self.send(404, b"not found", "text/plain")
        try:
            key, page = get_page(path)
        except OSError:
            return self.send(503, b"download failed", "text/plain")
        self.send_part("text/html", page["parts"][page["main"]][1])

    def part(self, key, n):
        with _pages_lock:
            page = _pages.get(key)
        if not page or not n.isdigit() or int(n) >= len(page["parts"]):
            return self.send(404, b"not found", "text/plain")
        ctype, body = page["parts"][int(n)]
        self.send_part(ctype, load_font(body) if isinstance(body, str) else body)

    def send_part(self, ctype, body):
        self.send_response(200)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith("text/") else ""))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", PAGE_CSP)
        self.send_header("Cache-Control", "private, max-age=600")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def image(self, rel):
        path = locate(rel)
        ctype = path and IMAGE_EXTS.get(path.suffix.lower())
        if not ctype:
            return self.send(404, b"not found", "text/plain")
        try:
            body = read_file(path)
        except OSError:
            return self.send(503, b"download failed", "text/plain")
        self.send(200, body, ctype, "private, max-age=604800, immutable")


def running_viewer(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=1) as r:
            d = json.load(r)
            if d.get("app") != APP_ID or d.get("root") != str(ROOT):
                return False
            if d.get("v") != VERSION:      # 옛 버전 창이 남아 있으면 다음 번호로 새로 연다
                print(f"[알림] {port} 번에 옛 버전이 켜져 있습니다. 그 실행 창은 닫아도 됩니다.")
                return False
            return True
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
