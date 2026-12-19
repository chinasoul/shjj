# 上海交警 · 违法视频举报（本地 Web 工具）

在本机跑一个网页，把行车记录仪视频剪成符合要求的片段，辅助识别车牌，并在页面上完成举报。
所有数据只存在本机，服务只监听 `127.0.0.1`。

## 需要什么

- Python 3.12–3.14（onnxruntime 1.32 只到 3.14；Windows 实测 3.12，macOS 实测 3.13），从
  <https://www.python.org/downloads/> 安装；Windows 安装时勾选 **Add python.exe to PATH**。
  Python 的第三方依赖不用自己装，首次启动会自动装好。
- ffmpeg（剪辑视频用）：首次打开网页的引导里没找到会自动用 brew / winget 安装。也可以手动
  `brew install ffmpeg` / `winget install ffmpeg`，或从
  <https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases> 下载 Windows 版，解压后把
  `ffmpeg.exe` 所在目录加进 PATH（也可以在网页「设置」里填完整路径）。
- 车牌模型已放在 `models/hyperlpr3/`（Apache-2.0），车辆检测模型 `models/yolov8n.pt`（Ultralytics，AGPL-3.0），都不用另外下载。
- exiftool（可选，读取视频 GPS 用）：`brew install exiftool` / `winget install exiftool`，
  或从 <https://exiftool.org> 下载；也可以在设置里点「安装」（macOS 用 brew，Windows 用 winget）。
- APP 通道需要随申办登录凭证 TGT，见下方「TGT 怎么来」。

## 安装与启动

双击 `start.command`（macOS）或 `start.bat`（Windows），或在项目目录里运行：

```bash
python3 app.py        # Windows：python app.py
```

首次运行会自动创建 `.venv` 并安装 `requirements.txt`（只含网页和提交，约 10MB 下载，默认走清华镜像，失败退回
PyPI；可用环境变量 `SHJJ_PIP_INDEX` 换源），装好后自动打开 <http://127.0.0.1:8000>。
当前 `python3` 版本不对时（如 macOS 自带的 3.9），会自动找 Homebrew 等处装的 3.12–3.14。
以后启动直接进 `.venv`，`requirements.txt` 有变化时自动补装。

### 车牌/时间识别（按需）

黄线处读车牌、读画面水印填违法时间，依赖 opencv、onnxruntime 等（下载约 100MB），首次启动不装。
首次启动的引导里选「推荐」会自动安装；选「手动」的，以后可以在「设置」里点「安装」，装好即可用，不用重启；
手动安装：`.venv/bin/pip install -r requirements-ocr.txt`。不装也能剪辑和提交，车牌、时间手动填。

### 车辆自动检测（推荐）

黄线处画面的车辆框用 YOLO 检测，依赖 torch 等（下载约 160MB），首次引导里选「推荐」会和识别组件一起装（共约 260MB）。
4K 画面里远一点的车牌主要靠它才找得到。没装时按车牌找车（整帧找车牌，
外扩成车框），找不到就照着画面手动填。需要时在「设置」里点「安装」，后台装好即可用，
不用重启；也可以手动 `.venv/bin/pip install -r requirements-torch.txt`（会连带装上识别组件）。

- Windows 上识别组件（onnxruntime）和 torch 都需要 Microsoft Visual C++ 2015-2022 运行库（msvcp140.dll），
  缺了识别整个用不了。网页会提示，并可在「设置」里点「安装运行库」（会弹管理员确认），或手动
  `winget install Microsoft.VCRedist.2015+.x64`，或从 <https://aka.ms/vs/17/release/vc_redist.x64.exe>
  下载安装；装好后重启本程序。

## 设置

打开设置会自动检测 ffmpeg / adb / exiftool：绿点表示可用，红点表示未找到；旁边的「安装」会调用
brew / winget，失败就按提示手动配置。设置修改后自动保存。

- **ffmpeg 路径**：默认用 PATH 里的 `ffmpeg`，也可填完整路径。
- **adb 路径**：读取 TGT、查看设备用，默认用 PATH 里的 `adb`。
- **exiftool 路径**：读取视频 GPS 用；需要先安装 exiftool。
- **百度地图 AK**：地址搜索用；留空用内置 key，量大可能被限流。
- **高德 Web服务 key**：可选。道路本身来自交警道路库，不依赖这个 key；它只决定地址里的附近 POI 和方位
  （如「中环路 湾流域城2期 东北」）用高德还是内置百度来查。填了和官方控件（基于高德）一字不差；
  连不上交警道路库时，也用它做备用反查。必须是「Web服务」类型，JS API key 不行。
- **车牌识别模型目录**：默认 `models/hyperlpr3`。

## TGT 怎么来（仅 APP 通道）

随申办网页版登录已关闭，CASTGC 只能从已登录的 App/模拟器里读：

- 已 root 的安卓手机 + adb：页面顶部点「从设备读取」；「查看设备」会显示序列号、型号和 Android 版本。
- 没有 root：用本机安卓模拟器的 root 模式（如 MuMu/LDPlayer）装随申办并登录，再通过 adb 读取。
- 也可以把别处拿到的 CASTGC 直接粘贴到页面顶部。

TGT 只保存在本机 `config.json`，读取后自动写入，重启不用重取；失效时拉取列表或提交会提示
重新读取。删除其中的 `tgt` 字段即可清除。

## 已知限制

- 浏览器：Chrome / Edge / Safari / Firefox 现代桌面版。浏览器放不了 H.265/HEVC 时会按需转一份
  720p H.264 预览代理；能原生播放的浏览器（如 macOS 上的 Safari/Chrome）直接播放，不转码。
  最终提交的片段始终用原片重编码。
- 系统：只支持 macOS（Apple 芯片自动用 GPU）和 Windows（CPU 推理，偏慢）。
- 地图搜索用百度、瓦片用高德，需要联网并在国内使用。
- 提交依赖官方接口，接口变动可能导致失败。
