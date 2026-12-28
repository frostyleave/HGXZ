# 🍊 HGXZ - 黄果下载

自动下载黄果短剧 / 51短剧 / 香蕉短剧 / 黄豆短剧视频到指定目录，带 WebUI 管理界面。所有已注册站点每次任务都会运行；先完成全部站点的专辑元数据，再统一下载视频。

支持增量同步、失败重试、已有视频扫描识别，SQLite 记录下载状态。生成 Emby / Jellyfin 兼容的目录结构与 NFO 元数据。

---

## 功能特点

- **自动发现与下载** — 遍历分类页面，自动发现新专辑并下载全部剧集
- **HLS 逐段下载** — 独立短连接分段下载+自动重试，避免 CDN 长连接断流；支持 AES-128 流解密
- **增量同步** — 已下载完成的自动跳过，失败集进入冷却期后定时重试
- **Emby 兼容** — 自动创建 `tvshow.nfo`、`episodedetails.nfo` 和 `poster.jpg`，智能跳过无变化重写
- **自动线路解析与故障切换** — 每次任务前从线路页解析「线路 01/02/03」（发布页由 JS 异步渲染时自动读取其线路配置接口），优先使用线路 01；请求失败时自动切换其他线路与 `base_url`，恢复后自动切回
- **WebUI 管理** — 仪表盘统计、分类进度、海报墙专辑列表（订阅开关、分页、原创筛选、订阅筛选、上线/更新时间排序）、专辑详情页（固定高度剧集列表、可滚动）、实时日志（WebSocket 流式推送）、运行参数查看
- **Unraid 专属支持** — 提供现成的 Unraid Docker 图形化安装模板

---

## 目录与路径规划

| 用途 | 容器内路径 | Unraid 宿主机路径 | 说明 |
|------|------------|-------------------|------|
| **配置文件** | `/config` | `/mnt/user/appdata/HGXZ/config` | 存放 `config.json` |
| **状态库** | `/data` | `/mnt/user/appdata/HGXZ/data` | SQLite 状态数据库 `state.sqlite3`，以及未下载专辑的展示信息 `albums/<站点>-<ID>/`（album.json + 封面） |
| **运行日志** | `/logs` | `/mnt/user/appdata/HGXZ/logs` | 存放每日轮转日志 `hgxz.log` |
| **视频媒体库** | `/media` | `/mnt/user/QTZL/黄果` | 下载好的短剧视频与 NFO 元数据 |

---

## 一、Docker 镜像信息

- **镜像地址**：`ghcr.io/wx2cyj/hgxz:latest`
- **平台架构**：`linux/amd64`
- **镜像可见性**：**公开（public）**，无需登录即可直接拉取：

  ```bash
  docker pull ghcr.io/wx2cyj/hgxz:latest
  ```

---

## 二、Unraid 图形化配置部署指南

### 第一步：准备配置文件目录

在 Unraid 终端中执行以下命令，快速创建目录并将模板配置文件就位：

```bash
mkdir -p /mnt/user/appdata/HGXZ/config /mnt/user/appdata/HGXZ/data /mnt/user/appdata/HGXZ/logs /mnt/user/QTZL/黄果
```

将项目中的 `config.example.json` 复制到 `/mnt/user/appdata/HGXZ/config/config.json`：

```bash
curl -sSL https://raw.githubusercontent.com/wx2cyj/HGXZ/main/config.example.json -o /mnt/user/appdata/HGXZ/config/config.json
```

> 也可以通过 SMB 共享或 Unraid 文件管理器直接在 `/mnt/user/appdata/HGXZ/config/` 下创建并编辑 `config.json`。

---

### 第二步：添加 Unraid 容器模板

1. 在 Unraid 终端中，将本项目的模板文件下载到 Unraid 用户模板目录：
   ```bash
   curl -sSL https://raw.githubusercontent.com/wx2cyj/HGXZ/main/unraid/hgxz.xml -o /boot/config/plugins/dockerMan/templates-user/my-hgxz.xml
   ```
2. 进入 Unraid 网页端 **【Docker】** → 点击底部的 **【添加容器】（Add Container）**。
3. 在 **【模板】（Template）** 下拉菜单中选择 **`HGXZ`**（系统会自动填充所有配置项）。
4. 确认各项参数设置无误：

