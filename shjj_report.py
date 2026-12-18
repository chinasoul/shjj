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
UA_H5 = ("Mozilla/5.0 (Linux; Android 15; 2211133C Build/AQ3A.240912.001; wv) "
         "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/131.0.6778.260 "
         "Mobile Safari/537.36  OS/Android:15 Brand/Xiaomi:2211133C Display/1080*2252 "
         "EshiminApp/8.2.2 smyapp/EshiminApp")
PKG = "mobi.w3studio.apps.android.shsmy.phone"
COOKIES_PATH = f"/data/data/{PKG}/app_webview/Default/Cookies"
ADB = "adb"  # 可在设置里改成完整路径


def set_adb(path):
    global ADB
    ADB = (path or "").strip().strip('"').strip("'") or "adb"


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
        "User-Agent": UA_H5,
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
        "referer": APPS, "origin": APPS, "User-Agent": UA_H5,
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
