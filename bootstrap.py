"""让 `python app.py` 直接能跑：缺依赖时自动建 .venv、装好 requirements.txt，再用 .venv 里的 Python 重启。

只用标准库，语法也要兼容老 Python（macOS 自带的 python3 是 3.9），
这样版本不对时能给出提示，而不是报语法错误。
"""
import hashlib
import importlib.util
import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
VENV = os.path.join(ROOT, ".venv")
REQ = os.path.join(ROOT, "requirements.txt")
REQ_OCR = os.path.join(ROOT, "requirements-ocr.txt")
REQ_TORCH = os.path.join(ROOT, "requirements-torch.txt")
STAMP = os.path.join(VENV, ".shjj-requirements")  # 装好时 requirements.txt 的摘要，变了就补装
MIN, MAX = (3, 12), (3, 14)  # onnxruntime 1.32 只到 3.14
# 国内直连 PyPI 很慢（torch 上百 MB），默认走清华镜像，失败再退回 pip 默认源
INDEX = os.environ.get("SHJJ_PIP_INDEX", "https://pypi.tuna.tsinghua.edu.cn/simple")
CORE = ("flask", "requests", "cryptography", "qcloud_cos")
OCR = ("numpy", "cv2", "onnxruntime", "rapidocr_onnxruntime", "hyperlpr3")  # 按需：车牌/时间识别
TORCH = ("torch", "torchvision", "ultralytics", "lap")  # 可选：车辆自动检测
EXTRAS = {"ocr": (OCR, REQ_OCR), "torch": (TORCH, REQ_TORCH)}  # 网页里按需安装的组件


def has(mods):
    return all(importlib.util.find_spec(m) for m in mods)


def vcrt_ok():
    """Windows 上 onnxruntime 和 torch 都要 VC++ 运行库（msvcp140.dll），Python 自己不带；缺了只报 DLL 加载失败。"""
    if os.name != "nt":
        return True
    import ctypes
    try:
        ctypes.WinDLL("msvcp140.dll")
        ctypes.WinDLL("msvcp140_1.dll")
        return True
    except OSError:
        return False


def _ver_ok(v):
    return MIN <= tuple(v[:2]) <= MAX


def _want():
    return "Python 3.%d–3.%d" % (MIN[1], MAX[1])


def _die(msg):
    print("\n" + msg, file=sys.stderr)
    sys.exit(1)


def _venv_python():
    if os.name == "nt":
        return os.path.join(VENV, "Scripts", "python.exe")
    return os.path.join(VENV, "bin", "python")


def _find_python():
    """当前 Python 版本不对时，找装在别处的合适版本（如 Homebrew 的 python3.13）。"""
    minors = range(MAX[1], MIN[1] - 1, -1)
    if os.name == "nt" and shutil.which("py"):
        for m in minors:
            r = subprocess.run(["py", "-3.%d" % m, "-c", "import sys; print(sys.executable)"],
                               capture_output=True, text=True)
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout.strip()
    for m in minors:
        name = "python3.%d" % m
        dirs = ["/opt/homebrew/bin", "/usr/local/bin",
                "/Library/Frameworks/Python.framework/Versions/3.%d/bin" % m]
        found = shutil.which(name) or next(
            (os.path.join(d, name) for d in dirs if os.path.exists(os.path.join(d, name))), None)
        if found:
            return found
    return None


def _req_hash():
    with open(REQ, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def pip_install(req, log=None):
    """装一个 requirements 文件：先走镜像，失败再走 pip 默认源。

    log 为空时直接输出到终端（带 pip 自己的进度条）；否则逐行回调给 log。返回退出码。
    """
    rc = 1
    for extra in (["-i", INDEX], []):
        cmd = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check",
               "-r", req] + extra
        if log is None:
            rc = subprocess.call(cmd)
        else:
            p = subprocess.Popen(cmd + ["--progress-bar", "off"], stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True,
                                 encoding="utf-8", errors="replace")
            for line in p.stdout:
                log(line.rstrip())
            rc = p.wait()
        if rc == 0 or not extra:
            return rc
        (log or print)("镜像安装失败，改用 pip 默认源重试…")
    return rc


def ensure():
    in_venv = os.path.realpath(sys.prefix) == os.path.realpath(VENV)
    if not in_venv:
        if _ver_ok(sys.version_info) and has(CORE):
            return  # 自己配好的环境，直接用
        vpy = _venv_python()
        if not os.path.exists(vpy):
            base = sys.executable if _ver_ok(sys.version_info) else _find_python()
            if not base:
                _die("需要 %s，当前是 %d.%d（%s）。\n请从 https://www.python.org/downloads/ "
                     "安装后重新运行；Windows 安装时勾选 Add python.exe to PATH。"
                     % (_want(), sys.version_info[0], sys.version_info[1], sys.executable))
            print("首次运行：用 %s 创建虚拟环境 .venv …" % base, flush=True)
            if subprocess.call([base, "-m", "venv", VENV]) != 0:
                _die("创建虚拟环境失败，请确认 Python 安装完整后重新运行。")
        try:
            sys.exit(subprocess.call([vpy, os.path.join(ROOT, "app.py")] + sys.argv[1:]))
        except KeyboardInterrupt:  # Ctrl+C 子进程自己会处理，这里别再打一屏堆栈
            sys.exit(130)
    if not _ver_ok(sys.version_info):
        _die(".venv 是用 Python %d.%d 建的，需要 %s：删掉 .venv 文件夹后重新运行。"
             % (sys.version_info[0], sys.version_info[1], _want()))
    stamp = open(STAMP).read().strip() if os.path.exists(STAMP) else ""
    if has(CORE) and stamp == _req_hash():
        return
    print("安装依赖（约 10MB 下载）…", flush=True)
    if pip_install(REQ) != 0:
        _die("依赖安装失败：检查网络后重新运行。也可以手动安装：\n  %s -m pip install -r %s"
             % (sys.executable, REQ))
    importlib.invalidate_caches()
    with open(STAMP, "w") as f:
        f.write(_req_hash())
