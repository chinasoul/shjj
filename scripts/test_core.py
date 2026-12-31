#!/usr/bin/env python3
"""纯函数自检：python scripts/test_core.py（不联网、不动真实上传/存档目录）。"""
import json
import os
import struct
import sys
import tempfile

os.environ["SHJJ_TEST"] = "1"  # app.py 据此跳过恢复登录态和清理目录
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

import app  # noqa: E402
import shjj_report  # noqa: E402
import shweb  # noqa: E402
import vision  # noqa: E402


def test_iso6709():
    assert abs(app._iso6709_coord("+3112.345") - (31 + 12.345 / 60)) < 1e-6
    assert abs(app._iso6709_coord("+12128.456") - (121 + 28.456 / 60)) < 1e-6
    assert abs(app._iso6709_coord("-31.5") + 31.5) < 1e-6
    lat, lng = app._iso6709("+31.2304+121.4737/")
    assert abs(lat - 31.2304) < 1e-6 and abs(lng - 121.4737) < 1e-6
    assert app._iso6709("") is None


def _freegps_block(hh, mi, ss, yy, mo, dd, status, ns, ew, lat, lng):
    b = bytearray(4 + 8 + 64)
    b[0:4] = b"\x00\x00\x40\x00"
    b[4:12] = b"freeGPS "
    b[32:56] = struct.pack("<6I", hh, mi, ss, yy, mo, dd)
    b[56] = status
    b[57] = ord(ns)
    b[58] = ord(ew)
    b[60:68] = struct.pack("<ff", lat, lng)
    return bytes(b)


def test_freegps():
    data = (_freegps_block(0, 0, 10, 26, 12, 18, 1, "N", "E", 31.23, 121.47)
            + _freegps_block(0, 0, 11, 26, 12, 18, 0, "N", "E", 0.0, 0.0)
            + _freegps_block(0, 0, 12, 26, 12, 18, 1, "S", "W", 31.5, 121.5))
    with tempfile.NamedTemporaryFile(suffix=".mp4") as f:
        f.write(data)
        f.flush()
        pts = app._freegps(f.name)
    assert len(pts) == 2, pts  # 状态 0 的隧道块跳过
    assert pts[0][0] == 0 and abs(pts[0][1] - 31.23) < 1e-3 and abs(pts[0][2] - 121.47) < 1e-3
    assert pts[1][0] == 2 and pts[1][1] < 0 and pts[1][2] < 0
    assert app._freegps("/nonexistent/file") == []


def test_query_store():
    from query_store import QueryStore
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "queries.db")
        qs = QueryStore(p)
        key = lambda r: r.get("id", "")
        qs.merge("web_history", [{"id": "a", "status": "审核中", "note": "x"}], key)
        qs.merge("web_history", [{"id": "a", "status": "已采纳"},
                                 {"id": "b", "status": "未采纳"}], key)
        qs.merge("web_history", [], key)
        got = {r["id"]: r for r in QueryStore(p).load("web_history")}
        assert got["a"] == {"id": "a", "status": "已采纳", "note": "x"}
        assert got["b"]["status"] == "未采纳"
        legacy = os.path.join(d, "queries.json")
        with open(legacy, "w", encoding="utf-8") as f:
            json.dump({"app_history": {"k": {"id": "k", "tab": "已采纳"}}}, f)
        qs2 = QueryStore(os.path.join(d, "q2.db"), legacy)
        assert qs2.load("app_history")[0]["id"] == "k"
        assert not os.path.exists(legacy) and os.path.exists(legacy + ".migrated")


def test_misc():
    assert app._in_sh(31.23, 121.47) and not app._in_sh(39.9, 116.4)
    masked = app.mask_secrets("GET /x?tgt=TGT-abc.def&password=secret 13800138000")
    for s in ("TGT-abc.def", "secret", "13800138000"):
        assert s not in masked, masked
    assert app._tgt_expired("TGT 已失效") and not app._tgt_expired("connection reset")
    assert vision._norm_plate("沪a·12345") == "沪A12345"
    assert vision._valid_plate("沪A12345") and vision._valid_plate("沪AD12345")
    assert not vision._valid_plate("沪A1234") and not vision._valid_plate("AB12345")
    assert shjj_report.java_url_encode("a b~c") == "a+b%7Ec"
    assert shweb._sn('<input id="sn" value="xyz">') == "xyz"


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
    print("all passed")