| 设置项 | 字段名 | 填写内容 | 说明 |
|--------|--------|----------|------|
| **名称** | Name | `HGXZ` | 容器名称 |
| **存储库** | Repository | `ghcr.io/wx2cyj/hgxz:latest` | 镜像地址（公开，无需登录） |
| **WebUI 端口** | Port: 8099 | `8099` | Web 界面访问端口，可按需修改 |
| **配置文件目录** | Path: /config | `/mnt/user/appdata/HGXZ/config` | 存放 config.json |
| **状态库目录** | Path: /data | `/mnt/user/appdata/HGXZ/data` | SQLite 数据库文件 |
| **日志目录** | Path: /logs | `/mnt/user/appdata/HGXZ/logs` | 运行日志 |
| **媒体目录** | Path: /media | `/mnt/user/QTZL/黄果` | 视频下载保存目录 |
| **时区** | Variable: TZ | `Asia/Shanghai` | 确保定时时间准确 |
| **每日同步时间** | Variable: SCHEDULE | `03:30` | 每天自动同步时间（HH:MM 格式，默认凌晨 03:30） |
| **文件权限掩码** | Variable: UMASK | `000` | 赋予生成文件完全读写权限，避免 Unraid SMB 权限问题 |
| **日志级别** | Variable: LOG_LEVEL | `INFO` | `INFO` 输出每步进度与耗时；`DEBUG` 额外输出每次 HTTP 请求和每个分片 |
| **运行参数** | Post Arguments | `--daemon` | 常驻后台运行 |

> 🌐 **关于网络代理配置（必读）：**
> 国内网络环境下 `huangguoai.com` 受限，**必须通过代理访问**，点击界面下方的 **【显示更多设置...】（Show more settings...）**：
> - `HTTP_PROXY` / `HTTPS_PROXY`：填入你的局域网 HTTP 代理地址（例如 `http://192.168.2.6:10086`，注意填真实局域网 IP，不可填 `127.0.0.1`）。
> - `NO_PROXY`：保持默认的 `127.0.0.1,localhost`。**切勿**将 `huangguoai.com` 加入直连白名单，否则会导致主站超时报错。

5. 确认无误后，点击最下方的 **【应用】（Apply）** 按钮。Unraid 将自动拉取镜像并启动容器。

---

### 第三步：访问与验证

1. 启动完成后，在 **【Docker】** 页面找到 `HGXZ` 容器，点击图标选择 **【查看日志】（Logs）**，确认看到 WebUI 启动日志。
2. 点击容器图标选择 **【WebUI】**，或直接在浏览器访问：
   ```
   http://[你的Unraid主机IP]:8099
   ```
3. 进入界面后即可查看仪表盘、专辑列表与实时同步日志。

---

## 三、Docker CLI 命令行运行（备用）

如果不使用 Unraid 模板，也可以直接在终端运行以下命令：

```bash
docker run -d --name HGXZ \
  --restart unless-stopped \
  -p 8099:8099 \
  -v /mnt/user/appdata/HGXZ/config:/config \
  -v /mnt/user/appdata/HGXZ/data:/data \
  -v /mnt/user/appdata/HGXZ/logs:/logs \
  -v /mnt/user/QTZL/黄果:/media \
  -e TZ=Asia/Shanghai \
  -e SCHEDULE=03:30 \
  -e UMASK=000 \
  -e HTTP_PROXY=http://192.168.2.6:10086 \
  -e HTTPS_PROXY=http://192.168.2.6:10086 \
  -e NO_PROXY=127.0.0.1,localhost \
  ghcr.io/wx2cyj/hgxz:latest
```

---

## 四、WebUI 界面说明

| 页面 | 内容 |
|------|------|
| **仪表盘** | 专辑总数/总集数、已下载集数与占用容量、完整专辑数、已订阅数、失败集数；分类进度条；最近完成的专辑 |
| **专辑列表** | 海报墙样式，按分类 / 状态 / 是否原创 / 订阅状态筛选、关键字搜索，分页浏览；排序第一项为更新时间、第二项为上线时间，默认为更新时间倒序（无更新时间的专辑按上线时间垫后），可一键切换正序 / 倒序；海报右下角标签显示连载中 / 已完结及集数，★ 即订阅开关；点击海报进入专辑详情页 |
| **专辑详情** | 独立详情页 URL（`/album/<站点>/<ID>`，可直接打开或刷新）：点击专辑卡片进入，浏览器前进/后退即可在列表与详情间切换，并恢复来源页签与列表滚动位置；封面、分类/原创/完结状态与下载进度、站点标签、站点与 ID、上线/更新时间（接口提供时）、已下载容量、最近下载时间、存储路径；固定高度的逐集状态列表（集数多时区域内滚动）；单独同步 / 订阅 / 重置失败 / 删除此专辑按钮 |
| **同步日志** | WebSocket 实时推送，支持按级别与关键字过滤、自动滚动开关、清屏 |
| **运行参数** | 只读展示当前生效的配置（当前线路、备用域名、媒体目录、重试次数、超时等） |

