"""网页版举报（sh.122.gov.cn/jb）：手机号+短信登录、视频上传、提交。

凭证只保存在内存，不落盘。部分网络会把这个域名 DNS 指到过滤页，这里用
DoH 解析真实 IP，只覆盖本进程内该域名的解析，不改系统设置。
"""
import json
import logging
import os
import re
import socket
import threading
import time
import urllib.request

import requests

log = logging.getLogger("web")  # 日志里的 name 列直接区分网页通道（web）/ App 通道（app）
_ka_log = logging.getLogger("web.keepalive")  # 后台保活，只写文件不刷终端

HOST = "sh.122.gov.cn"
BASE = "https://" + HOST
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
    "Referer": BASE + "/jb/",
    "Origin": BASE,
    "X-Requested-With": "XMLHttpRequest",
}
COLOR_CODE = {"蓝色": "0", "黄色": "1", "黄绿": "13", "绿色": "14", "红黑": "2", "其他": "2"}

_orig_gai = socket.getaddrinfo
_dns_at = 0.0
_lock = threading.Lock()
_session = None
_info = {}
_form_url = ""  # 登录后的 save.jsp 地址，查历史要用
_pending = {}  # 手机号 -> (Session, sn, 时间)
_persist = None  # app 传进来的回调：把登录态写进 config.json
_history = {}    # 举报记录 id -> 记录，累积进 config.json
_history_persist = None
_keepalive_started = False
_last_status = 0.0  # 前端最后一次活跃（页面可见且窗口聚焦），保活据此暂停
_last_heartbeat = 0.0  # 前端最后一次心跳（页面还开着），看门狗据此退出
_ka_paused = False


def set_persist(fn):
    global _persist
    _persist = fn


def set_history_persist(fn):
    global _history_persist
    _history_persist = fn


def export_history():
    with _lock:
        return dict(_history)


def import_history(items):
    if isinstance(items, dict):
        with _lock:
            _history.update(items)


def export_state():
    with _lock:
        if not _session:
            return None
        return {"cookies": dict(_session.cookies), "phone": _info.get("phone", ""),
                "form_url": _form_url,
                "info": {k: _info.get(k) for k in ("name", "wfxw", "colors") if k in _info}}


def import_state(state):
    """启动时恢复上次的登录态。没有举报页地址就没法用，直接当未登录。"""
    global _session, _info, _form_url
    if not state or not state.get("cookies") or not state.get("form_url"):
        return
    s = _new_session()
    s.cookies.update(state["cookies"])
    with _lock:  # 违法行为/车牌颜色只在登录时从举报页解析，要一起恢复，否则重启后列表是空的
        _session, _info = s, {**(state.get("info") or {}), "phone": state.get("phone", "")}
        _form_url = state.get("form_url", "")
    _ensure_keepalive()


def _patch_dns():
    """把该域名解析到 DoH 查到的真实 IP；失败时 60 秒后再试。"""
    global _dns_at
    if time.time() - _dns_at < 60:
        return
    with _lock:
        _dns_at = time.time()
    try:
        with urllib.request.urlopen(
                "https://223.5.5.5/resolve?name=%s&type=A" % HOST, timeout=8) as r:
            j = json.load(r)
        ip = next(a["data"] for a in j["Answer"] if a["type"] == 1)
    except Exception:
        return
    socket.getaddrinfo = lambda host, port, *a, **kw: _orig_gai(
        ip if host == HOST else host, port, *a, **kw)


def _new_session():
    _patch_dns()  # 重启后从 config 恢复的会话也要先绕过 DNS 过滤，否则首个请求会撞到过滤页的假证书
    s = requests.Session()
    s.headers.update(HEADERS)
    return s


def _get(s, url, **kw):
    """GET 遇到连接错误就重新解析 IP 再试（这个域名偶尔会拒连）。"""
    global _dns_at
    for i in range(3):
        try:
            return s.get(url, **kw)
        except (requests.ConnectionError, requests.Timeout) as e:
            log.warning("GET %s failed (%s), retry %d", url, e, i + 1)
            _dns_at = 0
            _patch_dns()
            time.sleep(0.6)
    raise RuntimeError("连不上 %s，请检查网络" % HOST)


def _ensure_keepalive():
    global _keepalive_started
    if _keepalive_started:
        return
    _keepalive_started = True
    threading.Thread(target=_keepalive_loop, daemon=True).start()


