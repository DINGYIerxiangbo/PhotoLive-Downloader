# 照片直播原图下载器 · PhotoLive Downloader

一个批量下载「照片直播」**原图**的小工具，按 **活动 / 日期** 自动分好文件夹，重名照片绝不覆盖。

支持四种形态、四个平台：

| 平台 | 链接示例 |
|---|---|
| PhotoPlus 图片直播 | `https://live.photoplus.cn/live/pc/39473517/#/live` |
| 享像派 xxpie | `https://www.xxpie.com/m/album?id=6acdf46a...` |
| 拍立享 pailixiang | `https://www.pailixiang.com/album_ia9758042220.html` |
| 喔图 alltuu | `https://m.alltuu.com/album/d3d0801.../?from=qrCode&menu=live` |

## ✨ 功能特性

- **下的是真·原图** —— 逐张下载原图（非压缩预览图），下载后校验字节数与接口声明一致
- **自动建二级目录** —— `<输出目录>/<活动名称>/<相册分组或拍摄日期>`
- **重名不覆盖** —— 同名不同图自动改名 `A (2).JPG`，映射关系持久化，续传结果稳定
- **断点续传** —— 中断后重跑自动跳过已完成照片
- **多线程并发 / 失败重试 / 签名过期自动刷新**
- **生成清单** —— 每个活动输出 `_下载清单.csv`（文件名 / 路径 / 拍摄时间 / 摄影师 / 原图链接 / 大小）

## 📦 三种使用方式

| 方式 | 目录 | 说明 |
|---|---|---|
| **Python 脚本** | `photo_live_dl.py` | 功能最全：多链接、命令行、`--only` 筛选、图形界面 |
| **浏览器插件** | `浏览器插件/` | Chrome / Edge MV3 扩展，页面上点一下即下，无需安装环境 |

> 完整的使用说明、参数表格、技术备忘见 **[使用说明.md](使用说明.md)**。

### 方式一：Python 脚本

```bash
# 单个活动
python photo_live_dl.py "https://live.photoplus.cn/live/pc/39473517/#/live" -o "D:\照片"

# 一次多个活动
python photo_live_dl.py "链接1" "链接2" -o "D:\照片"

# 只看信息不下载
python photo_live_dl.py --list "链接"

# 按拍摄日期分二级目录
python photo_live_dl.py "链接" --group date

# 图形界面
python photo_live_dl.py --gui
```

主要参数：`-o/--out` 输出目录 · `--group auto|date|album|none` 二级目录方式 · `--workers` 并发数（默认 10）· `--limit` 每组最多张数 · `--name` 自定义活动名 · `--only` 只下指定分组 · `--cookie` 私有相册 · `--dry-run` 只统计

### 方式二：浏览器插件

1. 打开 `chrome://extensions`（Edge 为 `edge://extensions`）
2. 右上角开启 **开发者模式**
3. 点 **加载已解压的扩展程序**，选择 `浏览器插件` 文件夹
4. 打开照片直播页面，右下角出现 **⬇ 下载原图** 按钮，点一下即可

> 插件文件存到浏览器默认下载目录。请先在 `chrome://settings/downloads` 关闭「下载前询问每个文件的保存位置」。详见 [浏览器插件/安装说明.md](浏览器插件/安装说明.md)。

## 📁 下载后的目录结构

```
下载\
├─ 2026年广东全民科普大赛总决赛\          ← 一级：活动名称
│   └─ 2026-10-17\                        ← 二级：拍摄日期 / 相册分组
│       └─ S2_05581.JPG
│
└─ 第40届全国青少年科技创新大赛 …\
    ├─ 2026-07-22\
    ├─ 2026-07-23\
    └─ 2026-07-29\
```

每个活动目录附带：`_下载清单.csv`、`_活动信息.json`、`.download_state.json`（续传状态，勿删）。

## 🔧 技术要点

- **架构**：平台适配器（Adapter）模式，新增平台 = 写一个 Adapter 子类
- **PhotoPlus / 喔图**：接口带时效签名，需按各自规则生成 `_s`/`md5` 签名
- **拍立享**：POST JSON，请求体带 `ak` 防爬签名
- **享像派**：公开接口，无需登录
- 各平台的接口、签名算法、字段说明详见 [使用说明.md](使用说明.md) 第六节

## 🗂 目录结构

```
PhotoLive-Downloader/
├── photo_live_dl.py          # 核心下载器（Python，含命令行 + GUI）
├── 使用说明.md                # 完整使用文档 + 技术备忘
├── 浏览器插件/                 # Chrome / Edge 扩展（MV3）
│   ├── manifest.json
│   ├── background.js          # 后台服务 + 四平台适配器
│   ├── content.js             # 页面右下角「下载原图」按钮
│   ├── popup.html / .js / .css # 弹窗面板
│   ├── icons/                 # 插件图标
│   └── 安装说明.md
├── app.ico / app_256.png     # 项目图标
└── README.md
```

## ⚠️ 免责声明

本工具仅用于下载**公开分享、你有权保存**的活动照片。请遵守活动方与平台的版权约定，勿用于任何商业或侵权用途。
