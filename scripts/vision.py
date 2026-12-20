"""视频辅助识别：车辆检测、车牌 OCR、时间水印 OCR。

YOLOv8n（导出成 onnx，用 onnxruntime 跑）找车；HyperLPR3 读车牌；RapidOCR（PP-OCR onnx）读水印。
所有结果都只是候选，必须由用户确认。
"""
import base64
import logging
import os
import re
import threading
import unicodedata

try:  # 识别组件是按需安装的（scripts/requirements-ocr.txt），没装时本模块也要能 import
    import cv2
    import numpy as np
except ImportError:
    cv2 = np = None

from bootstrap import OCR, has, vcrt_ok


class MissingOCR(RuntimeError):
    pass


class MissingVCRT(RuntimeError):
    pass


def _need():
    """读画面前调用：识别组件没装就明确报错；刚在网页里装好的，不重启就绑定上。"""
    global cv2, np
    if not has(OCR):
        raise MissingOCR("车牌/时间识别组件还没装：在「设置」里点「安装」（下载约 100MB）")
    if not vcrt_ok():  # 否则 onnxruntime 只会报一句 DLL load failed，用户看不懂
        raise MissingVCRT("这台电脑缺少 Microsoft VC++ 运行库，识别用不了："
                          "在「设置」里点「安装运行库」，装好后重启本程序")
    if cv2 is None:
        import cv2
        import numpy as np


_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # 仓库根目录（本文件在 scripts/ 下）
VEHICLE_CLS = [2, 3, 5, 7]  # car / motorcycle / bus / truck
IMG_SZ = 960  # 640 会把 4K 行车记录仪近处的车压没（实测），960 够用且仍很快
_YOLO = None
_OCR = None
_LPR = None
_YOLO_LOCK = threading.Lock()  # Flask 多线程下模型不能并发推理
_OCR_LOCK = threading.Lock()
_LPR_LOCK = threading.Lock()


def _yolo():
    """YOLOv8n 车辆检测，模型随仓库带在 models/（Ultralytics，AGPL-3.0）。

    由 yolov8n.pt 用 ultralytics 8.4 导出：export(format="onnx", imgsz=960, dynamic=True, simplify=True,
    opset=17)。不用 torch，省下约 160MB 依赖；结果和 ultralytics predict 逐框一致（Mac/Windows 实测）。
    """
    global _YOLO
    if _YOLO is None:
        import os
        import onnxruntime as ort
        _YOLO = ort.InferenceSession(
            os.path.join(_ROOT, "models", "yolov8n.onnx"),
            providers=["CPUExecutionProvider"])
    return _YOLO


def _ocr():
    global _OCR
    if _OCR is None:
        from rapidocr_onnxruntime import RapidOCR
        _OCR = RapidOCR()
    return _OCR


_LPR_ROOT = None


def _lpr_root():
    """模型根目录（下面要有 20230229/onnx/）：先用仓库 models/，再退到 ~/.hyperlpr3。"""
    import os
    if _LPR_ROOT:
        return _LPR_ROOT
    local = os.path.join(_ROOT, "models", "hyperlpr3")
    if os.path.isdir(os.path.join(local, "20230229", "onnx")):
        return local
    return os.path.expanduser("~/.hyperlpr3")


def _lpr_available():
    import os
    return os.path.isdir(os.path.join(_lpr_root(), "20230229", "onnx"))


def set_lpr_dir(root):
    global _LPR_ROOT, _LPR
    _LPR_ROOT = root or None
    _LPR = None  # 下次调用按新目录重新加载


def _lpr():
    """HyperLPR3：专门的「找车牌 + 读车牌」模型。

    模型文件默认带在仓库 models/hyperlpr3/ 下（Apache-2.0），也可在设置里
    指定根目录。缺失时自动退回通用 OCR。
    """
    global _LPR
    if _LPR is None:
        import os
        root = _lpr_root()
        if not os.path.isdir(os.path.join(root, "20230229", "onnx")):
            raise RuntimeError("HyperLPR3 模型缺失")
        # hyperlpr3 导入时会检查 ~/.hyperlpr3/20230229，缺了会去连一个已失效的下载地址
        os.makedirs(os.path.expanduser("~/.hyperlpr3/20230229"), exist_ok=True)
        from hyperlpr3 import LicensePlateCatcher
        _LPR = LicensePlateCatcher(folder=root)
    return _LPR


