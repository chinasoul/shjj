#!/usr/bin/env python3
"""上海交警违法视频举报 · 本地 Web 端。

启动：python3 app.py（Windows：python app.py）。首次运行会自动建 .venv 并安装依赖，
之后自动打开 http://127.0.0.1:8000
"""
import importlib
import calendar
import json
import logging
import logging.handlers
import mmap
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts"))

import bootstrap

if __name__ == "__main__":
    bootstrap.ensure()  # 缺依赖就建 .venv 装好再重启自己；必须在导入第三方库之前

from flask import Flask, abort, g, jsonify, request, send_file, send_from_directory

import shweb
from pick_address import (amap_candidates, convert, lmkj_post, nearby_address,
                          nearby_candidates, place, police_candidates, set_ak, set_amap_key)
from query_store import QueryStore
from shjj_report import (api, keygen, list_devices, pull_tgt, set_adb, upload_video,
                         history_list, history_stat, plate_violations, HISTORY_TABS,
                         get_captcha as shsmy_captcha, login as shsmy_login,
                         check_tgt as shsmy_check_tgt, refresh_device_profile,
                         set_anonymous_id)
from vision import (MissingOCR, MissingVCRT, crop_box, probe_vehicles,
                    read_plate_at, read_time, set_lpr_dir, warmup, _lpr_available)

ROOT = os.path.dirname(os.path.abspath(__file__))
UPLOADS = os.path.join(ROOT, "uploads")
CLIPS = os.path.join(ROOT, "clips")
PROXIES = os.path.join(ROOT, "proxies")  # 浏览器放不了的编码，转一份 H.264 预览
REPORTS = os.path.join(ROOT, "reports")  # 提交成功的片段和举报信息，不参与 24 小时清理
PARTS = os.path.join(ROOT, "parts")  # 页面选的原始视频副本：每个只传一次，删视频/提交成功/关页面时由页面删掉
for _d in (UPLOADS, CLIPS, PROXIES, REPORTS, PARTS):
    os.makedirs(_d, exist_ok=True)

QUERY_STORE = QueryStore(os.path.join(ROOT, "queries.db"),
                         os.path.join(ROOT, "queries.json"))  # 查询结果增量存档


def _app_history_key(r):
    if r.get("id"):
        return str(r["id"])
    return "|".join(str(r.get(k, "")) for k in ("hphm", "jbsj", "wfsj", "wfdd", "wfxw"))


def _plate_vio_key(plate):
    def key(r):
        if r.get("wfbh"):
            return plate + "|" + str(r["wfbh"])
        return plate + "|" + "|".join(str(r.get(k, "")) for k in ("wfsj", "wfms", "wfdz"))
    return key


def _day_arg(s):
    s = (s or "").strip()
    return s if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s) else ""


def _page_arg(v, default=1):
    try:
        return max(1, int(v))
    except (TypeError, ValueError):
        return default


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0


def _paginate(items, page, size):
    page = max(1, page)
    start = (page - 1) * size
    return items[start:start + size], len(items), page


def _offline_web_history(start, end):
    items = QUERY_STORE.load("web_history")
    if start:
        items = [r for r in items if str(r.get("time", ""))[:10] >= start]
    if end:
        items = [r for r in items if str(r.get("time", ""))[:10] <= end]
    items.sort(key=lambda r: str(r.get("reported") or r.get("time") or ""), reverse=True)
    return items