右下角浮动按钮（默认仅显示图标，鼠标悬停或键盘聚焦时展开文字）：

- **🔄 立即同步** — 全量遍历所有分类（更新所有专辑元数据），只下载**已订阅**专辑的新增剧集
- **📂 扫描已有** — 扫描媒体目录，把已存在的视频注册进状态库（不会重复下载）

> 订阅是本地状态：新发现的专辑默认未订阅，海报/详情页点 ☆ 订阅后，定时与手动全量同步才会下载它的视频。单专辑「同步此专辑」不受订阅限制。

> 分类接口返回的标签会存入状态库并在详情页展示；命中配置项 `filter.blocked_tags` 的专辑不会新增、不会下载，已存在的记录会从 WebUI 列表与统计中隐藏。点击专辑列表的「移除标签屏蔽资源」可同时删除这些记录及其媒体文件（不可恢复）。

> 详情页的「删除此专辑」为软删除：清理该专辑的媒体目录、封面与逐集文件，并把状态库记录标记为已删除；记录与剧集历史保留，但后续同步不会重新抓取/下载，WebUI 也不再展示（不可恢复）。

同步进行中时按钮自动禁用，定时任务与手动同步互斥，不会并发下载同一集。

---

## 五、命令行用法（容器内 / 本地）

daemon 模式由 `--daemon` 显式开启，其余子命令直接运行：

```bash
# 常驻模式（Docker 默认）：立即同步一次，之后每天定时同步，同时开启 WebUI
python -m HGXZ.cli --config /config/config.json --daemon

# 单次同步
python -m HGXZ.cli --config /config/config.json

# 只同步指定专辑（忽略冷却期，强制重试）
# 专辑 ID 在各站点独立，建议同时指定站点
python -m HGXZ.cli --config /config/config.json --only-site huangguo --only-id 12345
# 香蕉短剧的专辑 ID 是 UUID
python -m HGXZ.cli --config /config/config.json --only-site xiangjiao --only-id 8e36d897-7880-4acc-b3d2-cd7428e8f4a2
# 黄豆短剧的专辑 ID 是站点内字符串 ID
python -m HGXZ.cli --config /config/config.json --only-site huangdou --only-id b9821ca998b291c2
# 不指定 --only-site 时依次尝试所有站点，第一个解析成功的站点生效
python -m HGXZ.cli --config /config/config.json --only-id 12345

# 只写元数据（NFO/封面），不下载视频
python -m HGXZ.cli --config /config/config.json --metadata-only

# 扫描媒体目录，把已有视频注册进状态库
python -m HGXZ.cli --config /config/config.json --scan-existing

# 重建缺失或损坏的封面
python -m HGXZ.cli --config /config/config.json --rebuild-covers

# 限制范围，便于调试
python -m HGXZ.cli --config /config/config.json --max-albums 3 --max-episodes 2
```

在已运行的容器内执行子命令（镜像是常驻模式，需要覆盖入口参数）：

```bash
docker exec HGXZ python -m HGXZ.cli --config /config/config.json --scan-existing
```

---

> 站点地址、镜像线路页、分类与请求间隔均为各实现类的静态数据；`SITE_TYPES` 中注册的站点每次任务都会全部运行，`config.json` 无需（也不支持）选择站点。新增站点需实现 `IAiShortVideoSite` 并注册到 `SITE_TYPES`。
>
> 同步分两个阶段：先完成**所有站点**的专辑元数据（仅写状态库），全部结束后才开始下载视频。媒体文件按需生成：只有实际下载（或校验采纳已有）视频时才会创建目录并写入 `tvshow.nfo`、单集 NFO 与封面；未订阅、归属其他站点或整部下载失败的专辑不会在媒体目录留下空文件夹，其展示信息（album.json + 封面）保存在状态库目录下的 `albums/` 子目录供 WebUI 显示。榜单是**按页流式**处理的：榜单接口每返回一页，就直接用这一页的专辑数据写入状态库（接口不可用时回退 HTML 面板并逐部抓取详情页），再继续下一页，因此同步过程中专辑会逐页出现，中断时已处理页也不会丢失。