def _keepalive_loop():
    """每 4 分钟摸一次举报页，别让平台把会话当成空闲踢掉。

    页面关了就不再保活（前端每 60 秒会请求一次 /api/wstatus 做心跳）。
    """
    global _form_url, _ka_paused
    while True:
        time.sleep(240)
        _patch_dns()  # 必须在 _lock 外面：_new_session 会调它，而它自己也要取 _lock
        with _lock:
            if not _session or not _form_url:
                continue
            idle = time.time() - _last_status
            s = requests.Session()
            s.headers.update(HEADERS)
            s.cookies.update(_session.cookies)
            url = _form_url
        if idle > int(os.environ.get("SHJJ_KEEPALIVE_IDLE_MIN", "20")) * 60:
            if not _ka_paused:
                _ka_log.info("keepalive paused: page inactive for %ds", int(idle))
                _ka_paused = True
            continue
        _ka_paused = False
        try:
            html = _html(_get(s, url, timeout=15))
        except Exception as e:
            _ka_log.warning("keepalive error: %s", e)
            continue
        if 'id="val3"' in html:
            info = _parse_form(html)
            with _lock:  # 旧版恢复的会话没存表单信息，顺手补上；平台改了列表也能跟上
                changed = bool(info["wfxw"]) and any(_info.get(k) != v for k, v in info.items())
                if changed:
                    _info.update(info)
            if changed and _persist:
                _persist()
            _ka_log.info("keepalive ok")
            continue
        try:
            r = _get(s, BASE + "/jb/page/default.jsp", timeout=15)
            page = _html(r)
            if 'id="val3"' in page:  # 只是页面地址过期，换一张
                with _lock:
                    _form_url = r.url
                if _persist:
                    _persist()
                _ka_log.info("keepalive refreshed form url")
                continue
            if 'id="sjh"' in page:    # 登录页 = 会话确实过期
                logout()
                if _persist:
                    _persist()
                _ka_log.info("keepalive: session expired")
        except Exception as e:
            _ka_log.warning("keepalive refresh error: %s", e)


def _html(r):
    """站点有的页面是 UTF-8（登录页/历史页）、有的是 GBK（举报表单页），自动判断。"""
    for enc in ("utf-8", "gbk"):
        try:
            return r.content.decode(enc)
        except UnicodeDecodeError:
            continue
    return r.content.decode("utf-8", "ignore")


def _sn(html):
    m = re.search(r'<input[^>]*id="sn"[^>]*>', html)
    v = re.search(r'value="([^"]*)"', m.group(0)) if m else None
    return v.group(1) if v else ""


def _parse_form(html):
    def value(vid):
        m = re.search(r'<input[^>]*id="%s"[^>]*>' % vid, html)
        v = re.search(r'value="([^"]*)"', m.group(0)) if m else None
        return v.group(1).strip() if v else ""

    def options(vid):
        m = re.search(r'<select[^>]*id="%s".*?</select>' % vid, html, re.S)
        if not m:
            return []
        return [(v, re.sub(r"\s+", " ", t).strip())
                for v, t in re.findall(r'<option value="([^"]*)"[^>]*>([^<]*)', m.group(0))]

    return {"name": value("val3"),
            "wfxw": [t for _, t in options("val2") if t],
            "colors": [{"value": v, "label": t} for v, t in options("val14") if v]}


def send_code(phone):
    if not re.fullmatch(r"1\d{10}", phone or ""):
        raise ValueError("手机号格式错误")
    _patch_dns()
    s = _new_session()
    r = _get(s, BASE + "/jb/", timeout=15)
    r.raise_for_status()
    sn = _sn(r.text)
    log.info("sendMsg prep: GET /jb/ status=%s sn=%s", r.status_code, bool(sn))
    if not sn:
        raise RuntimeError("获取登录页失败（拿到的是过滤页或登录页异常）")
    r = s.post(BASE + "/jb/sendMsg", data={"sjhm": phone, "code": "1"}, timeout=15)
    log.info("sendMsg: POST /jb/sendMsg %s %s", r.status_code, (r.text or "")[:120])
    if r.status_code != 200:
        raise RuntimeError("发送验证码失败：HTTP %d" % r.status_code)
    with _lock:
        for k in [k for k, v in _pending.items() if time.time() - v[2] > 600]:
            _pending.pop(k, None)
        _pending[phone] = (s, sn, time.time())