def _lpr_plates(img):
    try:
        with _LPR_LOCK:
            res = _lpr()(img)
    except Exception:
        return []
    out = []
    for code, score, t, box in (res or []):
        p = _norm_plate(str(code))
        if not _valid_plate(p):
            continue
        bbox = [int(v) for v in box]
        # 视频里绿牌常常偏白，按色调认不出时用模型自己判的车牌类型（hyperlpr3 typedef）
        color = _plate_color(img, bbox) or {0: "蓝色", 1: "黄色", 3: "绿色", 9: "黄色"}.get(t)
        # 蓝牌/黄牌固定 7 位，绿牌 8 位；长度对不上多半是多认/少认了一位
        if color in ("蓝色", "黄色") and len(p) != 7:
            continue
        if color in ("绿色", "黄绿") and len(p) != 8:
            continue
        out.append((p, float(score), bbox, color))
    return out


def warmup():
    """启动时后台跑一遍，把模型加载和首帧推理的开销挪出用户等待。"""
    if not has(OCR) or not vcrt_ok():  # 组件还没装或缺运行库：等用户在网页里装好再预热
        return
    try:
        _need()
        dummy = np.zeros((64, 64, 3), dtype=np.uint8)
        _detect(dummy)
        _ocr()(dummy)
        if _lpr_available():
            _lpr()(dummy)
    except Exception:
        logging.getLogger("app").exception("vision warmup failed")


def video_info(path):
    _need()
    cap = cv2.VideoCapture(path)
    fps = cap.get(cv2.CAP_PROP_FPS) or 25
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    cap.release()
    return fps, w, h


def _frames_at(path, times):
    """取若干时刻的帧。时刻相近时一次定位后顺序读，比每个都 seek 快很多。"""
    _need()
    uniq = sorted(set(times))
    out = {t: None for t in uniq}
    if uniq:
        cap = cv2.VideoCapture(path)
        if not cap.isOpened():
            return out
        if uniq[-1] - uniq[0] <= 3:  # 跨度小：顺序解码
            fps = cap.get(cv2.CAP_PROP_FPS) or 25
            need = {}
            for t in uniq:
                need.setdefault(max(0, int(round(max(0.0, t) * fps))), []).append(t)
            i = min(need)
            cap.set(cv2.CAP_PROP_POS_FRAMES, i)
            while need:
                if i not in need:  # 用不到的帧只解码不取图，省掉 4K 的颜色转换（读 9 帧快约 25%，实测）
                    if not cap.grab():
                        break
                    i += 1
                    continue
                ok, img = cap.read()
                if not ok:
                    break
                for t in need.pop(i, ()):
                    out[t] = img
                i += 1
        else:  # 跨度大：各取各的
            for t in uniq:
                cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, t) * 1000)
                ok, img = cap.read()
                out[t] = img if ok else None
        cap.release()
    return out


# 通用文字模型对车牌的召回偏低：把检测框阈值和文字分阈值调低，靠正则+多帧投票挡噪声
_OCR_KW = {"box_thresh": 0.3, "text_score": 0.4, "unclip_ratio": 2.0}


def _texts(img):
    with _OCR_LOCK:
        res, _ = _ocr()(img, **_OCR_KW)
    out = []
    for box, text, score in (res or []):
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        out.append((text, float(score),
                    (int(min(xs)), int(min(ys)), int(max(xs)), int(max(ys)))))
    return out


