#!/usr/bin/env python3
"""本地地图选点，生成违法地址（address / lng / lat / roadlist）。

打开 http://127.0.0.1:8765 ，在地图上点选位置，确认后写入 address.json。
地图用 OSM/Leaflet，点击点即 GCJ02，与 App 地址控件的 GaoDeX/GaoDeY 一致；
反查文字时才转成百度需要的 BD09。
"""
import json
import math
import os
import threading
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer

AK = "2AkvuZQ8OvoqWljmb7ycz4usRhhkbKqP"  # 随申办地址控件使用的百度地图 key，可在设置里替换


def set_ak(ak):
    global AK
    AK = ak or AK


AMAP_KEY = ""  # 高德「Web服务」key：设置后反查改用高德，能带出中环路这类快速路


def set_amap_key(key):
    global AMAP_KEY
    AMAP_KEY = (key or "").strip()


def _s(v):
    return v if isinstance(v, str) else ""  # 高德的空字段返回 [] 而不是 ""


def _amap_regeo(lng, lat):
    q = urllib.parse.urlencode({"key": AMAP_KEY, "location": f"{lng:.6f},{lat:.6f}",
                                "extensions": "all"})
    with urllib.request.urlopen("https://restapi.amap.com/v3/geocode/regeo?" + q,
                                timeout=15) as r:
        j = json.load(r)
    if j.get("status") != "1":
        if j.get("infocode") == "10009":
            raise RuntimeError("高德 key 类型不对：请在高德控制台给应用新建「Web服务」类型的 key"
                               "（JS API key 不能在服务端调用）")
        raise RuntimeError(f"高德反查失败：{j.get('info')}（{j.get('infocode')}）")
    return j["regeocode"]


def _near(xs):
    return sorted(xs or [], key=lambda x: float(_s(x.get("distance")) or 0))


# 高德给的是 POI 相对输入点的方位，官方控件反过来写成「点在 POI 的哪边」
_FLIP = {"东": "西", "西": "东", "南": "北", "北": "南",
         "东北": "西南", "西南": "东北", "西北": "东南", "东南": "西北"}


def _amap_poi(rg):
    p = next(iter(_near(rg.get("pois"))), None)
    return f"{_s(p.get('name'))} {_FLIP.get(_s(p.get('direction')), '')}".strip() if p else ""


def _baidu_poi(lng, lat):
    """没配高德 key 时用内置百度 key。百度的 direction 本来就是「点在 POI 的哪边」，不用翻转。"""
    blng, blat = convert(lng, lat, 3, 5)
    j = baidu("https://api.map.baidu.com/reverse_geocoding/v3/",
              {"location": f"{blat},{blng}", "coordtype": "bd09ll", "extensions_poi": "1"})
    pois = sorted((j.get("result") or {}).get("pois") or [],
                  key=lambda x: float(x.get("distance") or 0))
    return f"{pois[0].get('name', '')} {pois[0].get('direction', '')}".strip() if pois else ""


def amap_candidates(lng, lat, limit=3):
    """高德逆地理（GCJ02 直接用），拼成官方 App 的「区-道路 POI 方位」格式。"""
    rg = _amap_regeo(lng, lat)
    ac = rg.get("addressComponent") or {}
    dist = _s(ac.get("district")).removesuffix("新区").removesuffix("区")
    roads = list(dict.fromkeys(_s(x.get("name")) for x in _near(rg.get("roads"))))
    roads = [x for x in roads if x] or [_s((ac.get("streetNumber") or {}).get("street"))]
    poi = _amap_poi(rg)
    cands = [f"{dist + '-' if dist else ''}{road} {poi}".strip() for road in roads[:limit] if road]
    return cands or [x for x in [_s(rg.get("formatted_address"))] if x]


