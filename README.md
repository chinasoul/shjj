# 上海交警 · 违法视频举报

## 使用步骤

1. 克隆仓库，或者下载 zip 压缩包解压
2. 运行 `python app.py`（或双击 `start.bat` / `start.command`），首次运行安装依赖需要一些时间
3. 推荐选择「推荐：自动识别」并安装 ffmpeg；如果你的行车记录仪带 GPS 功能，推荐再安装 exiftool

   <img src="docs/onboarding.png" width="520">

4. 按页面指引操作即可

## 功能

- 一站式举报，所有操作在一个网页里完成
- 支持自动识别车牌、车牌颜色、违法时间、违法地点

<img src="docs/recognize.png" width="800">

<img src="docs/report.png" width="800">

## 注意

- 需要 Python 3.12–3.14；Windows 还需要 Microsoft VC++ 运行库（一般电脑都已装过，新电脑可能没有），用于自动识别，缺了网页会提示安装
- 推荐用「网页端」举报，手机号登录后自动保活；「随申办 APP」可长期免登录，但要求较高：需要手机随申办 App 的登录凭证，所以需要 root。后期会考虑接入随申办登录
- 仅支持 Windows / macOS
- 自动识别用 HyperLPR3（Apache-2.0）和 YOLOv8n（AGPL-3.0），模型已放在 `models/`，二次分发请遵守许可
- 具体说明见 [使用说明.md](docs/使用说明.md)