def _offline_app_history(tab, page, size):
    all_items = QUERY_STORE.load("app_history")
    counts = {t: sum(1 for r in all_items if r.get("tab") == t) for t in HISTORY_TABS}
    items = [r for r in all_items if r.get("tab") == tab]
    items.sort(key=lambda r: _num(r.get("jbsj")), reverse=True)
    page_items, total, page = _paginate(items, page, size)
    return {"videoResult": page_items, "count": len(all_items),
            "agreeCount": counts["已采纳"], "disagreeCount": counts["未采纳"],
            "pageNo": page, "pageNoTotal": max(1, (total + size - 1) // size)}


def _offline_plate_violations(plate, page):
    items = [r for r in QUERY_STORE.load("plate_violations") if r.get("plate") == plate]
    items.sort(key=lambda r: str(r.get("wfsj") or ""), reverse=True)
    page_items, total, page = _paginate(items, page, 10)
    return {"vios": page_items, "pageNo": page,
            "pagecount": max(1, (total + 9) // 10), "count": total, "hpzl": ""}

CONFIG_PATH = os.path.join(ROOT, "config.json")
DEFAULT_CONFIG = {"ffmpeg": "ffmpeg", "adb": "adb", "exiftool": "exiftool",
                  "baidu_ak": "", "amap_key": "", "lpr_dir": "", "onboarded": "",
                  "tgt": "", "tgt_source": "", "tgt_username": "", "anonymous_id": "",
                  "web_cookies": {},
                  "web_phone": "", "web_form": "", "web_info": {}, "web_history": {}}


def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            saved = json.load(f)
    except Exception:
        saved = {}
    return {**DEFAULT_CONFIG, **{k: v for k, v in saved.items() if k in DEFAULT_CONFIG}}


_CONFIG_LOCK = threading.Lock()


def save_config():
    # 保活线程和请求线程都会写；先写临时文件再原子替换，避免写一半崩溃/并发写坏 JSON
    with _CONFIG_LOCK:
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(dict(CONFIG), f, ensure_ascii=False, indent=2)
        os.chmod(tmp, 0o600)  # 里面有凭证，只给自己读
        os.replace(tmp, CONFIG_PATH)


CONFIG = load_config()
_TGT_LOCK = threading.Lock()  # 连点/多标签同时读 adb 会互相 force-stop、抢着写 config
set_adb(CONFIG["adb"])
if CONFIG["baidu_ak"]:
    set_ak(CONFIG["baidu_ak"])
set_amap_key(CONFIG["amap_key"])
if CONFIG["lpr_dir"]:
    set_lpr_dir(CONFIG["lpr_dir"])
if not CONFIG["anonymous_id"] and os.environ.get("SHJJ_TEST") != "1":  # 同一台电脑一直用同一个设备 ID，只有手动重置才换
    CONFIG["anonymous_id"] = os.urandom(8).hex()
    save_config()
set_anonymous_id(CONFIG["anonymous_id"])


def _persist_web_state():
    st = shweb.export_state()
    CONFIG["web_cookies"] = st["cookies"] if st else {}
    CONFIG["web_phone"] = st["phone"] if st else ""
    CONFIG["web_form"] = st["form_url"] if st else ""
    CONFIG["web_info"] = st["info"] if st else {}
    save_config()


def _persist_history():
    CONFIG["web_history"] = shweb.export_history()
    save_config()


shweb.set_persist(_persist_web_state)
shweb.set_history_persist(_persist_history)
if os.environ.get("SHJJ_TEST") != "1":  # 测试只 import 纯函数，不恢复登录态、不碰网络
    shweb.import_state({"cookies": CONFIG["web_cookies"], "phone": CONFIG["web_phone"],
                        "form_url": CONFIG["web_form"], "info": CONFIG["web_info"]})
    shweb.import_history(CONFIG["web_history"])

app = Flask(__name__, static_folder="static", static_url_path="/static")
app.config["MAX_CONTENT_LENGTH"] = 2 << 30  # 单次上传上限 2GB

# 日志里的 TGT、密码、手机号只留头尾，中间打 *，发日志排查时不泄露凭证
_SECRET_RE = re.compile(r"(?i)([?&](?:tgt|castgc|password|username)=)([^&\s]+)"
                        r"|TGT-[\w.\-]+|(?<!\d)1[3-9]\d{9}(?!\d)")


def mask_secrets(s):
    def m(x):
        key, v = (x.group(1), x.group(2)) if x.group(1) else ("", x.group())
        head, tail = (3, 4) if len(v) == 11 and v.isdigit() else (4, 4)
        return key + (v[:head] + "****" + v[-tail:] if len(v) > head + tail else "****")
    return _SECRET_RE.sub(m, s)


class _MaskFormatter(logging.Formatter):
    def format(self, record):
        return mask_secrets(super().format(record))  # 连异常堆栈一起脱敏


# 关键流程（网页登录/提交）单独写一份文件日志，方便排查；[web]/[app] 前缀直接分通道
_log_file = logging.handlers.RotatingFileHandler(
    os.path.join(ROOT, "log.log"), maxBytes=2 << 20, backupCount=2, encoding="utf-8")
_log_file.setFormatter(_MaskFormatter("%(asctime)s %(levelname)s [%(name)s] %(message)s"))
# 提交要等一分钟左右，进度同时打到终端
_log_term = logging.StreamHandler()
_log_term.setFormatter(_MaskFormatter("%(asctime)s [%(name)s] %(message)s", "%H:%M:%S"))
for _name in ("app", "web"):
    _lg = logging.getLogger(_name)
    _lg.addHandler(_log_file)
    _lg.addHandler(_log_term)
    _lg.setLevel(logging.INFO)
# app.logger 的名字是 __main__，不挂 handler 的话 app.logger.* 和未捕获异常都进不了 log.log
app.logger.addHandler(_log_file)
app.logger.addHandler(_log_term)
app.logger.setLevel(logging.INFO)
wlog = logging.getLogger("web")  # 网页通道的日志统一挂 web
alog = logging.getLogger("app")  # App 通道（TGT）的日志
_ka_lg = logging.getLogger("web.keepalive")  # 保活日志只写文件，不刷终端
_ka_lg.addHandler(_log_file)
_ka_lg.propagate = False
FILES = {}  # id -> path
PART_FILES = {}  # 分片 id -> path
PART_GPS = {}  # 分片 id -> GPS 轨迹，上传时读一次；拼接会丢掉记录仪的 gps atom
PART_GPS_DONE = set()  # 已经跑过完整 _video_gps（含 exiftool）的分片
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".3gp", ".avi", ".mkv", ".webm"}


def _rebuild_files():
    """重启后把上传/片段目录里已有的文件重新挂上，页面不用重新上传。"""
    for d in (UPLOADS, CLIPS):
        for n in os.listdir(d):
            stem, ext = os.path.splitext(n)
            if ext.lower() not in VIDEO_EXT:
                continue
            fid = stem.split("_")[0] if d == UPLOADS else stem
            p = os.path.join(d, n)
            if fid not in FILES or "_" not in stem:  # 拼接产物优先于分片
                FILES[fid] = p
    for n in os.listdir(PARTS):
        stem, ext = os.path.splitext(n)
        if ext.lower() in VIDEO_EXT:
            PART_FILES[stem] = os.path.join(PARTS, n)


@app.before_request
def local_only():
    if request.host.split(":")[0].lower() not in ("127.0.0.1", "localhost"):
        abort(403)  # 防 DNS rebinding
    if request.path.startswith("/api/") and request.headers.get("X-Requested-With") != "fetch":
        abort(403)  # 防跨站表单提交


@app.after_request
def nosniff(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    _log_api(resp)
    return resp


# 每次 /api 调用打一行「[web]/[app] 接口 状态」，一眼看出走的是网页还是 App
WEB_APIS = {"/api/wlogin/send", "/api/wlogin", "/api/wlogout", "/api/wroads",
            "/api/whistory", "/api/wsubmit"}
APP_APIS = {"/api/codes", "/api/submit", "/api/tgt", "/api/devices",
            "/api/tgt_check", "/api/tgt_captcha", "/api/tgt_login", "/api/reset_device_id",
            "/api/plate_violations"}


@app.before_request
def _api_timer():
    g.api_t0 = time.time()


@app.get("/api/stacks")
def stacks():
    """卡住时手动看一眼所有线程在哪：curl -H 'X-Requested-With: fetch' /api/stacks"""
    import sys
    out = []
    for tid, frame in sys._current_frames().items():
        out.append(f"--- thread {tid} ---\n" + "".join(traceback.format_stack(frame)))
    return jsonify({"ok": True, "stacks": "\n".join(out)})


def _log_api(resp):
    p = request.path
    if not p.startswith("/api/") or p == "/api/wstatus":  # wstatus 是 60 秒心跳，别刷
        return
    ch = "web" if p in WEB_APIS else "app" if p in APP_APIS else ""
    if not ch:
        return  # 剪辑/上传/识别等本机接口，两个通道共用，不标
    q = ("?" + request.query_string.decode()) if request.query_string else ""
    logging.getLogger(ch).info("%s%s -> %d（%.1fs）", p, q, resp.status_code,
                               time.time() - getattr(g, "api_t0", time.time()))


@app.errorhandler(413)
def too_large(e):
    return jsonify({"ok": False, "error": "上传文件超过 2GB"}), 413


@app.errorhandler(500)
def internal_error(e):
    orig = getattr(e, "original_exception", e)
    app.logger.error("internal error: %s", orig)
    return jsonify({"ok": False, "error": "程序内部错误：" + mask_secrets(str(orig))}), 500


def _ffmpeg_missing():
    return RuntimeError(f"找不到 ffmpeg：{CONFIG['ffmpeg']}，请在设置里检查路径")


def run_ffmpeg(args, timeout=600):
    try:
        return subprocess.run([CONFIG["ffmpeg"], "-y", *args], capture_output=True,
                              text=True, timeout=timeout)
    except FileNotFoundError:
        raise _ffmpeg_missing()


def _probe(path):
    """返回 (视频编码, 音频编码, 时长秒)；探测失败返回空串和 0。"""
    try:
        r = subprocess.run([CONFIG["ffmpeg"], "-hide_banner", "-i", path],
                           capture_output=True, text=True, timeout=30)
    except FileNotFoundError:
        raise _ffmpeg_missing()
    v = re.search(r"Video:\s*([a-zA-Z0-9_]+)", r.stderr)
    a = re.search(r"Audio:\s*([a-zA-Z0-9_]+)", r.stderr)
    d = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", r.stderr)
    dur = (int(d.group(1)) * 3600 + int(d.group(2)) * 60 + float(d.group(3))
           if d else 0.0)
    return (v.group(1).lower() if v else "",
            a.group(1).lower() if a else "", dur)


def _browser_ok(v, a, path):
    return (v == "h264" and os.path.splitext(path)[1].lower() in (".mp4", ".m4v")
            and a in ("", "aac", "mp3"))


def _iso6709_coord(s):
    sign = -1 if s[0] == "-" else 1
    num = s[1:]
    ip, _, fp = num.partition(".")
    deg = 3 if len(ip) % 2 else 2  # 纬度 2 位、经度 3 位
    rest = ip[deg:]
    if not rest:
        val = float(num)
    elif len(rest) == 2:
        val = int(ip[:deg]) + float(rest + ("." + fp if fp else "")) / 60
    else:
        val = (int(ip[:deg]) + int(rest[:2]) / 60
               + float(rest[2:] + ("." + fp if fp else "")) / 3600)
    return sign * val


def _iso6709(s):
    m = re.match(r"([+-]\d+(?:\.\d+)?)([+-]\d+(?:\.\d+)?)", s or "")
    return (_iso6709_coord(m.group(1)), _iso6709_coord(m.group(2))) if m else None


# 只能举报上海的违章：视频 GPS 不在这个框里就一定是读错了（解析的格式不对、或者是无效定位）。
# 上海市（含崇明、金山、南汇）大约北纬 30.67–31.88、东经 120.85–122.2，四周放宽一点；
# 框是矩形，会包进昆山、嘉兴的一部分，这只是用来挡掉读错的数据，不是辖区判断
SH_BOX = (30.6, 31.95, 120.8, 122.3)


def _in_sh(lat, lng):
    return SH_BOX[0] <= lat <= SH_BOX[1] and SH_BOX[2] <= lng <= SH_BOX[3]


def _freegps(path):
    """G600V2 记录仪的 freeGPS 块（大约每秒一个）。exiftool 认识二十来种 freeGPS 布局，但不认这种：
    它的状态位是 0/1 而不是 'A'，坐标直接是度数，前面还多了 16 字节的型号。

    返回轨迹 [[相对第一个块的秒数, lat, lng], ...]，只留有效定位。按块里的 UTC 时间算秒数，
    不按块的顺序：实测有同一秒重复的块。隧道里状态字节是 0、坐标停在最后一次定位，要跳过。
    """
    pts = []  # (秒数, 状态, lat, lng)
    try:
        with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m:
            i = m.find(b"freeGPS ")
            while i >= 4:
                # G600V2 布局：UTC 时分秒年月日 +28..+48、状态 +52、南北 +53、东西 +54、纬度 +56、经度 +60。
                # 状态和南北东西三个字节对得上才认，别家布局在这里是别的数据（如 Viofo 的浮点坐标）
                if (i + 64 <= len(m) and m[i - 4:i] == b"\x00\x00\x40\x00" and m[i + 52] in (0, 1)
                        and m[i + 53] in b"NS" and m[i + 54] in b"EW"):
                    hh, mi, ss, yy, mo, dd = struct.unpack("<6I", m[i + 28:i + 52])
                    lat, lng = struct.unpack("<ff", m[i + 56:i + 64])
                    if (1 <= mo <= 12 and 1 <= dd <= 31 and hh < 24 and mi < 60 and ss < 61
                            and -90 <= lat <= 90 and -180 <= lng <= 180 and (lat or lng)):
                        lat = -lat if m[i + 53] == ord("S") else lat
                        lng = -lng if m[i + 54] == ord("W") else lng
                        pts.append((calendar.timegm((2000 + yy, mo, dd, hh, mi, ss)), m[i + 52], lat, lng))
                i = m.find(b"freeGPS ", i + 1)
    except (OSError, ValueError, struct.error):
        pass
    if not pts:
        return []
    t0 = pts[0][0]
    # 没有一个块的状态是 1 时，可能这个型号不用这个字节，全部照收
    ok = [p for p in pts if p[1] == 1] or pts
    return [[t - t0, lat, lng] for t, _s, lat, lng in ok]


def _exif_time(v):
    """exiftool 的 GPSDateTime（如 2026:12:18 04:35:39.5Z）→ 秒数，只拿来算相对时间。"""
    m = re.match(r"(\d{4}):(\d\d):(\d\d) (\d\d):(\d\d):(\d\d(?:\.\d+)?)", str(v or ""))
    if not m:
        return None
    y, mo, d, h, mi = (int(x) for x in m.groups()[:5])
    return calendar.timegm((y, mo, d, h, mi, 0)) + float(m.group(6))


def _exif_latlng(x):
    lat, lng = x.get("GPSLatitude"), x.get("GPSLongitude")
    if isinstance(lat, (int, float)) and isinstance(lng, (int, float)):
        if str(x.get("GPSLatitudeRef", "N")).startswith("S"):
            lat = -abs(lat)
        if str(x.get("GPSLongitudeRef", "E")).startswith("W"):
            lng = -abs(lng)
        return lat, lng
    q = x.get("GPSCoordinates")
    if q:
        c = _iso6709(q)
        if c:
            return c
        m = re.match(r"([+-]?\d+(?:\.\d+)?)[,\s]+([+-]?\d+(?:\.\d+)?)", str(q))
        if m:
            return float(m.group(1)), float(m.group(2))
    return None


def _exiftool_track(path):
    """exiftool -ee 读轨迹：它认识二十来种行车记录仪的 freeGPS 格式，以及 GoPro、大疆、手机录像等。

    -G3 下每个采样点一组 DocN:...；手机录像只有一个坐标（Main:...），当成第 0 秒。
    每点时间用 SampleTime（片内秒数），没有就用 GPSDateTime 相对第一个点（freeGPS 就没有 SampleTime）。
    """
    try:
        r = subprocess.run(
            [CONFIG.get("exiftool") or "exiftool", "-ee", "-n", "-j", "-G3", "-SampleTime",
             "-GPSDateTime", "-GPSLatitude", "-GPSLongitude", "-GPSLatitudeRef", "-GPSLongitudeRef",
             "-GPSCoordinates", path],
            capture_output=True, text=True, timeout=120)
        d = (json.loads(r.stdout or "[]") or [{}])[0]
    except Exception:  # 没装 exiftool、超时、输出不对
        return []
    groups = {}
    for k, v in d.items():
        g, _, tag = k.partition(":")
        if tag:
            groups.setdefault(g, {})[tag] = v
    docs = [x for g, x in groups.items() if g.startswith("Doc") and _exif_latlng(x)]
    if not docs:
        ll = _exif_latlng(groups.get("Main", {}))
        return [[0, *ll]] if ll else []
    times = [_exif_time(x.get("GPSDateTime")) for x in docs]
    t0 = min((t for t in times if t is not None), default=None)
    out = []
    for k, (x, gt) in enumerate(zip(docs, times)):
        st = x.get("SampleTime")
        # 都没有时间的只能按顺序当每秒一个
        t = st if isinstance(st, (int, float)) else gt - t0 if gt is not None else k
        out.append([t, *_exif_latlng(x)])
    return sorted(out)


def _video_gps(path):
    """视频 GPS 轨迹 [[秒数, lat, lng], ...]（WGS84）；没有返回 []。

    先试 G600V2 的 freeGPS（快，不用起 exiftool），再试 exiftool。每种只留上海范围内的点：
    一种读出来全在上海外面，说明格式认错了，换下一种。
    """
    for read in (_freegps, _exiftool_track):
        track = read(path)
        sh = [p for p in track if _in_sh(p[1], p[2])]
        if sh:
            return sh
        if track:
            alog.info("video gps %s: %d 个点都不在上海，丢掉（首点 %.5f,%.5f）",
                      read.__name__, len(track), track[0][1], track[0][2])
    return []


TOOLS = {
    "ffmpeg": {"args": ["-version"], "brew": "ffmpeg", "winget": "Gyan.FFmpeg"},
    "adb": {"args": ["version"], "brew": "android-platform-tools",
            "winget": "Google.PlatformTools"},
    "exiftool": {"args": ["-ver"], "brew": "exiftool", "winget": "OliverBetz.ExifTool"},
}


def _walk_exe(base, exe, depth=5):
    base = os.path.abspath(base)
    for root, dirs, files in os.walk(base):
        if root[len(base):].count(os.sep) >= depth:
            dirs[:] = []
            continue
        if exe in files:
            return os.path.join(root, exe)
    return ""


def _winget_find(name, exe):
    base = os.path.join(os.environ.get("LOCALAPPDATA", ""),
                        "Microsoft", "WinGet", "Packages")
    if not os.path.isdir(base):
        return ""
    for entry in os.listdir(base):
        low = entry.lower()
        if name not in low and not (name == "adb" and "platformtools" in low):
            continue
        p = _walk_exe(os.path.join(base, entry), exe)
        if p:
            return p
    return ""


def _find_tool(name):
    """返回可用的工具路径，找不到返回空串。"""
    cands = [CONFIG.get(name) or name]
    w = shutil.which(CONFIG.get(name) or name)
    if w:
        cands.append(w)
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA", "")
        pf = os.environ.get("ProgramFiles", "")
        if name == "adb":
            cands.append(os.path.join(local, "Android", "Sdk", "platform-tools", "adb.exe"))
        elif name == "exiftool":
            cands += [os.path.join(local, "Programs", "ExifTool", "exiftool.exe"),
                      os.path.join(pf, "ExifTool", "exiftool.exe")]
        p = _winget_find(name, name + ".exe")  # winget 的 zip 包不一定进 PATH
        if p:
            cands.append(p)
    else:
        cands += [f"/opt/homebrew/bin/{name}", f"/usr/local/bin/{name}",
                  f"/usr/bin/{name}"]
        if name == "adb":
            cands.append(os.path.expanduser("~/Library/Android/sdk/platform-tools/adb"))
    for c in cands:
        if c and os.path.exists(c):
            return c
    return ""


def _check_tool(name):
    exe = _find_tool(name)
    if not exe:
        return {"ok": False, "path": "", "version": ""}
    try:
        r = subprocess.run([exe, *TOOLS[name]["args"]], capture_output=True,
                           text=True, timeout=15)
        out = (r.stdout or r.stderr).strip()
        return {"ok": r.returncode == 0, "path": exe,
                "version": out.splitlines()[0] if out else ""}
    except Exception:
        return {"ok": False, "path": exe, "version": ""}


@app.get("/api/check_tools")
def check_tools():
    tools = {n: _check_tool(n) for n in TOOLS}
    changed = False
    for n, t in tools.items():
        # 设置里填错路径时，这里找到了可用路径就写回去，不然页面显示可用、实际调用的还是错路径
        if t["ok"] and t["path"] and CONFIG.get(n) != t["path"]:
            CONFIG[n] = t["path"]
            if n == "adb":
                set_adb(t["path"])
            changed = True
    if changed:
        save_config()
    return jsonify({"ok": True, "tools": tools})


def _brew():
    return shutil.which("brew") or next(
        (p for p in ("/opt/homebrew/bin/brew", "/usr/local/bin/brew")
         if os.path.exists(p)), "")


def _winget():
    return shutil.which("winget") or next(
        (p for p in [os.path.join(os.environ.get("LOCALAPPDATA", ""),
                                  "Microsoft", "WindowsApps", "winget.exe")]
         if os.path.exists(p)), "")


@app.post("/api/install_tool")
def install_tool():
    """尝试用系统包管理器安装 ffmpeg/adb/exiftool；失败就返回手动说明。"""
    name = (request.get_json(force=True) or {}).get("tool")
    if name not in TOOLS:
        return fail("未知工具")
    cur = _check_tool(name)
    if cur["ok"]:
        return jsonify({"ok": True, "path": cur["path"], "output": "已安装"})
    spec = TOOLS[name]
    if sys.platform == "darwin":
        brew = _brew()
        if not brew:
            return fail(f"没有找到 Homebrew，请手动安装：brew install {spec['brew']}")
        cmd = [brew, "install", spec["brew"]]
        manual = f"brew install {spec['brew']}"
    else:  # 只支持 macOS / Windows
        winget = _winget()
        if not winget:
            return fail(f"没有找到 winget，请手动安装：winget install --id {spec['winget']} -e")
        cmd = [winget, "install", "--id", spec["winget"], "-e",
               "--scope", "user", "--silent",
               "--accept-package-agreements", "--accept-source-agreements"]
        manual = f"winget install --id {spec['winget']} -e"
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        return fail("安装超时，请手动安装：" + manual)
    out = (r.stdout + r.stderr)[-2000:]
    path = _find_tool(name)
    if not path:
        return fail(f"自动安装失败，请手动安装：{manual}\n{out}")
    CONFIG[name] = path
    if name == "adb":
        set_adb(path)
    save_config()
    return jsonify({"ok": True, "path": path, "output": out})


EXTRA_JOBS = {k: {"running": False, "rc": None, "log": [], "t0": 0} for k in bootstrap.EXTRAS}


@app.get("/api/extra/<name>")
def extra_status(name):
    if name not in EXTRA_JOBS:
        abort(404)
    j = EXTRA_JOBS[name]
    return jsonify({"ok": True, "installed": bootstrap.has(bootstrap.EXTRAS[name][0]),
                    "running": j["running"], "rc": j["rc"], "log": j["log"][-8:],
                    "elapsed": int(time.time() - j["t0"]) if j["running"] else 0,
                    "vcrt_ok": bootstrap.vcrt_ok()})


@app.post("/api/vcrt/install")
def vcrt_install():
    """Windows 缺 VC++ 运行库时用 winget 装（机器级安装，会弹系统的管理员确认）。"""
    url = "https://aka.ms/vs/17/release/vc_redist.x64.exe"
    if bootstrap.vcrt_ok():
        return jsonify({"ok": True, "output": "已安装"})
    winget = _winget()
    if not winget:
        return fail(f"没有找到 winget，请手动下载安装：{url}")
    try:
        r = subprocess.run([winget, "install", "--id", "Microsoft.VCRedist.2015+.x64", "-e", "--silent",
                            "--accept-package-agreements", "--accept-source-agreements"],
                           capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        return fail(f"安装超时，请手动下载安装：{url}")
    alog.info("vcrt install rc=%s ok=%s", r.returncode, bootstrap.vcrt_ok())
    if not bootstrap.vcrt_ok():
        return fail(f"安装没成功（可能取消了管理员确认），请手动下载安装：{url}\n{(r.stdout + r.stderr)[-500:]}")
    return jsonify({"ok": True, "output": "已安装"})


@app.post("/api/extra/<name>/install")
def extra_install(name):
    """识别组件按需安装：用户在网页上点了才装，后台跑 pip。"""
    if name not in EXTRA_JOBS:
        abort(404)
    job = EXTRA_JOBS[name]
    if job["running"] or bootstrap.has(bootstrap.EXTRAS[name][0]):
        return extra_status(name)
    if any(j["running"] for j in EXTRA_JOBS.values()):  # 两个 pip 同时写一个 .venv 会互相踩
        return fail("另一个组件正在安装，装完再试")
    job.update(running=True, rc=None, log=[], t0=time.time())

    def run():
        rc = 1
        try:
            rc = bootstrap.pip_install(bootstrap.EXTRAS[name][1], log=job["log"].append)
        except Exception as e:
            alog.exception("%s install failed", name)
            job["log"].append(str(e))
        finally:
            importlib.invalidate_caches()  # 不重启也能 import 新装的包
            job.update(running=False, rc=rc)
        alog.info("%s install rc=%s", name, rc)
        if rc == 0:
            warmup()

    threading.Thread(target=run, daemon=True).start()
    return extra_status(name)


@app.post("/api/browse_tool")
def browse_tool():
    """本机应用：弹系统文件选择框拿完整路径（浏览器出于安全拿不到本地路径）。"""
    name = (request.get_json(force=True) or {}).get("tool")
    title = f"选择 {name}" if name in TOOLS else "选择文件"
    try:
        if sys.platform == "darwin":
            r = subprocess.run(["osascript", "-e",
                                f'POSIX path of (choose file with prompt "{title}")'],
                               capture_output=True, text=True, timeout=300)
        else:  # Windows
            ps = ("Add-Type -AssemblyName System.Windows.Forms;"
                  "$d=New-Object System.Windows.Forms.OpenFileDialog;"
                  f"$d.Title='{title}';"
                  "if($d.ShowDialog() -eq 'OK'){Write-Output $d.FileName}")
            r = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", ps],
                               capture_output=True, text=True, timeout=300)
    except FileNotFoundError:
        return fail("系统没有可用的文件选择框，请直接输入路径")
    except subprocess.TimeoutExpired:
        return fail("选择超时，请直接输入路径")
    p = (r.stdout or "").strip()
    if r.returncode != 0 or not p:
        return fail("已取消")
    return jsonify({"ok": True, "path": p})


def _make_proxy(fid, src, playable):
    """H.265/HEVC 等浏览器放不了的编码，转一份 720p H.264 预览代理。"""
    if playable:
        return
    out = os.path.join(PROXIES, fid + ".mp4")
    if os.path.exists(out):
        return
    try:
        r = run_ffmpeg(["-i", src, "-vf", "scale=-2:min(720\\,ih)",
                        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
                        "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart", out],
                       timeout=1800)
    except subprocess.TimeoutExpired:
        if os.path.exists(out):
            os.remove(out)
        raise RuntimeError("预览转码超时")
    if r.returncode != 0:
        if os.path.exists(out):
            os.remove(out)
        raise RuntimeError("预览转码失败：" + r.stderr[-500:])
    if fid not in FILES:  # 转码期间文件被删了
        os.remove(out)


def _remove(p):
    try:
        os.remove(p)
    except FileNotFoundError:
        pass  # 并发清理/删除，已经没了


def drop(fid):
    p = FILES.pop(fid, None)
    if p and os.path.exists(p):
        _remove(p)
    px = os.path.join(PROXIES, fid + ".mp4")
    if os.path.exists(px):
        _remove(px)


_PRUNE_LOCK = threading.Lock()


def prune():
    """删掉 24 小时前的上传/片段，避免磁盘越堆越多。

    不能只看 FILES：刷新页面后旧文件不再被前端引用，但仍留在 FILES 里，
    所以按文件年龄删，并把对应的内存映射一起清掉。
    """
    with _PRUNE_LOCK:  # 多文件上传会并行调 /api/part，不能同时删同一个文件
        cutoff = time.time() - 24 * 3600
        dead = set()
        for d in (UPLOADS, CLIPS, PROXIES, PARTS):
            for n in os.listdir(d):
                p = os.path.join(d, n)
                try:
                    if os.path.isfile(p) and os.path.getmtime(p) < cutoff:
                        _remove(p)
                        dead.add(p)
                except OSError:
                    continue
        for fid in [f for f, p in FILES.items() if p in dead]:
            drop(fid)
        for pid in [i for i, p in PART_FILES.items() if p in dead]:
            PART_FILES.pop(pid, None)
            PART_GPS.pop(pid, None)
            PART_GPS_DONE.discard(pid)


_rebuild_files()
if os.environ.get("SHJJ_TEST") != "1":  # 测试只 import 纯函数，不删真实文件
    prune()  # 启动时顺手清掉过期的上传/片段


def fail(msg, code=200, **extra):
    if isinstance(msg, MissingOCR):  # 不是故障，前端据此提示安装识别组件
        extra["need"] = "ocr"
    elif isinstance(msg, MissingVCRT):
        extra["need"] = "vcrt"
    # 接口里 except 后 return fail(e) 的地方很多，统一在这里留一份带堆栈的日志
    elif isinstance(msg, BaseException):
        logging.getLogger("app").exception("api failed: %s", msg)
    return jsonify({"ok": False, "error": str(msg), **extra}), code


def _tgt_expired(e):
    s = str(e)
    return any(k in s for k in ("登录", "失效", "过期", "未登录", "token", "TGT",
                                "CASTGC", "认证", "授权", "401", "403", "tgt_username"))


@app.get("/")
def index():
    resp = send_from_directory("static", "index.html")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.post("/api/part")
def part_upload():
    f = request.files.get("file")
    if not f:
        return fail("没有文件")
    prune()
    pid = uuid.uuid4().hex
    ext = os.path.splitext(f.filename)[1].lower()
    p = os.path.join(PARTS, pid + (ext if ext in VIDEO_EXT else ".mp4"))
    f.save(p)
    PART_FILES[pid] = p
    # 只跑快的 freeGPS；exiftool 慢，等页面真要 GPS 时再调 /api/gps
    PART_GPS[pid] = [pt for pt in _freegps(p) if _in_sh(pt[1], pt[2])]
    if PART_GPS[pid]:
        PART_GPS_DONE.add(pid)
    return jsonify({"ok": True, "id": pid})


@app.delete("/api/part/<pid>")
def part_delete(pid):
    p = PART_FILES.pop(pid, None)
    PART_GPS.pop(pid, None)
    PART_GPS_DONE.discard(pid)
    if p and os.path.exists(p):
        _remove(p)
    return jsonify({"ok": True})


def _parts_gps(pids):
    """各段轨迹按时长接起来，时间对上拼接后的视频；单段不用再探一次时长。"""
    gps, off = [], 0.0
    for i in pids:
        if i not in PART_GPS:  # 重启后内存里没有，先试快的 freeGPS
            PART_GPS[i] = [pt for pt in _freegps(PART_FILES[i]) if _in_sh(pt[1], pt[2])]
            if PART_GPS[i]:
                PART_GPS_DONE.add(i)
        gps += [[t + off, lat, lng] for t, lat, lng in PART_GPS[i]]
        if len(pids) > 1:
            off += _probe(PART_FILES[i])[2]
    return gps


@app.post("/api/gps")
def video_gps():
    """按需读视频 GPS：exiftool 扫描慢，等页面要用了再跑。"""
    pids = (request.get_json(force=True) or {}).get("parts") or []
    if not all(isinstance(i, str) and i in PART_FILES for i in pids):
        return fail("视频分片不存在，请重新选择视频")
    for i in pids:
        if i not in PART_GPS_DONE:
            PART_GPS[i] = _video_gps(PART_FILES[i])
            PART_GPS_DONE.add(i)
    return jsonify({"ok": True, "gps": _parts_gps(pids)})


@app.post("/api/upload")
def upload():
    """按页面给的分片顺序拼成一个视频；分片保留，下次增删、排序直接复用。"""
    d = request.get_json(force=True)
    pids = d.get("parts") or []
    if not pids:
        return fail("没有文件")
    prune()  # 先清理再检查：过期分片被删后走「分片不存在」，而不是取路径时 KeyError
    if not all(isinstance(i, str) and i in PART_FILES for i in pids):
        return fail("视频分片不存在，请重新选择视频")
    paths = [PART_FILES[i] for i in pids]
    gps = _parts_gps(pids)
    gps_pending = any(i not in PART_GPS_DONE for i in pids)
    fid = uuid.uuid4().hex
    if len(paths) == 1:
        out = os.path.join(UPLOADS, fid + os.path.splitext(paths[0])[1])
        try:
            os.link(paths[0], out)  # 硬链接：删拼接结果不会删掉分片，也不占额外空间
        except OSError:
            shutil.copyfile(paths[0], out)
    else:
        lst = os.path.join(UPLOADS, f"{fid}.txt")
        with open(lst, "w", encoding="utf-8") as fh:
            for p in paths:
                fh.write("file '%s'\n" % p.replace("'", "'\\''"))
        out = os.path.join(UPLOADS, f"{fid}.mp4")
        timed_out = False
        try:
            r = run_ffmpeg(["-f", "concat", "-safe", "0", "-i", lst,
                            "-c", "copy", out])
            if r.returncode != 0:
                r = run_ffmpeg(["-f", "concat", "-safe", "0", "-i", lst,
                                "-c:v", "libx264", "-preset", "veryfast",
                                "-c:a", "aac", out])
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            os.remove(lst)
        if timed_out or r.returncode != 0:
            if os.path.exists(out):
                os.remove(out)
            return fail("视频合并超时" if timed_out else r.stderr[-800:])
    FILES[fid] = out
    v, a, dur = _probe(out)
    playable = _browser_ok(v, a, out)
    direct_ok = (playable and 5 <= dur <= 20
                 and os.path.getsize(out) <= 70 * 1024 * 1024)
    return jsonify({"ok": True, "id": fid, "url": f"/media/{fid}",
                    "names": d.get("names") or [],
                    "direct_ok": direct_ok, "duration": dur,
                    "gps": gps, "gps_pending": gps_pending})


@app.delete("/api/upload/<fid>")
def upload_delete(fid):
    drop(fid)
    return jsonify({"ok": True})


@app.get("/media/<fid>")
def media(fid):
    path = FILES.get(fid)
    if not path or not os.path.exists(path):
        abort(404)
    return send_file(path, conditional=True)


@app.post("/api/proxy/<fid>")
def make_proxy(fid):
    """浏览器放不了原片时，按需转一份 H.264 预览代理。"""
    src = FILES.get(fid)
    if not src:
        return fail("原视频不存在")
    v, a, _ = _probe(src)
    if _browser_ok(v, a, src):
        return jsonify({"ok": True, "url": f"/media/{fid}"})
    try:
        _make_proxy(fid, src, False)
    except Exception as e:
        return fail(e)
    return jsonify({"ok": True, "url": f"/proxy/{fid}"})


@app.get("/proxy/<fid>")
def proxy(fid):
    path = os.path.join(PROXIES, fid + ".mp4")
    if not os.path.exists(path):
        abort(404)
    return send_file(path, conditional=True)


@app.post("/api/clip")
def clip():
    d = request.get_json(force=True)
    src = FILES.get(d.get("id"))
    if not src:
        return fail("原视频不存在")
    try:
        start, end = float(d["start"]), float(d["end"])
    except (KeyError, ValueError):
        return fail("起止时间无效")
    if end <= start:
        return fail("终点必须大于起点")
    if not 5 <= end - start <= 20:
        return fail("片段时长需在 5~20 秒之间")
    dur = end - start
    cid = uuid.uuid4().hex
    out = os.path.join(CLIPS, cid + ".mp4")
    # 按画质编码：4K 雨天行车 13.6 秒实测 veryfast/CRF23 59.7MB（VMAF 98.4），medium/CRF26 39.5MB（VMAF 98.2），
    # 画质几乎不变、小三分之一，编码约慢一倍。固定按 70MB 反推码率会到原片的 2.5 倍。
    # 官方要求单文件 ≤70MB，反推出的码率只当上限，保证极端画面也不超
    limit = 70 * 1024 * 1024
    kbps = max(500, int(limit * 8 * 0.9 / dur / 1000))
    x264 = ["-c:v", "libx264", "-preset", "medium", "-crf", "26",
            "-maxrate", f"{kbps}k", "-bufsize", f"{kbps * 2}k"]
    # 先试硬件编码，编不了或超过 70MB 就退回 x264 按上限重编：
    # - macOS videotoolbox q53：和 x264 画质相当（VMAF 92.7 对 91.7）、体积 +5%，快约 3 倍（M5 实测 15 秒 4K
    #   6.1s 对 18.8s）。它的 -maxrate 会把码率压过头（画质掉到 85），所以不设上限，靠编完的大小检查兜底
    # - Windows NVENC cq28：画质更好（VMAF 94.9 对 93.1）、体积 +5%，快 3.4 倍（RTX 4070 Ti 实测 8 秒 4K
    #   3.8s 对 12.9s）；-maxrate 正常生效（实测不掉画质），照样卡住 70MB。没有 N 卡时 ffmpeg 直接报错退回
    hw = {"darwin": ["-c:v", "h264_videotoolbox", "-q:v", "53"],
          "win32": ["-c:v", "h264_nvenc", "-preset", "p5", "-tune", "hq", "-rc", "vbr", "-cq", "28",
                    "-b:v", "0", "-maxrate", f"{kbps}k", "-bufsize", f"{kbps * 2}k"]}.get(sys.platform)
    encoders = ([hw] if hw else []) + [x264]
    try:
        for venc in encoders:
            t0 = time.time()
            r = run_ffmpeg(["-ss", f"{start:.3f}", "-i", src, "-t", f"{dur:.3f}", *venc,
                            "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", out])
            ok = r.returncode == 0 and os.path.getsize(out) <= limit
            alog.info("clip %.1fs %s: rc=%s %.1fMB %.1fs", dur, venc[1], r.returncode,
                      os.path.getsize(out) / 1e6 if os.path.exists(out) else 0, time.time() - t0)
            if ok:
                break
    except subprocess.TimeoutExpired:
        return fail("剪辑超时")
    if r.returncode != 0:
        if os.path.exists(out):
            os.remove(out)
        return fail(r.stderr[-800:])
    if os.path.getsize(out) > limit:
        os.remove(out)
        return fail("片段压出来超过 70MB，请缩短时长或改用更低的画质")
    FILES[cid] = out
    return jsonify({"ok": True, "id": cid, "url": f"/media/{cid}",
                    "size": os.path.getsize(out)})


@app.post("/api/clip/use")
def clip_use():
    """用户已经剪好最终版：直接拿整个视频当片段，不重编码。"""
    src = FILES.get(request.get_json(force=True).get("id"))
    if not src:
        return fail("原视频不存在")
    v, a, dur = _probe(src)
    if not _browser_ok(v, a, src):
        return fail("这个视频不是 H.264，请用「生成片段」")
    if not 5 <= dur <= 20:
        return fail("视频时长需在 5~20 秒之间")
    if os.path.getsize(src) > 70 * 1024 * 1024:
        return fail("视频超过 70MB，请用「生成片段」压缩")
    cid = uuid.uuid4().hex
    out = os.path.join(CLIPS, cid + ".mp4")
    try:
        os.link(src, out)  # 硬链接，不占额外空间
    except OSError:
        shutil.copyfile(src, out)
    FILES[cid] = out
    return jsonify({"ok": True, "id": cid, "url": f"/media/{cid}",
                    "size": os.path.getsize(out), "duration": dur})


@app.delete("/api/clip/<cid>")
def clip_delete(cid):
    drop(cid)
    return jsonify({"ok": True})


@app.post("/api/probe")
def probe():
    """黄线那一刻的画面：检出候选车辆（不需要先生成片段）。"""
    d = request.get_json(force=True)
    path = FILES.get(d.get("file_id"))
    if not path:
        return fail("请先上传视频")
    try:
        return jsonify({"ok": True, **probe_vehicles(path, float(d.get("t") or 0))})
    except Exception as e:
        return fail(e)


@app.post("/api/plate_box")
def plate_box():
    d = request.get_json(force=True)
    path = FILES.get(d.get("file_id"))
    if not path:
        return fail("请先上传视频")
    try:
        box = [int(v) for v in d["box"]]
        t = float(d.get("t") or 0)
        raw = []
        cands = read_plate_at(path, box, t, raw_out=raw)
        resp = {"ok": True, "candidates": cands}
        if not cands:  # 读不出来就把车裁图给用户照着输，并带上 OCR 读到的片段
            resp["crop"] = crop_box(path, box, t)
            resp["raw"] = [x for x in dict.fromkeys(raw) if len(x) >= 4][:5]
        return jsonify(resp)
    except Exception as e:
        return fail(e)


@app.post("/api/time")
def time_ocr():
    d = request.get_json(force=True)
    path = FILES.get(d.get("clip_id"))
    if not path:
        return fail("请先生成片段")
    try:
        return jsonify({"ok": True, **read_time(path, float(d.get("offset") or 0))})
    except Exception as e:
        return fail(e)


@app.get("/api/config")
def get_config():
    return jsonify({"ok": True,
                    **{k: v for k, v in CONFIG.items() if k != "web_cookies"},
                    "web_logged_in": shweb.status()["logged_in"],
                    "lpr_ok": _lpr_available()})


@app.post("/api/config")
def set_config():
    d = request.get_json(force=True)
    for k in DEFAULT_CONFIG:
        if k in d and k not in ("web_cookies", "web_phone", "web_info", "web_history",
                                "web_form", "anonymous_id"):
            CONFIG[k] = str(d[k] or "").strip()
    if "tgt" in d and "tgt_source" not in d:
        CONFIG["tgt_source"] = "手动填写" if CONFIG["tgt"] else ""
    if "tgt" in d and "tgt_username" not in d:
        CONFIG["tgt_username"] = ""
    if not CONFIG["ffmpeg"]:
        CONFIG["ffmpeg"] = DEFAULT_CONFIG["ffmpeg"]
    if not CONFIG["adb"]:
        CONFIG["adb"] = DEFAULT_CONFIG["adb"]
    save_config()
    set_adb(CONFIG["adb"])
    set_ak(CONFIG["baidu_ak"])
    set_amap_key(CONFIG["amap_key"])
    set_lpr_dir(CONFIG["lpr_dir"])
    return get_config()


@app.get("/api/devices")
def devices():
    try:
        return jsonify({"ok": True, "devices": list_devices()})
    except Exception as e:
        return fail(e)


@app.get("/api/tgt")
def tgt():
    with _TGT_LOCK:
        return _pull_tgt()


def _pull_tgt():
    try:
        serial = request.args.get("serial", "").strip()
        if not serial:
            try:
                devs = list_devices()
            except Exception as e:
                return fail(e, need_login=True)
            if not devs:
                return fail("没有检测到 adb 设备", need_login=True)
            serial = devs[0]["serial"]
        refresh_device_profile(serial)
        t = pull_tgt(serial)
        if not t:
            return fail("设备上没有找到随申办登录凭证：请先在手机上登录随申办，"
                        "并打开一次「上海交警-交通违法视频举报」页面，然后再点「从设备读取」",
                        need_login=True)
        valid = True
        try:
            shsmy_check_tgt(t)
        except Exception as e:
            if _tgt_expired(e):
                return fail("从设备读取到的凭证已失效：请在手机上打开一次"
                            "「上海交警-交通违法视频举报」页面刷新登录状态，然后再点「从设备读取」："
                            + str(e), expired=True, need_login=True)
            alog.warning("tgt check failed: %s", e)  # 校验接口超时等，不挡读取
            valid = False
        CONFIG["tgt"] = t  # 读一次就存下来，下次不用再连 adb
        CONFIG["tgt_source"] = "adb"
        CONFIG["tgt_username"] = ""
        save_config()
        return jsonify({"ok": True, "tgt": t, "source": "adb", "valid": valid})
    except Exception as e:
        return fail(e, need_login=True)


@app.get("/api/tgt_check")
def tgt_check():
    """轻量校验已保存的 TGT；不收参数，免得 TGT 出现在 URL 里。"""
    if not CONFIG["tgt"]:
        return fail("缺少随申办登录凭证，请登录随申办", need_login=True)
    try:
        shsmy_check_tgt(CONFIG["tgt"], CONFIG["tgt_username"] or None)
        return jsonify({"ok": True, "valid": True})
    except Exception as e:
        if _tgt_expired(e):
            return fail(e, expired=True, need_login=True)
        return jsonify({"ok": True, "valid": False})


@app.post("/api/reset_device_id")
def reset_device_id():
    """设备 ID 被风控时手动换一个；换完需要重新登录随申办。"""
    CONFIG["anonymous_id"] = os.urandom(8).hex()
    save_config()
    set_anonymous_id(CONFIG["anonymous_id"])
    return jsonify({"ok": True, "anonymous_id": CONFIG["anonymous_id"]})


@app.post("/api/tgt_captcha")
def tgt_captcha():
    try:
        d = shsmy_captcha()
        return jsonify({"ok": True, "uuid": d.get("uuid"), "imgCode": d.get("imgCode"),
                        "image": d.get("data")})
    except Exception as e:
        return fail(e)


@app.post("/api/tgt_login")
def tgt_login():
    d = request.get_json(force=True) or {}
    username = (d.get("username") or "").strip()
    password = d.get("password") or ""
    if not username or not password:
        return fail("请输入随申办账号和密码")
    try:
        r = shsmy_login(username, password, d.get("code") or "", d.get("uuid") or "")
        if str(r.get("code")) == "0000" and r.get("data") and r["data"].get("CASTGC"):
            t = r["data"]["CASTGC"].get("value")
            CONFIG["tgt"] = t
            CONFIG["tgt_source"] = "手机号登录"
            CONFIG["tgt_username"] = r["data"].get("username") or ""
            save_config()
            return jsonify({"ok": True, "tgt": t, "username": r["data"].get("username"),
                            "source": "手机号登录"})
        return jsonify({
            "ok": False,
            "error": r.get("msg") or "登录失败",
            "code": r.get("code"),
            "need_code": str(r.get("needCode")) == "1",
            "lockstatus": r.get("lockstatus"),
            "valiCode": r.get("valiCode"),
            "weakPassword": r.get("weakPassword"),
        })
    except Exception as e:
        return fail(e)


@app.post("/api/codes")
def codes():
    try:
        tgt = request.get_json(force=True).get("tgt") or CONFIG["tgt"]
        if not tgt:
            raise RuntimeError("缺少 TGT：请先在设置里填写或从设备读取")
        pub, exp = keygen()
        data = api(tgt, pub, exp, "/policeItem/report/reportCode")
        app.logger.info("codes: POST apps.eshimin.com /policeItem/report/reportCode 违法%d条",
                        len(data.get("wfxw", [])))
        return jsonify({"ok": True, "items": data.get("wfxw", []),
                        "sfjc": data.get("sfjc", [])})
    except Exception as e:
        return fail(e, expired=_tgt_expired(e))


@app.get("/api/address")
def address():
    try:
        lng, lat = float(request.args["lng"]), float(request.args["lat"])
        if request.args.get("coord") == "wgs84":
            lng, lat = convert(lng, lat, 1, 3)  # WGS84 -> GCJ02
        try:  # 官方提交会拿 roadlist 去交警道路库校验，所以优先用路名控件的道路
            roads = police_candidates(lng, lat)
        except Exception as e:
            app.logger.warning("police roads failed: %s", e)
            warn = f"没连上交警路名控件，地址可能过不了提交校验：{e}"
        else:
            if not roads:
                return fail("当前位置无道路，请重新选择位置（交警道路库里没有这个点）")
            return jsonify({"ok": True, "address": roads[0]["address"], "candidates": roads,
                            "lng": lng, "lat": lat})
        if CONFIG["amap_key"]:  # 百度只给地面道路，高德的 roads 里有高架/快速路
            cands = amap_candidates(lng, lat)
            road = ""
        else:
            blng, blat = convert(lng, lat, 3, 5)
            cands = nearby_candidates(blng, blat)
            road = nearby_address(blng, blat, cands)
            cands = [f"{road} {c}" if road and road not in c else c for c in cands]
        return jsonify({"ok": True, "address": cands[0] if cands else road,
                        "candidates": [{"address": c} for c in cands], "warn": warn,
                        "lng": lng, "lat": lat})
    except Exception as e:
        return fail(e)


@app.get("/api/search")
def search():
    try:
        name, addr, lng, lat = place(request.args["q"])
        glng, glat = convert(lng, lat, 5, 3)
        label = " ".join(dict.fromkeys(x for x in (addr, name) if x))
        return jsonify({"ok": True, "address": label,
                        "candidates": [label],
                        "lng": glng, "lat": glat, "bd_lng": lng, "bd_lat": lat})
    except Exception as e:
        return fail(e)


def _upload_progress(ch, t0):
    nxt = [20]  # 每过 20% 打一行；分片是多线程回调，偶尔多打一行无所谓

    def progress(done, total):
        pct = done * 100 // max(total, 1)
        if pct >= nxt[0]:
            nxt[0] = pct // 20 * 20 + 20
            logging.getLogger(ch).info(
                "腾讯云 VOD 上传 %d%%（%.1f/%.1f MB，%.0fs）",
                pct, done / 1e6, total / 1e6, time.time() - t0)
    return progress


@app.post("/api/submit")
def submit():
    d = request.get_json(force=True)
    clip_path = FILES.get(d.get("clip_id"))
    if not clip_path:
        return fail("请先生成片段")
    folder = None
    try:
        tgt = d.get("tgt") or CONFIG["tgt"]
        if not tgt:
            raise RuntimeError("缺少 TGT：请先在设置里填写或从设备读取")
        log = app.logger
        t0 = time.time()
        log.info("[1/5] POST /policeItem/report/getSignature… %s %s",
                 d.get("plate"), d.get("address"))
        pub, exp = keygen()
        sig = api(tgt, pub, exp, "/policeItem/report/getSignature")
        try:  # 上传要一分钟，先把视频占进存档，免得这期间页面删了视频就存档不全
            folder = _archive_open(clip_path)
        except Exception:
            app.logger.exception("archive open failed")
            folder = None
        # 上传读存档里的硬链接：这期间页面删掉原片段也不影响上传
        upload_src = os.path.join(folder, "clip.mp4") if folder else clip_path
        size = os.path.getsize(upload_src)
        log.info("[2/5] 腾讯云 VOD 上传视频 %.1f MB…", size / 1e6)
        file_id, video_url = upload_video(upload_src, sig["signature"],
                                          progress=_upload_progress("app", t0))
        log.info("[3/5] 视频上传完成 fileId=%s（%.0fs）", file_id, time.time() - t0)
        lng, lat = d.get("lng", ""), d.get("lat", "")
        road = d.get("roadlist") or json.dumps(
            {"GaoDeMiaoShu": d["address"], "GaoDeX": lng, "GaoDeY": lat},
            ensure_ascii=False)
        if '"ROADLIST"' in road:  # 官方控件确认地点时会记一笔日志，照做；失败不影响提交
            log.info("[4/5] POST lmkj /Service/Log.ashx 登记路名控件日志…")
            try:
                lmkj_post("/Service/Log.ashx", urllib.parse.urlencode(
                    {"x": lng, "y": lat, "r": road, "apitype": "1"}),
                    "application/x-www-form-urlencoded; charset=UTF-8")
            except Exception as e:
                app.logger.warning("lmkj log failed: %s", e)
        payload = {
            "hphm": d["plate"], "hpys": d["color"], "wfsj": d["time"],
            "wfxw": d["wfxw"], "bz": d.get("notes", ""),
            "gps": f"{lng},{lat}" if lng and lat else "",
            "wfdd": d["address"], "roadlist": road,
            "videoId": file_id, "videoURL": video_url,
            "signature": sig["signature"], "currentTimeStamp": sig["currentTimeStamp"],
            "expireTime": sig["expireTime"], "random": sig["random"],
        }
        log.info("[5/5] POST /policeItem/report/do 提交举报…")
        result = api(tgt, pub, exp, "/policeItem/report/do",
                     json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        log.info("提交成功（共 %.0fs）：%s", time.time() - t0,
                 json.dumps(result, ensure_ascii=False))
        if folder:  # 存档目录都没建成就只留日志，提交本身已经成功了
            _archive_write(folder, d, "app", result)
        return jsonify({"ok": True, "result": result})
    except Exception as e:
        if folder:  # 没提交成功就别留半份存档
            shutil.rmtree(folder, ignore_errors=True)
        app.logger.exception("submit failed: wfdd=%s gps=%s,%s", d.get("address"),
                             d.get("lng"), d.get("lat"))
        return fail(e, expired=_tgt_expired(e))


def _link(src, dst):
    try:
        os.link(src, dst)  # 硬链接不多占空间
    except OSError:  # 跨磁盘等情况建不了硬链接
        shutil.copy2(src, dst)


def _archive_open(clip_path):
    """提交前先把视频占进存档目录：上传要等一分钟，这期间页面把视频删了就只剩个空存档。

    硬链接不多占空间，原片段被清理也还在。
    """
    folder = os.path.join(REPORTS, time.strftime("%Y%m%d-%H%M%S_") + uuid.uuid4().hex[:6])
    os.makedirs(folder)
    try:
        _link(clip_path, os.path.join(folder, "clip.mp4"))
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)  # 别留空目录
        raise
    return folder


def _archive_write(folder, d, channel, result):
    """提交成功后写举报信息。身份证号、姓名不存。

    举报已经提交成功了，存档出错只记日志，不能让前端以为失败而重复提交。
    """
    try:
        info = {k: d.get(k, "") for k in ("time", "address", "wfxw", "plate", "color", "notes",
                                          "lng", "lat", "roadlist",
                                          "sel_start", "sel_end", "vio_t")}
        src = FILES.get(d.get("src_id") or "")
        if src and os.path.abspath(src).startswith(UPLOADS + os.sep):
            info["src"] = os.path.relpath(src, ROOT)  # 源视频的位置，导入时还在就能一起放回来
        info.update(channel=channel, submitted=time.strftime("%Y-%m-%d %H:%M:%S"),
                    result=result)
        with open(os.path.join(folder, "report.json"), "w", encoding="utf-8") as f:
            json.dump(info, f, ensure_ascii=False, indent=2)
    except Exception:
        app.logger.exception("archive failed")


def _report_dir(rid):
    if rid not in os.listdir(REPORTS):  # 只认已有的目录名，防路径穿越
        abort(404)
    return os.path.join(REPORTS, rid)


@app.get("/api/reports")
def reports():
    official = list(shweb.export_history().values())  # 网页通道查过的官方记录，用来对上审核状态
    items, inodes = [], {}
    for rid in sorted(os.listdir(REPORTS), reverse=True):
        folder = os.path.join(REPORTS, rid)
        try:
            with open(os.path.join(folder, "report.json"), encoding="utf-8") as f:
                info = json.load(f)
        except (OSError, ValueError):
            continue
        size = 0
        for n in os.listdir(folder):
            st = os.stat(os.path.join(folder, n))
            size += st.st_size
            inodes[(st.st_dev, st.st_ino)] = st.st_size  # 同一片段换理由再报是硬链接，总量只算一次
        t = str(info.get("time", ""))[:16]
        hit = next((o for o in official if o.get("wfxw") == info.get("wfxw")
                    and str(o.get("time", ""))[:16] == t), {})
        items.append({**info, "id": rid, "size": size,
                      "has_video": os.path.exists(os.path.join(folder, "clip.mp4")),
                      "status": hit.get("status", ""), "review": hit.get("result", "")})
    return jsonify({"ok": True, "items": items, "total_size": sum(inodes.values())})


@app.post("/api/reports/<rid>/import")
def report_import(rid):
    """把存档的片段放回页面：硬链接一个新片段，页面上照常改完再提交。

    存档里记了源视频位置；源视频还在（没被「下一条」删掉、没过 24 小时清理）就一起放回来，可以重新剪。
    """
    folder = _report_dir(rid)
    clip = os.path.join(folder, "clip.mp4")
    if not os.path.exists(clip):
        return fail("这条存档的视频已删")
    try:
        with open(os.path.join(folder, "report.json"), encoding="utf-8") as f:
            info = json.load(f)
    except (OSError, ValueError):  # 早期提交失败留下的空目录，只有视频没记录
        info = {}
    src_rel = info.pop("src", "") or ""
    src_path = os.path.join(ROOT, src_rel) if src_rel else ""
    if src_path and not os.path.abspath(src_path).startswith(UPLOADS + os.sep):
        src_path = ""  # 只认 uploads 里的源视频，防 report.json 里写了别的路径
    cid = uuid.uuid4().hex
    out = os.path.join(CLIPS, cid + ".mp4")
    _link(clip, out)
    FILES[cid] = out
    touched = [out]
    resp = {"ok": True, "id": cid, "url": f"/media/{cid}", **info}
    if src_path and os.path.exists(src_path):
        fid = uuid.uuid4().hex
        src_out = os.path.join(UPLOADS, fid + os.path.splitext(src_path)[1])
        _link(src_path, src_out)
        FILES[fid] = src_out
        touched.append(src_out)
        v, a, dur = _probe(src_out)
        resp.update(src_id=fid, src_url=f"/media/{fid}", src_name=os.path.basename(src_path),
                    src_duration=dur, src_direct_ok=_browser_ok(v, a, src_out))
    for p in touched:  # 硬链接沿用旧文件的时间，不改的话下次上传时会被 24 小时清理顺手删掉
        os.utime(p)
    return jsonify(resp)


@app.delete("/api/reports/<rid>")
def report_delete(rid):
    folder = _report_dir(rid)
    if request.args.get("video"):  # 只删视频腾空间，保留举报信息
        p = os.path.join(folder, "clip.mp4")
        if os.path.exists(p):
            os.remove(p)
    else:
        shutil.rmtree(folder)
    return jsonify({"ok": True})


@app.post("/api/wlogin/send")
def wlogin_send():
    try:
        d = request.get_json(force=True) or {}
        shweb.send_code(str(d.get("phone", "")).strip())
        return jsonify({"ok": True})
    except Exception as e:
        wlog.exception("wlogin POST /jb/sendMsg failed")
        return fail(e)


@app.post("/api/wlogin")
def wlogin():
    try:
        d = request.get_json(force=True) or {}
        j = shweb.login(str(d.get("phone", "")).strip(), str(d.get("code", "")).strip())
        return jsonify({"ok": True, **j})
    except Exception as e:
        wlog.exception("wlogin POST /jb/jy failed")
        return fail(e)


@app.get("/api/wstatus")
def wstatus():
    return jsonify({"ok": True,
                    **shweb.status(active=request.args.get("active") == "1")})


@app.post("/api/wlogout")
def wlogout():
    shweb.logout()
    _persist_web_state()  # 清掉 config.json 里保存的 cookies，不然重启又自动登录
    return jsonify({"ok": True})


@app.get("/api/wroads")
def wroads():
    try:
        return jsonify({"ok": True, "roads": shweb.roads(request.args.get("q", ""),
                                                        request.args.get("xzqh", ""))})
    except Exception as e:
        wlog.exception("wroads POST /jb/query failed")
        return fail(e)


@app.get("/api/whistory")
def whistory():
    if request.args.get("offline") == "1":
        start = _day_arg(request.args.get("start", ""))
        end = _day_arg(request.args.get("end", ""))
        items = _offline_web_history(start, end)
        page_items, total, page = _paginate(items, _page_arg(request.args.get("page")), 10)
        return jsonify({"ok": True, "total": total, "page": page, "items": page_items,
                        "start": start, "end": end})
    try:
        d = shweb.history(request.args.get("page", 1),
                          request.args.get("start", ""), request.args.get("end", ""))
        QUERY_STORE.merge("web_history", d.get("items") or [],
                          lambda r: str(r.get("id") or ""))
        return jsonify({"ok": True, **d})
    except Exception as e:
        wlog.exception("whistory POST /jb/spjbDetailquery failed")
        return fail(e)


@app.get("/api/ahistory")
def ahistory():
    """App 通道的举报历史：lsjbcx 一次 20 条、按 pageno 翻页，按 tab 分开查。"""
    tab = request.args.get("tab", "已采纳")
    if tab not in HISTORY_TABS:
        return fail("tab 只能是：" + "、".join(HISTORY_TABS))
    if request.args.get("offline") == "1":
        size = _page_arg(request.args.get("size"), 20)
        return jsonify({"ok": True, **_offline_app_history(
            tab, _page_arg(request.args.get("page")), size)})
    tgt = request.args.get("tgt") or CONFIG["tgt"]
    if not tgt:
        return fail("缺少 TGT：请先在设置里填写或从设备读取")
    try:
        d = history_list(tgt, HISTORY_TABS[tab], request.args.get("page", 1),
                         request.args.get("size", 20))
        items = [{**it, "tab": tab} for it in (d.get("videoResult") or [])]
        QUERY_STORE.merge("app_history", items, _app_history_key)
        return jsonify({"ok": True, **d})
    except Exception as e:
        alog.exception("ahistory lsjbcx failed")
        return fail(e, expired=_tgt_expired(e))


@app.get("/api/plate_violations")
def plate_violations_query():
    """按车牌查上海交警违法记录（不要求绑定车辆）。"""
    plate = re.sub(r"\s+", "", request.args.get("plate", "")).upper()
    if request.args.get("offline") == "1":
        if not re.match(r"^沪[A-Z][A-Z0-9]{5,6}$", plate):
            return fail("车牌格式不对")
        return jsonify({"ok": True, **_offline_plate_violations(
            plate, _page_arg(request.args.get("page")))})
    tgt = CONFIG["tgt"]
    if not tgt:
        return fail("缺少 TGT：请先在设置里填写或从设备读取")
    try:
        d = plate_violations(tgt, plate, request.args.get("page", "1"),
                             request.args.get("hpzl") or None)
        items = [{**it, "plate": plate} for it in (d.get("vios") or [])]
        QUERY_STORE.merge("plate_violations", items, _plate_vio_key(plate))
        return jsonify({"ok": True, **d})
    except ValueError as e:
        return fail(e)
    except Exception as e:
        alog.exception("plate_violations jdcwfxx failed")
        return fail(e, expired=_tgt_expired(e))


@app.get("/api/astat")
def astat():
    """App 通道的举报统计：lx=1 按举报、lx=2 按审核。"""
    tgt = request.args.get("tgt") or CONFIG["tgt"]
    if not tgt:
        return fail("缺少 TGT：请先在设置里填写或从设备读取")
    try:
        d = history_stat(tgt, request.args.get("start", ""), request.args.get("end", ""),
                         request.args.get("lx", "1"))
        return jsonify({"ok": True, **d})
    except Exception as e:
        alog.exception("astat report/history failed")
        return fail(e, expired=_tgt_expired(e))


@app.post("/api/wsubmit")
def wsubmit():
    d = request.get_json(force=True) or {}
    path = FILES.get(d.get("clip_id"))
    if not path:
        return fail("请先生成片段")
    folder = None
    try:
        try:  # 上传要一分钟，先把视频占进存档，免得这期间页面删了视频就存档不全
            folder = _archive_open(path)
        except Exception:
            wlog.exception("archive open failed")
        msg = shweb.submit(os.path.join(folder, "clip.mp4") if folder else path,
                           idno=d.get("idno", ""), name=d.get("name", ""),
                           when=d.get("time", ""), address=d.get("address", ""),
                           wfxw=d.get("wfxw", ""), color=d.get("color", ""),
                           plate=d.get("plate", ""), jz_plate=d.get("jz_plate", ""),
                           notes=d.get("notes", ""),
                           progress=_upload_progress("web", time.time()))
        if folder:  # 存档目录都没建成就只留日志，提交本身已经成功了
            _archive_write(folder, d, "web", msg)
        return jsonify({"ok": True, "result": msg})
    except Exception as e:
        if folder:  # 没提交成功就别留半份存档
            shutil.rmtree(folder, ignore_errors=True)
        wlog.exception("wsubmit failed")
        return fail(e)


if __name__ == "__main__":
    import webbrowser

    idle_min = int(os.environ.get("SHJJ_IDLE_EXIT_MIN", "30"))

    def idle_watchdog():
        """页面关闭后 N 分钟没有任何 wstatus 心跳，就退出进程。"""
        while True:
            time.sleep(30)
            idle = shweb.idle_seconds()
            if idle is not None and idle > idle_min * 60:
                app.logger.info("page idle for %ds, exiting", int(idle))
                os._exit(0)

    threading.Thread(target=warmup, daemon=True).start()  # 后台预热模型，第一次点黄线不卡
    alog.info("start %s python %s", sys.platform, sys.version.split()[0])
    threading.Thread(target=idle_watchdog, daemon=True).start()
    port = int(os.environ.get("SHJJ_PORT", "8000"))
    if not os.environ.get("SHJJ_NO_BROWSER"):
        threading.Timer(1.0, webbrowser.open, [f"http://127.0.0.1:{port}"]).start()
    app.run(host="127.0.0.1", port=port, threaded=True)