def _plate_texts(img):
    """整图识别；认不出合法车牌时，把最像车牌的那段裁出来放大再认一次。

    返回 (文本, 置信度, 原图坐标框)；二次识别的框相对放大图，置 None。
    """
    res = _texts(img)
    out = list(res)
    if any(_valid_plate(_norm_plate(t)) for t, _, _ in res):
        return out
    best = None
    for _, score, b in res:
        x1, y1, x2, y2 = b
        w, h = x2 - x1, y2 - y1
        if h <= 0 or not (2.2 <= w / h <= 6.5):
            continue
        if best is None or w > best[0]:
            best = (w, b)
    if best:
        x1, y1, x2, y2 = best[1]
        pad = max(2, (y2 - y1) // 2)
        x1, y1 = max(0, x1 - pad), max(0, y1 - pad)
        x2, y2 = min(img.shape[1], x2 + pad), min(img.shape[0], y2 + pad)
        sub = img[y1:y2, x1:x2]
        if sub.size:
            f = 4 if sub.shape[0] < 60 else 3
            big = cv2.resize(sub, None, fx=f, fy=f, interpolation=cv2.INTER_CUBIC)
            out += [(t, s, None) for t, s, _ in _texts(big) + _texts(_clahe(big))]
    return out


_TIME_RE = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?[ T]*(\d{1,2})[:：](\d{2})(?:[:：](\d{2}))?")


def _time_from_img(img, texts=None):
    """从一帧（或已经识别好的文字）里读水印时间，返回 (最好的时间, 票数前三, 它的框)。"""
    votes, boxes = {}, {}
    for text, score, box in (_texts(img) if texts is None else texts):
        m = _TIME_RE.search(unicodedata.normalize("NFKC", text))
        if not m:
            continue
        y, mo, d, h, mi, s = (m.groups() + ("0",))[:6]
        if not (1 <= int(mo) <= 12 and 1 <= int(d) <= 31 and int(h) <= 23):
            continue
        key = f"{y}-{int(mo):02d}-{int(d):02d} {int(h):02d}:{mi}:{s}"
        votes[key] = votes.get(key, 0) + (2 if score > 0.85 else 1)
        boxes.setdefault(key, box)
    best = sorted(votes.items(), key=lambda kv: -kv[1])
    return (best[0][0] if best else None), best[:3], (boxes[best[0][0]] if best else None)


_WM_CACHE = {}
_WM_BOX = {}  # 文件 -> 水印所在区域；同一段视频水印位置固定
_WM_LOCK = threading.Lock()


def _read_wm(path, img):
    """读一帧的水印时间。整帧 OCR 是最贵的一步（4K 帧按原尺寸检测，Windows 上约 1.4s），
    所以第一次整帧读时记下水印那一行的位置，之后只读这一行，读不出再退回整帧。

    只裁一行时宽高比超过 8，RapidOCR 会跳过文字检测直接识别，每帧只要几毫秒（实测）。
    """
    box = _WM_BOX.get(path)
    if box:
        x1, y1, x2, y2 = box
        texts = _texts(img[y1:y2, x1:x2])
        # 宽高比不到 8 时还会走检测，可能把日期和时间拆成两段，拼回一行再认
        joined = " ".join(t for t, _s, _b in sorted(texts, key=lambda x: x[2][0]))
        wm = _time_from_img(None, texts)[0] or _time_from_img(None, [(joined, 1.0, None)])[0]
        if wm:
            return wm
    wm, _, b = _time_from_img(img)
    if b:  # 左右外扩半个字高、上下 0.2 个，兜住每帧框的小抖动，又保持一行的宽高比
        lh, (h, w) = b[3] - b[1], img.shape[:2]
        _WM_BOX[path] = (max(0, int(b[0] - 0.5 * lh)), max(0, int(b[1] - 0.2 * lh)),
                         min(w, int(b[2] + 0.5 * lh)), min(h, int(b[3] + 0.2 * lh)))
    return wm


def _watermark(path, t, img):
    """水印按秒变化：同一文件同一秒内重复 probe 不重复 OCR。"""
    key = (path, int(t))
    with _WM_LOCK:
        if key in _WM_CACHE:
            return _WM_CACHE[key]
    wm = _read_wm(path, img)
    with _WM_LOCK:
        if len(_WM_CACHE) > 600:
            _WM_CACHE.clear()
        _WM_CACHE[key] = wm
    return wm


def read_time(path, t):
    """读 t 附近三帧的水印时间，返回按票数排序的候选。"""
    votes = {}
    imgs = _frames_at(path, [t - 0.6, t, t + 0.6])
    for img in imgs.values():
        if img is not None:
            best = _read_wm(path, img)
            if best:
                votes[best] = votes.get(best, 0) + 1
    ranked = sorted(votes.items(), key=lambda kv: -kv[1])
    return {"best": ranked[0][0] if ranked else None,
            "candidates": [{"time": k, "score": v} for k, v in ranked[:3]]}


_PROV = set("京津沪渝冀豫云辽黑湘皖鲁新苏浙赣鄂桂甘晋蒙陕吉闽贵粤青藏川宁琼使领")
# 常见字形误读，只在原字不合法时兜底
_PROV_FIX = {"泸": "沪", "翼": "冀", "奥": "粤", "予": "豫", "点": "京", "芦": "沪"}


def _norm_plate(s):
    s = unicodedata.normalize("NFKC", s)
    s = re.sub(r"[\s·.\-—_]", "", s).upper()
    if len(s) < 2:
        return s
    head = s[0] if s[0] in _PROV else _PROV_FIX.get(s[0], s[0])
    # 序号位不会出现 O/I，按 0/1 纠正
    return head + s[1] + s[2:].replace("O", "0").replace("I", "1")


def _valid_plate(s):
    if len(s) not in (7, 8):
        return False
    if s[0] not in _PROV:
        return False
    if not ("A" <= s[1] <= "Z") or s[1] in "IO":
        return False
    body = s[2:]
    tail = ""
    if body and body[-1] in "挂学警港澳领使":
        tail, body = body[-1], body[:-1]
    return len(body) >= 4 and all(c.isdigit() or ("A" <= c <= "Z" and c not in "IO")
                                  for c in body)


def _upscale(img, target_h=128):
    h, w = img.shape[:2]
    if h < target_h:
        f = target_h / h
        img = cv2.resize(img, (int(w * f), int(h * f)), interpolation=cv2.INTER_CUBIC)
    return img


def _bright(img, alpha=1.8, beta=30):
    return cv2.convertScaleAbs(img, alpha=alpha, beta=beta)


def _clahe(img):
    lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)
    l, a, b = cv2.split(lab)
    l = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(l)
    return cv2.cvtColor(cv2.merge([l, a, b]), cv2.COLOR_LAB2BGR)