def login(phone, code):
    with _lock:
        item = _pending.get(phone)
    if not item:
        raise RuntimeError("请先获取验证码")
    s, sn, _ = item
    r = s.post(BASE + "/jb/jy", data={"val17": code, "code": "1", "sjhm": phone},
               timeout=15)
    log.info("jy: POST /jb/jy %s %s", r.status_code, (r.text or "")[:160])
    try:
        j = r.json()
    except Exception:
        j = None
    if isinstance(j, dict):
        j = [j]
    if not (isinstance(j, list) and j and str(j[0].get("zt")) == "1"):
        raise RuntimeError("验证码错误或已过期")
    r = s.post(BASE + "/jb/check", timeout=20, data={
        "sn": sn, "keyVal": "", "u": "", "ll": "0", "sjh": phone, "yzm": code})
    html = _html(r)
    log.info("check: POST /jb/check %s %s form=%s len=%d body=%s",
             r.status_code, r.url, 'id="val3"' in html, len(html), html[:160])
    if 'id="val3"' not in html:
        # 成功后服务端返回 <script>window.location.href='/jb/page/save.jsp?s=...'</script>
        m = re.search(r"location\.href=['\"]([^'\"]+)['\"]", html)
        if m:
            nxt = requests.compat.urljoin(BASE + "/jb/", m.group(1))
            r2 = _get(s, nxt, timeout=15)
            html = _html(r2)
            global _form_url
            _form_url = r2.url
            log.info("check follow: GET /jb/page/save.jsp %s form=%s len=%d url=%s",
                     r2.status_code, 'id="val3"' in html, len(html), r2.url)
    if 'id="val3"' not in html:
        raise RuntimeError("登录失败：未进入举报页（HTTP %d）" % r.status_code)
    info = _parse_form(html)
    info["phone"] = phone
    global _session, _info, _last_status, _last_heartbeat
    with _lock:
        _session, _info = s, info
        _pending.pop(phone, None)
    _last_status = _last_heartbeat = time.time()  # 刚登录，算一次活跃
    _ensure_keepalive()
    if _persist:
        _persist()
    return {"name": info["name"], "phone": phone,
            "wfxw": info["wfxw"], "colors": info["colors"]}


def idle_seconds():
    """距离前端最后一次心跳的秒数；页面从没打开过时返回 None。"""
    with _lock:
        return (time.time() - _last_heartbeat) if _last_heartbeat else None


def status(active=False):
    global _last_status, _last_heartbeat
    now = time.time()
    _last_heartbeat = now
    if active:
        _last_status = now
    with _lock:
        return {"logged_in": _session is not None, "phone": _info.get("phone", ""),
                "name": _info.get("name", ""), "wfxw": _info.get("wfxw", []),
                "colors": _info.get("colors", [])}


def logout():
    global _session, _info
    with _lock:
        _session, _info = None, {}


def history(page=1, start="", end=""):
    """查询本账号已提交的举报记录；start/end 为 YYYY-MM-DD，留空则最近半年。"""
    with _lock:
        s, url = _session, _form_url
    if not s:
        raise RuntimeError("请先登录网页版")
    if not url:
        raise RuntimeError("登录信息不完整，请重新登录")
    html = _html(_get(s, url, timeout=20))
    if 'id="val3"' not in html:
        logout()
        if _persist:
            _persist()
        raise RuntimeError("登录已过期，请重新登录")

    def value(vid):
        m = re.search(r'<input[^>]*id="%s"[^>]*>' % vid, html)
        v = re.search(r'value="([^"]*)"', m.group(0)) if m else None
        return v.group(1) if v else ""

    def day(s):
        s = (s or "").strip()
        return s if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s) else ""

    end = day(end) or time.strftime("%Y-%m-%d")
    start = day(start) or time.strftime(
        "%Y-%m-%d", time.localtime(time.mktime(time.strptime(end, "%Y-%m-%d"))
                                   - 180 * 86400))
    if start > end:
        raise ValueError("开始日期不能晚于结束日期")

    r = s.post(BASE + "/jb/spjbDetailquery", timeout=25, data={
        "q1": value("val3"), "q2": value("val4"),
        "q3": start, "q4": end,
        "currpage": max(1, int(page or 1))})
    try:
        j = r.json()
    except Exception:
        raise RuntimeError("查询失败：登录可能已过期，请重新登录")
    if isinstance(j, dict):
        j = [j]
    if not j or str(j[0].get("zt")) != "1":
        raise RuntimeError(str((j or [{}])[0].get("check") or "查询失败"))
    items = []
    for x in (j[0].get("list") or []):
        rec = {
            "id": str(x.get("id") or (x.get("jbsjmc", "") + x.get("wfsjmc", "")
                                      + x.get("wfdd", ""))),
            "time": x.get("wfsjmc", ""), "place": x.get("wfdd", ""),
            "wfxw": x.get("wfxw", ""), "reported": x.get("jbsjmc", ""),
            "status": x.get("zt", ""), "result": x.get("shjg", ""),
            "note": x.get("bz", ""),
        }
        items.append(rec)
        with _lock:
            _history[rec["id"]] = rec
    if _history_persist:
        _history_persist()
    total = j[0].get("total", len(items))
    log.info("history: POST /jb/spjbDetailquery total=%s page=%s %s~%s items=%d",
             total, page, start, end, len(items))
    return {"total": total, "page": max(1, int(page or 1)), "items": items,
            "start": start, "end": end}


