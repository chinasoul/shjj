# 上海交警 · 违法视频举报（本地 Web 工具）

在本机跑一个网页，把行车记录仪视频剪成符合要求的片段，辅助识别车牌，并在页面上完成举报。
所有数据只存在本机，服务只监听 `127.0.0.1`。

## 需要什么

- Python 3.10+
- Windows 还需要 Microsoft Visual C++ 2015-2022 运行库（torch 依赖 msvcp140.dll）：
  `winget install Microsoft.VCRedist.2015+.x64`，或从
  <https://aka.ms/vs/17/release/vc_redist.x64.exe> 下载安装。
- ffmpeg（剪辑视频用）：`brew install ffmpeg` / `winget install ffmpeg`，或从
  <https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases> 下载 Windows 版，解压后把
  `ffmpeg.exe` 所在目录加进 PATH（也可以在网页「设置」里填完整路径）。
- 车牌模型已放在 `models/hyperlpr3/`，不用另外下载。
- exiftool（可选，读取视频 GPS 用）：`brew install exiftool` / `winget install exiftool`，
  或从 <https://exiftool.org> 下载；也可以在设置里点「安装」（macOS 用 brew，Windows 用 winget）。
- APP 通道需要随申办登录凭证 TGT，见下方「TGT 怎么来」。

## 安装与启动

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python app.py
```

Windows 把 `.venv/bin/` 换成 `.venv\Scripts\`。浏览器打开 <http://127.0.0.1:8000>。

页面顶部有「随申办APP端举报」和「网页端举报」两个通道：前者用 TGT 提交；后者用手机号 + 短信登录
`sh.122.gov.cn/jb`，需要额外填身份证号和举证车辆号牌，只接收文字地址。

如果视频已经剪好（5–20 秒、H.264 MP4、≤70MB），上传后可直接点「直接使用整个视频」，不重新编码。

视频元数据里有 GPS 时，地址栏会出现「使用视频 GPS」，点一下自动定位并反查地址。

提交成功后，片段视频和举报信息（不含身份证号、姓名）会存到 `reports/`，不会自动清理；在「本地存档」tab
里可以看到每条的大小，按需删除视频或整条记录。同一个片段可以换一个违法行为再举报一次。
「举报历史」tab 查的是官方记录：网页平台和 APP 端各一块，需要对应的登录凭证。

上传和剪辑产物存在 `uploads/`、`clips/`，超过 24 小时自动清理。登录凭证保存在本机
`config.json`（权限 0600）。页面关闭、后台或失焦后，默认 20 分钟暂停网页通道保活、30 分钟退出进程
（`SHJJ_KEEPALIVE_IDLE_MIN` / `SHJJ_IDLE_EXIT_MIN` 可调）。端口用 `SHJJ_PORT` 改，默认 8000。

`config.json` 里只有配置、登录凭证和网页平台的举报记录，没有绝对路径，整份拷到另一台机器上能直接用
（拷完记得 `chmod 600`）；凭证有有效期，过期后重新登录或重新读 TGT。`reports/`、`models/` 不在里面，
要一起搬就单独拷这两个目录。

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

## 网络

`sh.122.gov.cn` 在部分网络会被 DNS 过滤。程序会用 DoH 查真实 IP，只覆盖本进程的解析，
不改系统 DNS；DoH 也被拦时可在系统 `hosts` 里手动指定 IP。

APP 通道的地址必须来自交警道路库（和官方「上海交警总队路名控件」同一个接口），否则提交时会报
「道路信息校验失败」。地图点选、搜索、视频 GPS 都会按坐标去查这个库，候选里会区分中环路外侧/内侧/匝道。
本机连不上 `sh.122.gov.cn` 时（比如公司网络过滤），会自动借 adb 连着的手机的流量去查，每次约 5 秒。

## 已知限制

- 浏览器：Chrome / Edge / Safari / Firefox 现代桌面版。浏览器放不了 H.265/HEVC 时会按需转一份
  720p H.264 预览代理；能原生播放的浏览器（如 macOS 上的 Safari/Chrome）直接播放，不转码。
  最终提交的片段始终用原片重编码。
- 系统：macOS（Apple 芯片自动用 GPU）、Windows / Linux（CPU 推理，偏慢）。
- 地图搜索用百度、瓦片用高德，需要联网并在国内使用。
- 提交依赖官方接口，接口变动可能导致失败。