def gcj02_to_wgs84(lng, lat):
    """与官方路名控件 CoordinateConvert.js 相同的近似逆变换（误差 ~1 米）。"""
    a, ee = 6378245.0, 0.00669342162296594323
    x, y = lng - 105.0, lat - 35.0
    dlat = (-100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
            + (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2 / 3
            + (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2 / 3
            + (160.0 * math.sin(y / 12.0 * math.pi) + 320 * math.sin(y * math.pi / 30.0)) * 2 / 3)
    dlng = (300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
            + (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2 / 3
            + (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2 / 3
            + (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi)) * 2 / 3)
    rad = lat / 180.0 * math.pi
    magic = 1 - ee * math.sin(rad) ** 2
    dlat = dlat * 180.0 / ((a * (1 - ee)) / (magic * math.sqrt(magic)) * math.pi)
    dlng = dlng * 180.0 / (a / math.sqrt(magic) * math.cos(rad) * math.pi)
    return lng * 2 - (lng + dlng), lat * 2 - (lat + dlat)


LMKJ = "https://sh.122.gov.cn/ra-position/lmkj-api"  # 上海交警总队路名控件后端


def lmkj_post(path, body, ctype="application/json"):
    """调路名控件接口，返回响应文本。公司网络会过滤这个域名，直连拿不到 JSON 就借 adb 手机的流量发。"""
    headers = {"Content-Type": ctype, "Referer": "https://sh.122.gov.cn/ra-position/"}
    try:
        req = urllib.request.Request(LMKJ + path, data=body.encode(), headers=headers)
        with urllib.request.urlopen(req, timeout=15) as r:
            text = r.read().decode("utf-8", "replace")
        if not text.lstrip().startswith("<"):  # 被过滤时返回的是 HTML 拦截页
            return text
    except OSError:
        pass
    import shlex
    import subprocess
    import shjj_report
    devs = shjj_report.list_devices()
    if not devs:
        raise RuntimeError("连不上交警路名控件（sh.122.gov.cn 可能被当前网络过滤），也没有连着 adb 的手机")
    cmd = ["curl", "-sS", "-m", "20", "-X", "POST", "--data-binary", body, LMKJ + path]
    for k, v in headers.items():
        cmd[1:1] = ["-H", f"{k}: {v}"]
    p = subprocess.run([shjj_report.ADB, "-s", devs[0]["serial"], "exec-out", shlex.join(cmd)],
                       capture_output=True, timeout=40)
    if p.returncode != 0 or not p.stdout:
        raise RuntimeError("通过手机访问交警路名控件失败：" + p.stderr.decode(errors="ignore")[-200:])
    return p.stdout.decode("utf-8", "replace")


_DLLX = {"1": "城市普通道路", "2": "高速公路", "3": "城市快速路", "4": "普通公路", "5": "其他设施"}


def police_candidates(lng, lat):
    """官方路名控件同款：道路取自交警道路库，roadlist 按官方 H5 的结构拼，提交时才过得了道路校验。

    输入 GCJ02；返回 [] 表示「当前位置无道路」，网络不通时抛异常。
    """
    wlng, wlat = gcj02_to_wgs84(lng, lat)
    j = json.loads(lmkj_post("/lmkj/nearest", json.dumps({"x": wlng, "y": wlat})))
    rows = j.get("data") or []
    if j.get("status") != 200 or not rows or rows[0].get("zt") != "ok":
        return []
    try:  # POI 只是描述文字，查不到也不影响道路校验
        poi = _amap_poi(_amap_regeo(lng, lat)) if AMAP_KEY else _baidu_poi(lng, lat)
    except Exception:
        poi = ""
    out = []
    for r in rows:
        main = bool(r.get("zhu_xian"))
        rt = str(r.get("road_type"))
        road = {  # 字段和取值照抄官方 formatData()，包括 CZDMC 被 czdmcOrigin 覆盖
            "CZD": r.get("czdlx") if main else "无参照点",
            "CZDMC": r.get("czdmcOrigin") if main else "无参照点",
            "CZDMC_Orgion": "" if main else r.get("gls"),
            "DDMS": r.get("ddms"), "DLLX": _DLLX.get(rt, ""), "ErrorMessage": r.get("msg"),
            "FW": r.get("fx"), "Finalx": r.get("x"), "Finaly": r.get("y"),
            "GLS": r.get("lhy_lddm"), "GXQX": r.get("xzqh"), "LH": r.get("lh"),
            "LKLDMC": "" if rt in ("2", "4") else r.get("lhy_ldmc"),
            "LM": r.get("lm"), "MS": r.get("ms"), "GJZD": r.get("gjzd") or "",
        }
        text = " ".join(x for x in (road["LM"] if main else road["DDMS"], poi) if x)
        out.append({"address": text, "ddms": road["DDMS"], "roadlist": {
            "ROADLIST": [road], "CODE": 1, "GaoDeMiaoShu": text, "GaoDeX": lng, "GaoDeY": lat,
            "DDList": [road["DDMS"]], "XZQH": road["GXQX"], "from": "h5"}})
    return out

PORT = 8765
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # 仓库根目录（本文件在 scripts/ 下）
OUT = os.path.join(ROOT, "address.json")

HTML = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>选择违法地址</title>
<link rel="stylesheet" href="/static/leaflet.css">
<style>
html,body,#map{height:100%;margin:0}
#panel{position:absolute;z-index:1000;top:12px;left:12px;right:12px;background:#fff;
padding:10px;border-radius:8px;box-shadow:0 2px 10px #0003;font:14px/1.5 sans-serif}
#q{width:60%;padding:6px}
#addr{width:100%;padding:6px;margin-top:6px;box-sizing:border-box}
button{padding:6px 12px;margin-left:6px}
#coords{color:#666;font-size:12px;margin-top:4px}
</style></head><body>
<div id="panel">
  <input id="q" placeholder="搜索道路/地点，如：祥科路">
  <button onclick="search()">搜索</button>
  <button onclick="use()">使用此地址</button>
  <input id="addr" placeholder="点击地图后自动填入地址，可手动修改">
  <div id="coords">在地图上点选违法地点</div>
</div>
<div id="map"></div>
<script src="/static/leaflet.js"></script>
<script>
const map = L.map('map').setView([31.2304, 121.4737], 13);
L.tileLayer('https://webrd0{s}.is.autonavi.com/appmaptile?lang=zh_cn&size=1&scale=1&style=8&x={x}&y={y}&z={z}',
  {subdomains:'1234', maxZoom:18, attribution:'&copy; 高德地图'}).addTo(map);
let marker=null, cur=null;
function pin(lat,lng){
  if(marker) map.removeLayer(marker);
  marker = L.circleMarker([lat,lng],{radius:8,color:'#c00',fillOpacity:.7}).addTo(map);
}
map.on('click', async e=>{
  pin(e.latlng.lat, e.latlng.lng);
  cur = {lng:e.latlng.lng, lat:e.latlng.lat};
  const r = await fetch('/regeo',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({lng:e.latlng.lng, lat:e.latlng.lat})});
  const j = await r.json();
  if(j.error){ document.getElementById('coords').textContent = j.error; return; }
  document.getElementById('addr').value = j.address;
  document.getElementById('coords').textContent =
    'GCJ02: ' + cur.lng.toFixed(6) + ',' + cur.lat.toFixed(6);
});
async function search(){
  const q = document.getElementById('q').value.trim();
  if(!q) return;
  const r = await fetch('/search',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({q})});
  const j = await r.json();
  if(j.error){ document.getElementById('coords').textContent = j.error; return; }
  map.setView([j.lat, j.lng], 17);
  pin(j.lat, j.lng);
  cur = {lng:j.lng, lat:j.lat};
  document.getElementById('addr').value = j.address;
  document.getElementById('coords').textContent =
    'GCJ02: ' + cur.lng.toFixed(6) + ',' + cur.lat.toFixed(6);
}
async function use(){
  if(!cur){ alert('请先在地图上点选位置'); return; }
  const address = document.getElementById('addr').value.trim();
  if(!address){ alert('请填写地址'); return; }
  await fetch('/done',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({address, lng:cur.lng, lat:cur.lat})});
  document.getElementById('coords').textContent = '已保存 address.json，可以关闭页面';
}
</script></body></html>"""


def baidu(url, params):
    params = dict(params, ak=AK, output="json")
    with urllib.request.urlopen(url + "?" + urllib.parse.urlencode(params), timeout=15) as r:
        return json.load(r)


def convert(lng, lat, frm, to):
    j = baidu("https://api.map.baidu.com/geoconv/v1/",
              {"coords": f"{lng},{lat}", "from": frm, "to": to})
    if j.get("status") != 0:
        raise RuntimeError(j.get("message", "geoconv failed"))
    return j["result"][0]["x"], j["result"][0]["y"]


def regeo(lng, lat):
    j = baidu("https://api.map.baidu.com/reverse_geocoding/v3/",
              {"location": f"{lat},{lng}", "coordtype": "bd09ll"})
    if j.get("status") != 0:
        raise RuntimeError(j.get("message", "regeo failed"))
    return j["result"]["formatted_address"]


def _dist(lng, lat, r):
    x = r["location"]["lng"]
    y = r["location"]["lat"]
    return math.hypot((x - lng) * math.cos(math.radians(lat)) * 111320,
                      (y - lat) * 110540)


def nearby_candidates(lng, lat, limit=3):
    """附近 POI：由近到远，先小半径再扩大，桥梁/道路优先。"""
    found = []
    seen = set()
    try:
        for rad in (100, 200, 300, 500):
            j = baidu("https://api.map.baidu.com/place/v2/search",
                      {"query": "住宅$办公楼$道路$桥梁", "page_size": 20,
                       "location": f"{lat},{lng}", "radius": rad})
            for r in j.get("results", []):
                name = r.get("name")
                if name and name not in seen:
                    seen.add(name)
                    found.append((name, _dist(lng, lat, r)))
            if len(found) >= limit:
                break
    except Exception:
        pass
    found.sort(key=lambda x: x[1])
    return [name for name, _ in found[:limit]]


def nearby_address(lng, lat):
    c = nearby_candidates(lng, lat)
    if c:
        return c[0]
    j = baidu("https://api.map.baidu.com/reverse_geocoding/v3/",
              {"location": f"{lat},{lng}", "coordtype": "bd09ll"})
    r = j.get("result", {})
    ac = r.get("addressComponent", {})
    num = ac.get("street_number", "")
    if isinstance(num, dict):
        num = num.get("number", "")
    return ((ac.get("street", "") or "") + (num or "")).strip() or r.get("formatted_address", "")


def place(q):
    j = baidu("https://api.map.baidu.com/place/v2/search",
              {"query": q, "region": "上海市", "city_limit": "true"})
    if j.get("status") != 0 or not j.get("results"):
        raise RuntimeError(j.get("message", "no result"))
    r = j["results"][0]
    return r["name"], r.get("address", ""), r["location"]["lng"], r["location"]["lat"]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/":
            self._send(200, HTML.encode(), "text/html; charset=utf-8")
        elif self.path in ("/static/leaflet.js", "/static/leaflet.css"):
            p = os.path.join(ROOT, self.path.lstrip("/"))
            with open(p, "rb") as f:
                ctype = "application/javascript" if p.endswith(".js") else "text/css"
                self._send(200, f.read(), ctype)
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        data = json.loads(self.rfile.read(n) or b"{}")
        try:
            if self.path == "/regeo":
                lng, lat = convert(data["lng"], data["lat"], 3, 5)
                self._send(200, json.dumps(
                    {"address": regeo(lng, lat), "lng": lng, "lat": lat},
                    ensure_ascii=False).encode())
            elif self.path == "/search":
                name, addr, lng, lat = place(data["q"])
                glng, glat = convert(lng, lat, 5, 3)
                self._send(200, json.dumps(
                    {"address": (addr + " " + name).strip(), "lng": glng, "lat": glat,
                     "bd_lng": lng, "bd_lat": lat}, ensure_ascii=False).encode())
            elif self.path == "/done":
                out = {"address": data["address"], "lng": f"{data['lng']:.6f}",
                       "lat": f"{data['lat']:.6f}"}
                out["roadlist"] = json.dumps(
                    {"GaoDeMiaoShu": out["address"], "GaoDeX": out["lng"],
                     "GaoDeY": out["lat"]}, ensure_ascii=False)
                with open(OUT, "w", encoding="utf-8") as f:
                    json.dump(out, f, ensure_ascii=False, indent=2)
                print("已写入", OUT, json.dumps(out, ensure_ascii=False))
                self._send(200, b'{"ok":true}')
                threading.Thread(target=self.server.shutdown, daemon=True).start()
            else:
                self._send(404, b"not found", "text/plain")
        except Exception as e:
            self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False).encode())


if __name__ == "__main__":
    srv = HTTPServer(("127.0.0.1", PORT), Handler)
    print(f"打开 http://127.0.0.1:{PORT} 选点，确认后写入 {OUT}")
    webbrowser.open(f"http://127.0.0.1:{PORT}")
    srv.serve_forever()