def roads(q, xzqh=""):
    """举报页「违法地点」的下拉候选。平台只认这里返回的 dlmcnew（如「黄浦-南京东路/福建中路」），
    自由文本会被打回「违法地址未找到」。查询词只能是汉字，按去掉区名后的路名做子串匹配。

    xzqh 是行政区划代码（如 310112），给了就只留这个区的；区界上的路可能登记在邻区，筛空了就不筛。"""
    with _lock:
        s = _session
    if not s:
        raise RuntimeError("请先登录网页版")
    q = "".join(re.findall(r"[一-龥]", q or ""))
    if len(q) < 2:
        return []
    r = s.post(BASE + "/jb/query", data={"data_val": q}, timeout=15)
    try:
        j = r.json()[0]
    except Exception:
        raise RuntimeError("查询网页平台道路失败，可能登录已过期")
    if str(j.get("zt")) != "1":
        raise RuntimeError(str(j.get("rets") or "查询网页平台道路失败"))
    rets = j.get("rets") or []
    if xzqh:
        rets = [x for x in rets if x.get("xzqh") == xzqh] or rets
    log.info("roads: POST /jb/query q=%s xzqh=%s hits=%d/%d", q, xzqh, len(rets),
             len(j.get("rets") or []))
    return [x["dlmcnew"] for x in rets]


def submit(clip_path, *, idno, name, when, address, wfxw, color, plate, jz_plate,
           notes="", progress=None):
    with _lock:
        s, info = _session, dict(_info)
    if not s:
        raise RuntimeError("请先登录网页版")
    idno = (idno or "").strip().upper()
    name = (name or "").strip()
    plate = (plate or "").strip().upper()
    jz_plate = (jz_plate or "").strip().upper()
    if not re.fullmatch(r"\d{17}[\dX]", idno):
        raise ValueError("身份证号格式错误")
    if not re.fullmatch(r"[一-龥·]{2,64}", name):
        raise ValueError("举报人姓名需为中文")
    if len(plate) < 6 or len(plate) > 8 or not re.fullmatch(r"[一-龥][A-Z0-9]+",
                                                           plate):
        raise ValueError("被举报车牌格式错误")
    if len(jz_plate) < 6 or len(jz_plate) > 8 or not re.fullmatch(
            r"[一-龥][A-Z0-9]+", jz_plate):
        raise ValueError("举证车牌格式错误")
    if not address or len(address) > 64:
        raise ValueError("违法地址长度需在 1~64 字")
    if info.get("wfxw") and wfxw not in info["wfxw"]:  # 还没拿到列表时不拦，交给平台判断
        raise ValueError("违法行为不在网页平台的可选列表里")
    when = when.replace("T", " ").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", when):
        when += ":00"
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", when):
        raise ValueError("违法时间格式错误")
    # 先查道路库，别等视频传完才被「违法地址未找到」打回
    if address not in roads(address.split("-", 1)[-1]):
        raise ValueError("违法地址「%s」不在网页平台的道路列表里，请输入路名后从候选里选一条" % address)

    from shjj_report import upload_video
    t0 = time.time()
    log.info("[1/3] POST /jb/S 获取签名… %s %s", plate, address)
    r = _get(s, BASE + "/jb/S", timeout=15)
    try:
        signature = r.json()["result"]
    except Exception:
        raise RuntimeError("获取上传签名失败，可能登录已过期")
    log.info("[2/3] 上传视频 %.1f MB…", os.path.getsize(clip_path) / 1e6)
    file_id, _url = upload_video(clip_path, signature, web=True, progress=progress)
    log.info("[3/3] POST /jb/save 提交举报（视频 fileId=%s，%.0fs）…",
             file_id, time.time() - t0)
    r = s.post(BASE + "/jb/save", timeout=180, data={
        "val0": when, "val111": address, "val2": wfxw,
        "val3": name, "val4": info.get("phone", ""), "val6": file_id,
        "val9": idno, "val12": plate[:1], "val13": plate[1:],
        "val14": COLOR_CODE.get(color, "2"),
        "val21": jz_plate[:1], "val22": jz_plate[1:], "val23": notes or "",
    })
    try:
        res = r.json()
    except Exception:
        logout()
        if _persist:
            _persist()
        raise RuntimeError("提交失败：登录可能已过期，请重新登录")
    if isinstance(res, dict):
        res = [res]
    if not isinstance(res, list) or not res:
        raise RuntimeError("提交返回异常：%s" % str(res)[:200])
    if str(res[0].get("zt")) != "1":
        raise RuntimeError(str(res[0].get("rets") or "提交失败"))
    log.info("提交成功（共 %.0fs）：%s", time.time() - t0, res[0].get("rets"))
    if _persist:
        _persist()  # cookie 可能被服务端刷新
    return str(res[0].get("rets") or "提交成功")