## 六、配置文件详细说明

配置文件路径：`/mnt/user/appdata/HGXZ/config/config.json`（完整模板见仓库根目录 `config.example.json`）

```json
{
  "download": {
    "root": "/media",
    "retries": 3,
    "minimum_duration": 3,
    "recheck_days": 7,
    "failure_cooldown_hours": 24,
    "episode_timeout": 1800
  },
  "filter": { "blocked_tags": ["男同"] },
  "state": { "database": "/data/state.sqlite3" },
  "log": { "directory": "/logs" }
}
```

| 参数项 | 说明 | 默认推荐值 |
|--------|------|------------|
| `download.root` | 视频下载根目录（对应容器内 `/media`） | `/media` |
| `download.retries` | 单集重试次数 | `3` |
| `download.minimum_duration` | 视频最短有效时长（秒），过滤无效视频（建议 3 秒以兼容短花絮） | `3` |
| `download.recheck_days` | 已完结专辑再次核查的间隔天数 | `7` |
| `download.failure_cooldown_hours` | 失败集的冷却等待时间（小时），避免重复无效请求 | `24` |
| `download.episode_timeout` | 单集下载总超时时间（秒） | `1800` |
| `filter.blocked_tags` | 标签屏蔽规则，可配置多个；专辑任一标签命中即不入库、不下载、不在 WebUI 显示 | `["男同"]` |
| `state.database` | SQLite 数据库文件路径 | `/data/state.sqlite3` |
| `log.directory` | 日志存放路径（对应容器内 `/logs`） | `/logs` |

---

## 七、Emby / Jellyfin 刮削结构

下载完成后的媒体库结构直接兼容 Emby 和 Jellyfin，无需额外刮削插件：

```
/mnt/user/QTZL/黄果/
├── AI短剧/
│   ├── 剧名A [huangguo-12345]/
│   │   ├── tvshow.nfo           # 剧集元数据（标题/分类/标签/完结状态）
│   │   ├── poster.jpg           # 剧集封面（自动解密）
│   │   └── Season 01/
│   │       ├── 剧名A.S01E01.mp4 # 视频文件
│   │       ├── 剧名A.S01E01.nfo # 单集元数据
│   │       ├── 剧名A.S01E02.mp4
│   │       └── 剧名A.S01E02.nfo
│   └── ...
└── AI漫剧/
    └── ...
```

在 Emby 中将 `/mnt/user/QTZL/黄果` 添加为**节目（电视节目）**类型的媒体库即可直接识别展示。

> 目录名使用 `[站点-专辑ID]` 后缀作为唯一标识（如 `[huangguo-12345]`、`[51hub-12345]`、`[xiangjiao-8e36d897-...]`、`[huangdou-b9821ca998b291c2]`）。各站点的专辑 ID 相互独立（黄果/51短剧为数字，香蕉短剧为 UUID，黄豆短剧为站点内字符串 ID），程序按「站点 + 站点内 ID」识别专辑；站点改标题时会沿用状态库中记录的目录，不会产生重复目录。不同站点出现同名专辑时只保留一条记录：新数据非本站原创则忽略，是本站原创则接管已有记录（保留已下载文件与目录）。

---

## 八、常见问题

| 现象 | 原因与处理 |
|------|-----------|
| 容器启动后立即退出并报 JSON 解析错误 | `config.json` 内容不合法或为空文件。检查文件是否为合法 JSON |
| 日志出现 `SSL: WRONG_VERSION_NUMBER` 或 `HTTP 404` | DNS 污染。确认 `HTTP_PROXY`/`HTTPS_PROXY` 已设置为局域网代理，且 `NO_PROXY` **不要**包含 `huangguoai.com` |
| 日志出现 `HTTP 403 Forbidden` | 缺少浏览器 UA 或站点风控。程序已内置浏览器 UA，若持续出现请降低 `request_interval` 之外的并发（程序本身为单线程顺序请求） |
| 某集一直失败 | 剧集可能已下架，失败会进入 24 小时冷却。可在 WebUI 点「重置失败」立即重试 |
| 界面看不到封面 | 优先使用榜单自带的明文封面，失败时回退站点封面接口与 og:image；若全部失败，日志中会有 `封面来源 ... 失败` 记录 |

---

## 许可证

仅供个人学习与自用。
