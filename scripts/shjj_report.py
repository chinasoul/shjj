#!/usr/bin/env python3
"""上海交警「违法视频举报」PC 端提交工具。

流程（与随申办 App 原生 ReportInputActivity 一致）：
  keygen -> reportCode/getSignature -> 腾讯云 VOD 上传 -> /policeItem/report/do

鉴权用随申办 WebView 里的 CASTGC（TGT）cookie，可用 --pull-tgt 从 adb 设备读取。
"""
import argparse
import base64
import json
import logging
import os
import random
import re
import shlex
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import urllib.parse

import requests
from cryptography.hazmat.primitives import padding, serialization
from cryptography.hazmat.primitives.asymmetric import padding as apad
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from qcloud_cos import CosConfig, CosS3Client

APPS = "https://apps.eshimin.com"
KEYGEN = "https://api.eshimin.com/api/rsa/keygen"
KEYGEN_APPS = "https://apps.eshimin.com/policeItem/rsa/keygen"  # ce 封装用这套
IV = b"E08ADE2699714B87"
LOGIN_URL = "https://api.eshimin.com/api/security/account/newcas_login"
CAPTCHA_URL = "https://api.eshimin.com/api/v5/account/newgetvalidcodeByEnvelope"
ANONYMOUS_ID = os.urandom(8).hex()  # 设备匿名 ID；app.py 启动时用 config.json 里固定的那个覆盖
PKG = "mobi.w3studio.apps.android.shsmy.phone"
COOKIES_PATH = f"/data/data/{PKG}/app_webview/Default/Cookies"
ADB = "adb"  # 可在设置里改成完整路径

# UA 用的机型信息：优先 adb 真机，其次上次保存的，最后从池子里随机挑一个
_UA_PROFILE_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                ".ua_profile.json")
_FALLBACK_PROFILE = {
    "brand": "Android", "model": "Android", "android": "14",
    "build": "UKQ1.230804.001", "width": "1080", "height": "2400",
    "version": "8.2.2", "webview": "131.0.6778.260",
}
_PROFILE_POOL = [
    {"brand": "Xiaomi", "model": "2211133C", "android": "15", "build": "AQ3A.240912.001",
     "width": "1080", "height": "2252", "version": "8.2.2", "webview": "131.0.6778.260"},
    {"brand": "Xiaomi", "model": "23127PN0CC", "android": "14", "build": "UKQ1.230804.001",
     "width": "1200", "height": "2670", "version": "8.2.2", "webview": "131.0.6778.260"},
    {"brand": "HUAWEI", "model": "ALN-AL00", "android": "12", "build": "HUAWEIALN-AL00",
     "width": "1260", "height": "2720", "version": "8.2.2", "webview": "130.0.6723.106"},
    {"brand": "OPPO", "model": "PHB110", "android": "14", "build": "UKQ1.230924.001",
     "width": "1240", "height": "2772", "version": "8.2.2", "webview": "130.0.6723.106"},
    {"brand": "vivo", "model": "V2309A", "android": "14", "build": "UP1A.231005.007",
     "width": "1260", "height": "2800", "version": "8.2.2", "webview": "129.0.6668.100"},
    {"brand": "HONOR", "model": "PGT-AN10", "android": "14", "build": "HONORPGT-AN10",
     "width": "1224", "height": "2700", "version": "8.2.2", "webview": "129.0.6668.100"},
    {"brand": "samsung", "model": "SM-S9180", "android": "14", "build": "UP1A.231005.007",
     "width": "1440", "height": "3088", "version": "8.2.2", "webview": "128.0.6613.127"},
    {"brand": "OnePlus", "model": "PJD110", "android": "14", "build": "UKQ1.230924.001",
     "width": "1264", "height": "2780", "version": "8.2.2", "webview": "131.0.6778.260"},
    {"brand": "realme", "model": "RMX3888", "android": "14", "build": "UKQ1.230924.001",
     "width": "1264", "height": "2780", "version": "8.2.2", "webview": "128.0.6613.127"},
    {"brand": "Xiaomi", "model": "23049RAD8C", "android": "14", "build": "UKQ1.230804.001",
     "width": "1220", "height": "2712", "version": "8.2.2", "webview": "127.0.6533.103"},
]
_UA_CACHE = {}
_UA_FAIL_AT = 0.0
_RANDOM_PROFILE = None
_AUTO_PROFILE = None