def read_plate(path, picks, raw_out=None):
    """picks: [(秒, 车框)]，裁车 → OCR → 校验 → 多帧投票。

    整辆车的裁图送进 PP-OCR 时会被压到 960 宽，车牌只剩几十像素；
    整幅读不出时，再裁「下半部分」重读一次，让车牌占更多像素。
    """
    if not picks:
        return []
    imgs = _frames_at(path, [p[0] for p in picks])
    votes, crops, colors = {}, {}, {}

    def scan(region, ft):
        # 有专用车牌模型时只信它：通用 OCR 会在车身上"编"出假牌照
        if _lpr_available():
            for p, score, bbox, color in _lpr_plates(region):
                v = votes.setdefault(p, [0, 0.0])
                v[0] += 1
                v[1] += score
                if p not in crops or score > crops[p][0]:
                    crops[p] = (score, _plate_crop(region, bbox))
                    colors[p] = color or _plate_color(region, bbox)
            return
        big = cv2.resize(region, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
        for variant in (region, _clahe(region), _bright(region), _bright(big)):
            for text, score, bbox in _plate_texts(variant):
                p = _norm_plate(text)
                if raw_out is not None:
                    raw_out.append(p)
                if not _valid_plate(p):
                    continue
                v = votes.setdefault(p, [0, 0.0])
                v[0] += 1
                v[1] += score
                if bbox and (p not in crops or score > crops[p][0]):
                    crops[p] = (score, _plate_crop(variant, bbox))
                    colors[p] = _plate_color(variant, bbox)

    for (ft, box) in picks:
        img = imgs.get(ft)
        if img is None:
            continue
        h, w = img.shape[:2]
        x1, y1 = max(0, box[0]), max(0, box[1])
        x2, y2 = min(w, box[2]), min(h, box[3])
        crop = img[y1:y2, x1:x2]
        if crop.size == 0:
            continue
        scan(crop, ft)
        if not votes and crop.shape[0] >= 160 and crop.shape[1] >= 240:
            ch, cw = crop.shape[:2]
            scan(crop[int(ch * 0.45):, int(cw * 0.05):int(cw * 0.95)], ft)
    ranked = sorted(votes.items(), key=lambda kv: (kv[1][0], kv[1][1]), reverse=True)
    return [{"plate": k, "votes": n[0], "conf": round(n[1], 2),
             "crop": crops.get(k, (0, None))[1],
             "crops": [crops[k][1]] if k in crops and crops[k][1] else [],
             "color": colors.get(k)}
            for k, n in ranked[:3]]


def _plate_color(img, bbox):
    """按车牌区域的主色猜车牌颜色。"""
    x1, y1, x2, y2 = bbox
    x1, y1 = max(0, x1), max(0, y1)
    x2, y2 = min(img.shape[1], x2), min(img.shape[0], y2)
    sub = img[y1:y2, x1:x2]
    if sub.size == 0:
        return None
    hsv = cv2.cvtColor(sub, cv2.COLOR_BGR2HSV)
    h, s, v = cv2.split(hsv)
    mask = (s > 90) & (v > 50)
    if int(mask.sum()) < 30:
        return None
    hues = h[mask]
    blue = float(((hues >= 100) & (hues <= 130)).mean())
    green = float(((hues >= 40) & (hues <= 90)).mean())
    yellow = float(((hues >= 15) & (hues <= 35)).mean())
    if blue > 0.4:
        return "蓝色"
    if yellow > 0.25 and green > 0.25:
        return "黄绿"
    if green > 0.4:
        return "绿色"
    if yellow > 0.4:
        return "黄色"
    return None


def _plate_crop(img, bbox):
    """把车牌那一小段裁出来放大，给用户核对。"""
    x1, y1, x2, y2 = bbox
    pad = max(2, (y2 - y1) // 2)
    x1, y1 = max(0, x1 - pad), max(0, y1 - pad)
    x2, y2 = min(img.shape[1], x2 + pad), min(img.shape[0], y2 + pad)
    sub = img[y1:y2, x1:x2]
    if sub.size == 0:
        return None
    if sub.shape[0] < 70:
        f = 70 / sub.shape[0]
        sub = cv2.resize(sub, None, fx=f, fy=f, interpolation=cv2.INTER_CUBIC)
    return _jpeg(sub, max_w=420, quality=85)


def _jpeg(img, max_w=720, quality=70):
    h, w = img.shape[:2]
    if w > max_w:
        img = cv2.resize(img, (max_w, int(h * max_w / w)), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
    return "data:image/jpeg;base64," + base64.b64encode(buf).decode()


def _draw_box(img, box, color, thick=2, label=None):
    x1, y1, x2, y2 = box
    cv2.rectangle(img, (x1 - 1, y1 - 1), (x2 + 1, y2 + 1), (0, 0, 0), thick + 2)
    cv2.rectangle(img, (x1, y1), (x2, y2), color, thick)
    if label:
        pos = (x1 + 4, max(14, y1 - 6))
        cv2.putText(img, label, pos, cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 0), 3)
        cv2.putText(img, label, pos, cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 1)


def _area(b):
    return (b[2] - b[0]) * (b[3] - b[1])


def _iou(a, b):
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = _area(a) + _area(b) - inter
    return inter / union if union else 0


def _letterbox(img):
    """和 ultralytics LetterBox(auto=True) 一样：长边缩到 IMG_SZ，只补到 32 的倍数（16:9 → 960x544），灰边 114。"""
    h, w = img.shape[:2]
    r = min(IMG_SZ / h, IMG_SZ / w)
    nw, nh = int(round(w * r)), int(round(h * r))
    dw, dh = (IMG_SZ - nw) % 32 / 2, (IMG_SZ - nh) % 32 / 2
    if (nw, nh) != (w, h):
        img = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_LINEAR)
    top, left = int(round(dh - 0.1)), int(round(dw - 0.1))
    img = cv2.copyMakeBorder(img, top, int(round(dh + 0.1)), left, int(round(dw + 0.1)),
                             cv2.BORDER_CONSTANT, value=(114, 114, 114))
    return img, r, left, top


def _detect(img, conf=0.2, iou=0.5):
    """找车。后处理照 ultralytics 8.4 predict：80 类里最高分那一类是车辆、且分数过 conf 才留，
    按类别 NMS；iou=0.5 是它 predict 的默认值（0.7 是 val 用的，用错会多出重叠框）。"""
    h, w = img.shape[:2]
    lb, r, left, top = _letterbox(img)
    x = np.ascontiguousarray(lb[:, :, ::-1].transpose(2, 0, 1))[None].astype(np.float32) / 255.0
    with _YOLO_LOCK:
        s = _yolo()
        pred = s.run(None, {s.get_inputs()[0].name: x})[0][0].T  # (N, 84)：cx, cy, w, h + 80 类分数
    cls = pred[:, 4:].argmax(1)
    score = pred[np.arange(len(cls)), 4 + cls]
    keep = (score > conf) & np.isin(cls, VEHICLE_CLS)
    b, score, cls = pred[keep, :4], score[keep], cls[keep]
    if not len(b):
        return []
    xyxy = np.c_[b[:, :2] - b[:, 2:] / 2, b[:, :2] + b[:, 2:] / 2]
    off = xyxy + (cls * 7680)[:, None]  # 每类加个大偏移，不同类的框互不压制
    idx = np.array(cv2.dnn.NMSBoxes(np.c_[off[:, :2], off[:, 2:] - off[:, :2]].tolist(),
                                    score.tolist(), conf, iou, top_k=1000)).reshape(-1)
    out = []
    for i in idx[np.argsort(-score[idx])]:
        x1, y1, x2, y2 = xyxy[i]
        box = [int(np.clip((x1 - left) / r, 0, w)), int(np.clip((y1 - top) / r, 0, h)),
               int(np.clip((x2 - left) / r, 0, w)), int(np.clip((y2 - top) / r, 0, h))]
        if box[3] >= h - 3:  # 贴底边的是本车引擎盖
            continue
        out.append({"cls": int(cls[i]), "box": box})
    return out


def probe_vehicles(path, t):
    """黄线处那一帧：只分析这一帧，返回（不画框的）整帧和框坐标，前端直接点框选车。

    以前会从 t±0.5s 里挑检测数最多的一帧，导致显示的画面和播放器差半秒
    （水印跨秒时就是 1 秒差），现在严格使用 t 这一帧。
    """
    _, w, h = video_info(path)
    img = _frames_at(path, [t]).get(t)
    if img is None:
        return {"frame": None, "w": w, "h": h, "vehicles": [], "watermark": None}
    uniq = []
    for d in sorted(_detect(img), key=lambda d: -_area(d["box"])):
        if all(_iou(d["box"], u["box"]) < 0.6 for u in uniq):
            uniq.append(d)
    # 每辆车顺手读一下车牌：读得出的排前面（贴边只剩半个车身的通常读不出）
    # 同组内仍按面积从大到小
    for d in uniq:
        x1, y1, x2, y2 = d["box"]
        hits = sorted(_lpr_plates(img[y1:y2, x1:x2]), key=lambda x: -x[1])
        d["plate"], d["conf"] = (hits[0][0], round(hits[0][1], 2)) if hits else (None, 0)
    uniq.sort(key=lambda d: (d["plate"] is None, -_area(d["box"])))
    veh = [{"id": i, "box": d["box"], "at": t,
            "plate": d["plate"], "conf": d["conf"]}
           for i, d in enumerate(uniq, 1)]
    wm = _watermark(path, t, img)
    return {"frame": _jpeg(img), "w": w, "h": h, "vehicles": veh, "watermark": wm}


def crop_box(path, box, t, height=160):
    """取某个车框的画面，识别失败时给用户照着手动输入。"""
    img = _frames_at(path, [t]).get(t)
    if img is None:
        return None
    h, w = img.shape[:2]
    x1, y1 = max(0, int(box[0])), max(0, int(box[1]))
    x2, y2 = min(w, int(box[2])), min(h, int(box[3]))
    sub = img[y1:y2, x1:x2]
    if sub.size == 0:
        return None
    return _jpeg(_upscale(sub, height), max_w=520, quality=85)


_OFFSETS = (0.0, -0.1, 0.1, -0.2, 0.2, -0.3, 0.3, -0.4, 0.4)


def read_plate_at(path, box, t, raw_out=None):
    """读选中帧及前后各 0.1~0.4 秒共 9 帧，把相近读数合并投票。

    车牌常常只清晰几帧，±0.4 秒能覆盖到；0.3/0.4 秒时车已经移动，
    把车框外扩 12% 兜住位移。外扩可能把旁边车的车牌也框进来，所以丢掉
    贴着裁图边缘的车牌读数：那多半是隔壁车道被截断的半块牌子。
    """
    times = [round(max(0.0, t + d), 2) for d in _OFFSETS]
    imgs = _frames_at(path, times)
    readings = []
    for tt, off in zip(times, _OFFSETS):
        img = imgs.get(tt)
        if img is None:
            continue
        h, w = img.shape[:2]
        x1, y1 = max(0, int(box[0])), max(0, int(box[1]))
        x2, y2 = min(w, int(box[2])), min(h, int(box[3]))
        if abs(off) >= 0.3:
            bx, by = int((x2 - x1) * 0.12), int((y2 - y1) * 0.12)
            x1, y1 = max(0, x1 - bx), max(0, y1 - by)
            x2, y2 = min(w, x2 + bx), min(h, y2 + by)
        crop = img[y1:y2, x1:x2]
        if crop.size == 0:
            continue
        ch, cw = crop.shape[:2]
        for p, score, bb, color in _lpr_plates(crop):
            if bb[0] <= 1 or bb[1] <= 1 or bb[2] >= cw - 1 or bb[3] >= ch - 1:
                continue  # 被裁图截断，不是这辆车的完整车牌
            readings.append((p, score, _plate_crop(crop, bb), color))
    if not readings:
        # 专用模型没读到：有模型就只报失败，没有才退回通用 OCR
        return [] if _lpr_available() else read_plate(path, [(t, box)], raw_out=raw_out)

    groups = []
    for r in readings:
        for g in groups:
            a, b = g[0][0], r[0]
            if len(a) == len(b) and sum(x != y for x, y in zip(a, b)) <= 2:
                g.append(r)
                break
        else:
            groups.append([r])

    out = []
    for g in groups:
        ranked = sorted(g, key=lambda r: -r[1])
        best = ranked[0]  # 组里置信度最高的那条作为代表
        # 颜色只要组里有一帧认出来就用它，别让表单留着上次的旧颜色
        color = next((r[3] for r in ranked if r[3]), None)
        # 展示组里最清晰的两帧（不同画面），方便核对
        shots = []
        for r in ranked:
            if r[2] and r[2] not in shots:
                shots.append(r[2])
            if len(shots) == 2:
                break
        out.append({"plate": best[0], "votes": len(g),
                    "conf": round(sum(r[1] for r in g), 2),
                    "crop": shots[0] if shots else None, "crops": shots,
                    "color": color})
    out.sort(key=lambda x: (-x["votes"], -x["conf"]))
    return out[:3]