def set_adb(path):
    global ADB
    ADB = (path or "").strip().strip('"').strip("'") or "adb"


def set_anonymous_id(v):
    global ANONYMOUS_ID
    ANONYMOUS_ID = v


def _su(serial, cmd, timeout=20):
    """以 root 在设备上执行命令。stderr 单独接：混进二进制会让 sqlite 报 malformed。"""
    try:
        p = subprocess.run(
            [ADB, "-s", serial, "exec-out", "su -c " + shlex.quote(cmd)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"读取失败：设备 {timeout}s 没响应，检查 adb 连接和 su 授权")
    if p.returncode != 0:
        raise RuntimeError("读取失败（需要 root 并授权 shell 使用 su）："
                           + p.stderr.decode(errors="ignore").strip())
    return p.stdout


def _pull_file(serial, remote, local):
    """用 adb pull 取文件。cat 经过 su 可能走 pty，把 \\n 变成 \\r\\n，字节数就对不上。"""
    tmp = f"/data/local/tmp/shjj_{os.getpid()}_{os.path.basename(remote)}"
    _su(serial, f"cp {remote} {tmp} && chmod 644 {tmp}")
    try:
        try:
            p = subprocess.run([ADB, "-s", serial, "pull", tmp, local],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        except subprocess.TimeoutExpired:
            raise RuntimeError("adb pull 超时：设备 120s 没响应，检查 adb 连接")
        if p.returncode != 0:
            raise RuntimeError("adb pull 失败：" + p.stderr.decode(errors="ignore").strip())
    finally:
        try:
            _su(serial, f"rm -f {tmp}")
        except RuntimeError:
            pass


def _has_sqlite(serial):
    try:
        return bool(_su(serial, "command -v sqlite3").strip())
    except RuntimeError:
        return False


def _device_sqlite_tgt(serial):
    """让设备上的 sqlite3 直接查：SQLite 自己处理 WAL 和锁，不会读到撕裂的页。"""
    sql = ("select value from cookies where name='TGT' and value<>'' "
           "and host_key in ('apps.eshimin.com','api.eshimin.com','.eshimin.com','eshimin.com') "
           "order by last_access_utc desc limit 1")
    return _su(serial, f"sqlite3 {COOKIES_PATH} {shlex.quote(sql)}"
                ).decode(errors="ignore").strip() or None


def _query_tgt(path):
    db = sqlite3.connect(path)
    try:
        # host_key 可能是 apps.eshimin.com，也可能是 .eshimin.com；
        # 用等值匹配走 (host_key,name,path) 索引，避免全表扫描碰到坏页
        rows = db.execute(
            "select value from cookies where name='TGT' and value<>'' "
            "and host_key in ('apps.eshimin.com','api.eshimin.com','.eshimin.com','eshimin.com') "
            "order by last_access_utc desc").fetchall()
        return rows[0][0].strip() if rows else None
    finally:
        db.close()


def _device_size(serial, path):
    try:
        out = _su(serial, f"stat -c %s {path}").decode(errors="ignore").strip()
    except RuntimeError:
        return None
    return int(out) if out.isdigit() else None


def _copy_tgt_db(serial):
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "Cookies")
    _pull_file(serial, COOKIES_PATH, path)
    if os.path.getsize(path) == 0:
        shutil.rmtree(tmp, ignore_errors=True)
        raise RuntimeError("读取失败：Cookies 库为空，设备可能未 root")
    size = _device_size(serial, COOKIES_PATH)
    if size is not None and os.path.getsize(path) != size:
        shutil.rmtree(tmp, ignore_errors=True)
        raise RuntimeError(f"拷贝不完整：设备 {size} 字节，本地 {os.path.getsize(path)} 字节")
    # Cookies 可能是 WAL 或回滚日志模式，主库和 -wal/-journal 一起拷，避免读到半写状态
    for suffix in ("-wal", "-journal"):
        try:
            _pull_file(serial, COOKIES_PATH + suffix, path + suffix)
        except RuntimeError:
            pass
    return tmp, path


def list_devices():
    """列出已连接的 adb 设备及型号等基本信息。"""
    try:
        out = subprocess.run([ADB, "devices"], capture_output=True,
                             encoding="utf-8", errors="replace", timeout=10).stdout
    except Exception as e:
        raise RuntimeError(f"adb 不可用：{e}")
    devices = []
    for ln in out.splitlines()[1:]:
        parts = ln.split()
        if len(parts) < 2 or parts[1] != "device":
            continue
        serial = parts[0]
        info = {"serial": serial, "brand": "", "model": "", "android": ""}
        try:
            p = subprocess.run(
                [ADB, "-s", serial, "shell",
                 "getprop ro.product.brand; getprop ro.product.model; "
                 "getprop ro.build.version.release"],
                capture_output=True, encoding="utf-8", errors="replace", timeout=10)
            lines = p.stdout.splitlines()
            for i, key in enumerate(("brand", "model", "android")):
                if i < len(lines):
                    info[key] = lines[i].strip()
        except Exception:
            pass
        devices.append(info)
    return devices


def _adb_profile(serial=None):
    """从 adb 设备读 UA 需要的机型信息；没有设备/读不到返回 None。"""
    global _UA_FAIL_AT
    if serial is None:
        if time.time() - _UA_FAIL_AT < 30:
            return None
        try:
            devs = list_devices()
        except Exception:
            _UA_FAIL_AT = time.time()
            return None
        if not devs:
            _UA_FAIL_AT = time.time()
            return None
        serial = devs[0]["serial"]
    if serial in _UA_CACHE:
        return _UA_CACHE[serial]
    cmd = (
        "echo B=$(getprop ro.product.brand); "
        "echo M=$(getprop ro.product.model); "
        "echo A=$(getprop ro.build.version.release); "
        "echo I=$(getprop ro.build.id); "
        "echo S=$(wm size | head -1); "
        f"echo V=$(dumpsys package {PKG} | grep -m1 versionName); "
        "echo W=$(dumpsys webviewupdate | grep -m1 'Current WebView package')"
    )
    try:
        p = subprocess.run([ADB, "-s", serial, "shell", cmd],
                           capture_output=True, encoding="utf-8", errors="replace", timeout=15)
    except Exception:
        return None
    raw = {}
    for line in p.stdout.splitlines():
        line = line.strip()
        if len(line) >= 2 and line[1] == "=" and line[0] in "BMAISVW":
            raw[line[0]] = line[2:].strip()
    info = {}
    if raw.get("B"): info["brand"] = raw["B"]
    if raw.get("M"): info["model"] = raw["M"]
    if raw.get("A"): info["android"] = raw["A"]
    if raw.get("I"): info["build"] = raw["I"]
    m = re.search(r"(\d+)x(\d+)", raw.get("S", ""))
    if m:
        info["width"], info["height"] = m.group(1), m.group(2)
    m = re.search(r"versionName=([^\s]+)", raw.get("V", ""))
    if m:
        info["version"] = m.group(1)
    m = re.findall(r"\([^()]*,\s*([^()]+)\)", raw.get("W", ""))
    if m:
        info["webview"] = m[-1].strip()
    if len(info) < 3:
        return None
    _UA_CACHE[serial] = info
    return info


def _load_saved_profile():
    try:
        with open(_UA_PROFILE_PATH, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and d.get("model"):
            return d
    except Exception:
        pass
    return None


def _save_profile(prof):
    try:
        with open(_UA_PROFILE_PATH, "w", encoding="utf-8") as f:
            json.dump(prof, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def device_profile(serial=None):
    global _RANDOM_PROFILE, _AUTO_PROFILE
    if serial is None and _AUTO_PROFILE is not None:
        return dict(_AUTO_PROFILE)
    prof = _adb_profile(serial)
    if prof:
        merged = dict(_FALLBACK_PROFILE)
        merged.update(prof)
        _save_profile(merged)
        _AUTO_PROFILE = merged
        return dict(merged)
    saved = _load_saved_profile()
    if saved:
        merged = dict(_FALLBACK_PROFILE)
        merged.update(saved)
        if serial is None:
            _AUTO_PROFILE = merged
        return dict(merged)
    if _RANDOM_PROFILE is None:
        _RANDOM_PROFILE = dict(random.choice(_PROFILE_POOL))
        _save_profile(_RANDOM_PROFILE)
    if serial is None:
        _AUTO_PROFILE = dict(_RANDOM_PROFILE)
    return dict(_RANDOM_PROFILE)


def refresh_device_profile(serial=None):
    """adb 连上后强制刷新 UA 机型信息。"""
    global _AUTO_PROFILE
    _AUTO_PROFILE = None
    return device_profile(serial)


def app_user_agent(serial=None):
    p = device_profile(serial)
    return (f"OS/Android:{p['android']} Brand/{p['brand']}:{p['model']} "
            f"Display/{p['width']}*{p['height']} EshiminApp/{p['version']}")


def h5_user_agent(serial=None):
    p = device_profile(serial)
    return (f"Mozilla/5.0 (Linux; Android {p['android']}; {p['model']} "
            f"Build/{p['build']}; wv) AppleWebKit/537.36 (KHTML, like Gecko) "
            f"Version/4.0 Chrome/{p['webview']} Mobile Safari/537.36  "
            f"OS/Android:{p['android']} Brand/{p['brand']}:{p['model']} "
            f"Display/{p['width']}*{p['height']} EshiminApp/{p['version']} smyapp/EshiminApp")


def _copy_tgt(serial):
    err = None
    for _ in range(2):
        # 先停掉 App：它正在写库时拷出来是撕裂的页，sqlite 会报 malformed
        try:
            _su(serial, f"am force-stop {PKG}")
            time.sleep(0.5)
        except RuntimeError:
            pass
        try:
            tmp, path = _copy_tgt_db(serial)
            try:
                return _query_tgt(path)
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
        except (RuntimeError, sqlite3.DatabaseError) as e:
            err = e
    raise RuntimeError(f"Cookies 库读取失败：{err}")


def pull_tgt(serial):
    """从设备 WebView Cookies 库读取 eshimin 的 TGT（需要设备已 root 且 shell 被授权 su）。"""
    if _has_sqlite(serial):
        try:
            return _device_sqlite_tgt(serial)  # 首选：设备上直接查，一致性最好
        except RuntimeError:
            pass  # sqlite3 查不了，退回拷库
    return _copy_tgt(serial)


def keygen(base=KEYGEN):
    """H5 有两条封装：oe 用 api.eshimin.com/api/rsa/keygen，
    ce（history 等）用 apps.eshimin.com/policeItem/rsa/keygen，密钥不通用。"""
    v = "0" + "".join(str(random.randint(0, 9)) for _ in range(16))
    r = requests.post(base, data={"v": v}, timeout=20, headers={
        "Origin": APPS, "Referer": APPS + "/", "X-Requested-With": PKG,
        "User-Agent": h5_user_agent(),
    })
    j = r.json()
    if j.get("code") != 200:
        raise RuntimeError(f"keygen failed: {j}")
    return j["data"]["public_key"], j["data"]["expire_time"]


def aes_encrypt(key, text):
    p = padding.PKCS7(128).padder()
    ct = p.update(text.encode()) + p.finalize()
    c = Cipher(algorithms.AES(key.encode()), modes.CBC(IV)).encryptor()
    return (c.update(ct) + c.finalize()).hex()


def aes_decrypt(key, b64):
    ct = base64.b64decode(b64)
    d = Cipher(algorithms.AES(key.encode()), modes.CBC(IV)).decryptor()
    pt = d.update(ct) + d.finalize()
    u = padding.PKCS7(128).unpadder()
    return (u.update(pt) + u.finalize()).decode()


def encrypted_form(payload, pub_b64, expire_time):
    key = os.urandom(8).hex()
    pub = serialization.load_der_public_key(base64.b64decode(pub_b64))
    data = base64.b64encode(pub.encrypt(
        json.dumps({"aes_key": key}, separators=(",", ":")).encode(),
        apad.PKCS1v15())).decode()
    return {"content": aes_encrypt(key, payload), "data": data,
            "expire_time": expire_time}, key


def api(tgt, pub, expire_time, path, payload="{}", ua="okhttp/4.9.0"):
    form, key = encrypted_form(payload, pub, expire_time)
    r = requests.post(APPS + path, data=form, timeout=30, headers={
        "CASTGC": tgt, "Content-Type": "application/x-www-form-urlencoded",
        "referer": APPS, "origin": APPS, "User-Agent": ua,
    })
    j = r.json()
    if not j.get("data"):
        raise RuntimeError(f"{path} failed: {j}")
    inner = json.loads(aes_decrypt(key, j["data"]))
    if str(inner.get("code")) != "0000":
        raise RuntimeError(f"{path} business error: {inner}")
    return inner["data"]


def _api_data(tgt, path, payload, keygen_base):
    """和 api() 一样，只把 code!=0000 时解析出来的 data 也一并返回。

    这两条查询类接口成功时走 200+data、失败时走 code 500+msg，跟提交接口的 0000 规则不同。
    """
    pub, exp = keygen(keygen_base)
    form, key = encrypted_form(json.dumps(payload, separators=(",", ":")), pub, exp)
    r = requests.post(APPS + path, data=form, timeout=30, headers={
        "CASTGC": tgt, "Content-Type": "application/x-www-form-urlencoded",
        "referer": APPS, "origin": APPS, "User-Agent": h5_user_agent(),
    })
    j = r.json()
    if not j.get("data"):
        raise RuntimeError(f"{path} failed: {j.get('msg') or j}")
    inner = json.loads(aes_decrypt(key, j["data"]))
    if inner.get("data"):
        return inner["data"]
    raise RuntimeError(f"{path} business error: {inner.get('msg') or inner}")


def history_stat(tgt, start, end, lx="1"):
    """举报统计，与 H5 reportHistory 一致：lx=1 按举报统计，lx=2 按审核统计。

    密钥必须用 /policeItem/rsa/keygen（ce 封装），换 api.eshimin.com 那套会报密钥过期。
    """
    return _api_data(tgt, "/policeItem/report/history",
                     {"shsjq": start, "shsjz": end, "lx": str(lx)}, KEYGEN_APPS)


# H5「历史举报」三个 tab 对应的 sjlx：已采纳 2 / 未采纳 3 / 审核中 1
HISTORY_TABS = {"已采纳": "2", "未采纳": "3", "审核中": "1"}


def history_list(tgt, sjlx="2", pageno=1, page_size=20):
    """逐条举报记录（H5 /smykeyMoveCar/moveCar/lsjbcx）。

    sjlx 见 HISTORY_TABS；用 api.eshimin.com 那套 keygen。
    """
    return _api_data(tgt, "/smykeyMoveCar/moveCar/lsjbcx",
                     {"pageSize": str(page_size), "sjlx": str(sjlx),
                      "pageno": str(pageno)}, KEYGEN)


def plate_violations(tgt, plate, pageno=1, hpzl=None):
    """按车牌查上海交警违法记录（jdcwfxx，不要求车辆绑定到账号）。

    接口每页固定 10 条；只覆盖上海本地车牌。首次按车牌长度试 02/01 或 52/51，
    后续页带上一次返回的 hpzl。
    """
    plate = re.sub(r"\s+", "", plate or "").upper()
    if not re.match(r"^沪[A-Z][A-Z0-9]{5,6}$", plate):
        raise ValueError("车牌格式不对")
    hpzls = [hpzl] if hpzl else (("52", "51") if len(plate) == 8 else ("02", "01"))
    for h in hpzls:
        try:
            d = _api_data(tgt, "/smykeyMoveCar/moveCar/jdcwfxx",
                          {"sjlx": "1", "pageno": str(pageno),
                           "hpzl": h, "hphm": plate}, KEYGEN)
        except RuntimeError as e:
            if "暂未查询到" in str(e):
                if hpzl:
                    return {"vios": [], "pageNo": pageno, "pagecount": 0,
                            "count": 0, "hpzl": h}
                continue
            raise
        return {"vios": d.get("vios") or [], "pageNo": d.get("pageNo"),
                "pagecount": d.get("pagecount"), "count": d.get("count"), "hpzl": h}
    return {"vios": [], "pageNo": pageno, "pagecount": 0, "count": 0, "hpzl": hpzls[0]}


def java_url_encode(s):
    """和 Java URLEncoder.encode(s, "utf-8") 对齐：空格变 +，~ 也要编码。"""
    return urllib.parse.quote_plus(s, safe="*").replace("~", "%7E")


def _envelope_request(url, payload, headers, keygen_base=KEYGEN):
    for attempt in range(2):
        pub, exp = keygen(keygen_base)
        form, key = encrypted_form(json.dumps(payload, separators=(",", ":"), ensure_ascii=False),
                                   pub, exp)
        r = requests.post(url, data=form, timeout=30, headers=headers)
        j = r.json()
        if j.get("data"):
            return json.loads(aes_decrypt(key, j["data"]))
        # 公钥过期是外层明文 {"msg":"密钥已过期,请重新获取","success":203}，换一把重试一次
        if attempt == 0 and str(j.get("success")) == "203":
            continue
        raise RuntimeError(f"{url} failed: {j.get('msg') or j}")


def _app_headers(tgt=""):
    p = device_profile()  # 版本号和 UA 取自同一份机型信息，不能前后矛盾
    return {
        "User-Agent": app_user_agent(),
        "system-version": p["android"],
        "eshimin-version": p["version"],
        "anonymousId": ANONYMOUS_ID,
        "CASTGC": tgt,
        "Content-Type": "application/x-www-form-urlencoded",
    }


def get_captcha():
    """获取图形验证码图片和 uuid（imgFlag=True，和 App 正常模式一致）。"""
    inner = _envelope_request(CAPTCHA_URL, {"imgFlag": True}, _app_headers())
    if str(inner.get("code")) != "200":
        raise RuntimeError(inner.get("msg") or "获取验证码失败")
    return inner


def login(username, password, code="", uuid=""):
    """随申办账号密码登录，返回解密后的业务 JSON。

    成功：code == "0000"，data.CASTGC.value 就是 TGT；
    需要图形验证码：needCode == "1"。
    """
    payload = {
        "username": username,
        "code": code,
        "uuid": uuid,
        "password": java_url_encode(password),
    }
    return _envelope_request(LOGIN_URL, payload, _app_headers())


def _basic_info(tgt, username):
    """随申办个人信息页请求（需要 username）。"""
    pub, exp = keygen()
    payload = json.dumps({"username": username}, separators=(",", ":"), ensure_ascii=False)
    form, key = encrypted_form(payload, pub, exp)
    r = requests.post("https://api.eshimin.com/api/v5/account/basicInfo", data=form,
                      timeout=30, headers=_app_headers(tgt))
    j = r.json()
    if not j.get("data"):
        raise RuntimeError(j.get("msg") or "basicInfo failed")
    inner = json.loads(aes_decrypt(key, j["data"]))
    if inner.get("success"):
        return inner
    raise RuntimeError(inner.get("msg") or "basicInfo failed")


def _check_tgt_light(tgt):
    """轻量校验 TGT：basicInfo 不带 username 时，有效 TGT 会报“手机号或用户名不能为空”，
    无效/过期 TGT 会报“tgt_username不能为空”。"""
    pub, exp = keygen()
    form, key = encrypted_form("{}", pub, exp)
    r = requests.post("https://api.eshimin.com/api/v5/account/basicInfo", data=form,
                      timeout=10, headers=_app_headers(tgt))
    j = r.json()
    if not j.get("data"):
        raise RuntimeError(j.get("msg") or "basicInfo failed")
    inner = json.loads(aes_decrypt(key, j["data"]))
    msg = inner.get("msg") or ""
    if "手机号或用户名不能为空" in msg:
        return True
    raise RuntimeError(msg or inner)


def check_tgt(tgt, username=None):
    """验证 TGT 是否有效；无效会抛异常。

    有 username 时用随申办个人信息页 basicInfo；没有（比如 adb 读到的 TGT）时
    用不带 username 的 basicInfo 轻量校验。reportCode 不校验 TGT，不能用。
    """
    if username:
        try:
            _basic_info(tgt, username)
            return True
        except Exception as e:
            # TGT 本身无效就不用再查历史举报页了
            if any(k in str(e) for k in ("tgt_username", "过期", "登录", "失效")):
                raise
        history_list(tgt, HISTORY_TABS["审核中"], 1, 1)
        return True
    _check_tgt_light(tgt)
    return True


def upload_video(path, signature, web=False, progress=None):
    """progress(已传字节, 总字节) 会在分片上传时被多个线程回调。"""
    name = os.path.basename(path)
    size = os.path.getsize(path)
    ext = os.path.splitext(name)[1].lstrip(".").lower() or "mp4"
    body = {"signature": signature, "videoName": name,
            "videoType": ext, "videoSize": size,
            "clientReportId": "independence_android",
            "clientVersion": "1.1.18.0"}
    if web:  # 网页版把文件直传到 VOD，不带 App 客户端的标识
        body["uploadFromWeb"] = True
    r = requests.post("https://vod2.qcloud.com/v3/index.php?Action=ApplyUploadUGC",
                      json=body, timeout=30)
    j = r.json()
    if j.get("code") != 0:
        raise RuntimeError(f"ApplyUploadUGC failed: {j}")
    d = j["data"]
    cert = d["tempCertificate"]
    cfg = CosConfig(Region=d["storageRegionV5"], SecretId=cert["secretId"],
                    SecretKey=cert["secretKey"], Token=cert["token"], Scheme="https")
    # 腾讯云现在两个通道都返回 video.storagePath，bucket 必须带 storageAppId
    bucket = f"{d['storageBucket']}-{d['storageAppId']}"
    key = d["video"]["storagePath"]
    CosS3Client(cfg).upload_file(
        Bucket=bucket, Key=key.lstrip("/"),
        LocalFilePath=path, PartSize=1, MAXThread=5, progress_callback=progress)
    r = requests.post("https://vod2.qcloud.com/v3/index.php?Action=CommitUploadUGC",
                      json={"signature": signature,
                            "clientReportId": "independence_android",
                            "clientVersion": "1.1.18.0",
                            "vodSessionKey": d["vodSessionKey"]}, timeout=60)
    j = r.json()
    if j.get("code") != 0:
        raise RuntimeError(f"CommitUploadUGC failed: {j}")
    return j["data"]["fileId"], j["data"]["video"]["url"]


def main():
    ap = argparse.ArgumentParser(description="上海交警违法视频举报 PC 端提交")
    ap.add_argument("--tgt", help="随申办 CASTGC（TGT-...）")
    ap.add_argument("--pull-tgt", action="store_true", help="用 adb 从设备读取 TGT")
    ap.add_argument("--serial", default="2234577e", help="adb 设备序列号")
    ap.add_argument("--video", required=True, help="视频文件路径")
    ap.add_argument("--address", help="违法地址文字，如：祥科路 炬芯研发大楼A栋")
    ap.add_argument("--address-file", help="pick_address.py 生成的 address.json")
    ap.add_argument("--lng", default="", help="经度（GaoDeX）")
    ap.add_argument("--lat", default="", help="纬度（GaoDeY）")
    ap.add_argument("--roadlist", help="直接传 H5 返回的地址 JSON（覆盖 --address/--lng/--lat）")
    ap.add_argument("--time", default=time.strftime("%Y-%m-%d %H:%M"),
                    help="违法时间 yyyy-MM-dd HH:mm")
    ap.add_argument("--wfxw", help="违法行为 DMMS；缺省用 reportCode 第一条")
    ap.add_argument("--plate", default="沪A12345", help="号牌号码，含省份简称")
    ap.add_argument("--color", default="蓝色",
                    choices=["蓝色", "黄色", "绿色", "黄绿", "红黑", "其他"])
    ap.add_argument("--notes", default="", help="备注说明")
    ap.add_argument("--dry-run", action="store_true",
                    help="只取签名、不上传视频、不提交")
    args = ap.parse_args()

    if args.address_file:
        with open(args.address_file, encoding="utf-8") as f:
            loc = json.load(f)
        args.address = loc["address"]
        args.lng = loc.get("lng", "")
        args.lat = loc.get("lat", "")
        args.roadlist = loc.get("roadlist") or args.roadlist
    if not args.address:
        sys.exit("缺少地址：用 --address 或 --address-file")

    tgt = pull_tgt(args.serial) if args.pull_tgt else args.tgt
    if not tgt:
        sys.exit("缺少 TGT：用 --tgt 或 --pull-tgt")

    pub, expire = keygen()
    print("[1/4] keygen ok, expire", expire)

    codes = api(tgt, pub, expire, "/policeItem/report/reportCode")
    items = codes.get("wfxw") or []
    wfxw = args.wfxw or (items[0]["DMMS"] if items else None)
    if not wfxw:
        sys.exit("reportCode 为空，且未指定 --wfxw")
    print("[2/4] 违法行为:", wfxw)

    sig = api(tgt, pub, expire, "/policeItem/report/getSignature")
    print("[3/4] getSignature ok, random", sig["random"])
    if args.dry_run:
        print("dry-run：不传视频、不提交")
        return

    file_id, video_url = upload_video(args.video, sig["signature"])
    print("[4/4] 视频上传完成 fileId", file_id)

    road = args.roadlist or json.dumps(
        {"GaoDeMiaoShu": args.address, "GaoDeX": args.lng, "GaoDeY": args.lat},
        ensure_ascii=False)
    payload = {
        "hphm": args.plate, "hpys": args.color, "wfsj": args.time,
        "wfxw": wfxw, "bz": args.notes,
        "gps": f"{args.lng},{args.lat}" if args.lng and args.lat else "",
        "wfdd": args.address, "roadlist": road,
        "videoId": file_id, "videoURL": video_url,
        "signature": sig["signature"], "currentTimeStamp": sig["currentTimeStamp"],
        "expireTime": sig["expireTime"], "random": sig["random"],
    }
    result = api(tgt, pub, expire, "/policeItem/report/do",
                 json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    print("提交成功:", json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
