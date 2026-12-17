# testing_console_algorithm

算法包**分发部署** + **测试报告生成**控制台。一个 Flask 服务、两个页面：
左边管「把新算法包推到 60T/40T 两台机」，右边管「跑品类统计、出 HTML 分析报告」。

> 目标机器代号：`60T = B(192.168.13.70)`、`40T = C(192.168.8.240)`。配置里靠 `servers.targets[].note` 标注容量。

### 适用范围与前置条件（摘要）

- **本文是使用手册**；正式的功能范围、逐条约束（并发/上限/安全边界）与输出结构见 **[`docs/系统说明.md`](docs/系统说明.md)**。
- **适用**：算法包从 S3/FTP/SFTP/本地分发到目标机 B、C；在同一界面跑品类统计与 HTML 报告；单控制台实例（推荐单进程，多进程仅锁互斥、任务事件不共享）。
- **不适用**：算法推理/训练本身、两个业务脚本的内部逻辑、产线 MES 调度。
- **前置**：Linux + Python 3.8+；`flask/paramiko/PyYAML`；报告机另需 `pandas/openpyxl/pillow`；可用的 `config.yaml`；控制台能 SSH 到目标机且有写权限；页面二的数据目录必须是绝对路径且真实存在。
- **浏览器**：建议 HTTPS 或 `localhost` 访问（局域网 http 下剪贴板只能走降级链）。

---

## 目录

- [1. 这个东西解决什么问题](#1-这个东西解决什么问题)
- [2. 功能一览](#2-功能一览)
- [3. 架构与数据流](#3-架构与数据流)
- [4. 目录结构](#4-目录结构)
- [5. 环境要求](#5-环境要求)
- [6. 搭建（3 步起服务）](#6-搭建3-步起服务)
- [7. 配置详解](#7-配置详解)
- [8. 使用教程](#8-使用教程)
- [9. 命令行用法](#9-命令行用法)
- [10. 接口文档](#10-接口文档)
- [11. 运行时目录、任务与锁](#11-运行时目录任务与锁)
- [12. 排障手册](#12-排障手册)
- [13. 性能与优化](#13-性能与优化)
- [14. 开发与自检](#14-开发与自检)
- [15. 后续规划](#15-后续规划)

---

## 1. 这个东西解决什么问题

以前发版：手动从 S3/FTP 找包 → 下载 → 解压 → scp 到两台机 → 改权限 → 出错回滚。
现在：浏览器里选包 → 预演 → 点部署 → 看实时进度和日志，失败自动回滚，两台机顺序分发。
发完版就地就能在同一个界面里跑数据统计，出分析报告给人看。

三个入口，一套配置：

| 入口 | 干什么 | 适用 |
| --- | --- | --- |
| `webapp.py` | Web 控制台（两页） | 日常发版 + 出报告 |
| `deploy_ai.py` | 命令行部署 | 批量/脚本化/CI |
| `pipeline_runner.py` | 命令行跑统计+报告 | 调脚本、排障 |

---

## 2. 功能一览

**页面一 · 部署控制台**

- 包列表（按名字搜索、手动刷新、**显示最近更新时间**、默认时间倒序可切按大小、滚动分批加载），预演 dry-run 与正式部署
- 三阶段确认：`--dry-run` 打印清单 → Web 上「确认执行」→ 才开始写目标机
- 实时日志（SSE 推送）+ 阶段进度条（预检→匹配→下载→解压→定位→落包→上传→校验→切换→完成）
- sha256 全量校验、`.bak` 备份 + 保留期清理、失败重试、失败自动回滚
- 部署锁：别人在跑时按钮禁用 + 倒计时；卡死可强制结束；多标签页状态同步
- 部署完成给出两台机的「数据目录」，一键复制 / 一键带去报告台
- 多服务器终端：目录浏览、快捷指令、模板指令补全、复制模式、命令历史、Ctrl+C 中断
- 日志持久化：切页面/刷新不丢（`sessionStorage`），部署仍在跑会自动接回事件流

**页面二 · 报告生成台**

- 选机器（60T/40T）自动带出数据目录前缀与解释器
- 参数：`check_error` 品类ID、数据目录、输出目录、address、MODE、AUTO_MODE、样例图上限、品类编码表
- 执行位置：自动（本地能跑就本地，看不到就回退远端）/ 仅本地 / 仅远端
- 阶段：自检 → 统计整理 → 生成报告 → 完成；实时日志、产物打开/下载（本机版/分享版/明细 TXT）
- 解释器探测：一次 SSH 扫 `~/.venv`、`miniforge3/envs/*`、`miniconda3/envs/*`、项目 `.venv`、系统 python，逐个报三件依赖版本
- 页面切换：默认**页内 iframe**（不卸载控制台），也支持独立打开 `/pipeline` 多开

---

## 3. 架构与数据流

```
                        ┌──────────────────────────────┐
                        │  浏览器（单页两视图）          │
                        │  #console           #pipeline │
                        │   ├── /static/app.js          │
                        │   └── iframe /pipeline?embed=1│
                        └───────┬──────────────┬────────┘
                    SSE /api/stream/<tid>      │ SSE（iframe 内）
                                │              │
┌───────────────────────────────▼──────────────▼───────────────────┐
│ webapp.py（Flask）                                               │
│  TASKS{tid: Task}──_events[]  ──► /api/stream/<tid>?from=<seq>    │
│  DEPLOY_LOCK（_state/deploy_lock.json，带租约/心跳/僵尸回收）      │
│  PIPELINE_STATE（同时只允许一个报告任务）                          │
└──────┬─────────────────────────┬──────────────────────┬──────────┘
       │ 线程                    │ 子进程                │ 子进程（本地）
┌──────▼────────┐      ┌─────────▼─────────┐   ┌────────▼───────────┐
│ deploy_ai.py  │      │ 远端: pipeline_   │   │ 本机: pipeline_    │
│ S3/FTP/SFTP   │      │ runner.py + 两个  │   │ runner.py + 两个   │
│ → 目标机 B/C  │      │ 业务脚本（SSH）   │   │ 业务脚本           │
└──────┬────────┘      └───────────────────┘   └────────────────────┘
       │
┌──────▼───────────────────────────────────────────────────────────┐
│ 源端：S3(SeaweedFS)/FTP/SFTP/local   →   目标机 B、C 的 Ai + .so  │
└──────────────────────────────────────────────────────────────────┘
```

一次部署的事件流（前端按 `type` 分发）：

| 事件 | 含义 | 前端动作 |
| --- | --- | --- |
| `log` | 一行日志（带 level/src） | 追加到「执行日志」 |
| `phase` | 阶段切换（preflight/match/…） | 点亮阶段条 |
| `progress` | 传输进度 `done/total/label` | 更新进度条 |
| `plan` / `await_confirm` | 计划清单 + 等人工确认 | 弹出「确认执行/取消」 |
| `choices` | 包名命中多个候选 | 列出来让人选 |
| `result` | 部署完成，带 `targets[].data_dir` | 显示数据目录卡片 |
| `end` | 结束（rc） | 解锁按钮、提示成功/失败 |

报告任务的事件流：`log`、`phase`（check/stat/report/done）、`artifact`、`summary`、`end`。

---

## 4. 目录结构

```
webapp.py              Web 控制台服务端（Flask，两页共用，含登录/锁/SSE）
deploy_ai.py           部署主逻辑（CLI 与 Web 共用；S3 签名自实现，不用 boto3）
pipeline_runner.py     报告生成台执行适配层（子进程跑两个业务脚本，输出协议行）
deploy_lock.py         部署互斥锁（租约+心跳+僵尸回收，落盘多进程互斥）
upnp_map.py            UPnP 端口映射工具（可选）
web/                   前端静态页
  index.html           页面一：部署控制台（含报告台 iframe 容器）
  pipeline.html        页面二：报告生成台（?embed=1 时隐藏顶栏）
  login.html           登录页
  app.js / pipeline.js 两页脚本
  style.css            两页共用样式
config.example.yaml    配置模板 → 复制成 config.yaml
_config_local.yaml     自检用的 local 模式配置（mock 路径，勿用于生产）
docs/系统说明.md        正式功能与约束规格（对象/范围、前置条件、限制、输出结构）
start_bg.sh            后台守护启动（崩溃 5 秒自动拉起）
stop.sh               停止守护 + webapp
tunnel.sh             反向 SSH 隧道（无公网 IP 时把控制台发布出去）
setup_conda_yolo26.sh 装 Miniconda + 建 yolo26 环境（ARM64）
_selftest.py           本地回归测试（mock 两台机，跑 170+ 项断言）
requirements.txt       Web/CLI 依赖
```

---

## 5. 环境要求

| 项 | 要求 |
| --- | --- |
| 系统 | Linux（在 Jetson aarch64 与 x86 上都跑过）、macOS 可跑 CLI |
| Python | 3.8+（远端 40T 是 3.8，本机 3.10） |
| Web 依赖 | `flask>=3.0`、`paramiko>=2.8`、`PyYAML>=5.4` |
| 报告依赖 | `pandas`、`openpyxl`、`pillow`（只报告台需要） |
| 网络 | 控制台能到源端（S3/FTP）与目标机 22 端口；报告台要么本地能看到数据目录，要么能 SSH 到目标机 |

---

## 6. 搭建（3 步起服务）

### 6.1 装依赖

```bash
cd /path/to/testing_console_algorithm
python3 -m pip install -r requirements.txt

# 报告台要用的三个包（装到「跑报告的那个解释器」里）
python3 -m pip install pandas openpyxl pillow
```

ARM64 机器想一步到位（Miniconda + yolo26 环境 + 依赖）：

```bash
bash setup_conda_yolo26.sh        # 装到 ~/miniconda3/envs/yolo26
```

### 6.2 写配置

```bash
cp config.example.yaml config.yaml
vi config.yaml      # 至少改：源端连接、两台目标机、web.auth.password、pipeline.scripts_dir/category_xlsx
```

`config.yaml` 已在 `.gitignore` 里；想用别的路径：`export DEPLOY_CONFIG=/path/to/xxx.yaml`。
逐字段说明见 [第 7 节](#7-配置详解)。改完可先验证：

```bash
python3 -c "import deploy_ai as c; print(c.resolve_endpoints(c.load_config('config.yaml'))[2])"
```

### 6.3 起服务

```bash
# 前台（调试）
python3 webapp.py

# 后台守护（推荐：崩了 5 秒自动拉起，关终端不影响）
nohup ./start_bg.sh &
./stop.sh                 # 停止

# 指定端口 / 日志目录
nohup ./start_bg.sh 9000 --log /var/log/ai-console &
```

打开 `http://<本机IP>:8770/`，用 `web.auth.username / password` 登录。

HTTPS（推荐，剪贴板 API 只有安全上下文才可用）：

```bash
python3 webapp.py --self-signed          # 自签证书，浏览器点「继续访问」
python3 webapp.py --cert _cert/web.crt --key _cert/web.key
```

公网访问（两条路，选一）：

```bash
# A. 路由器端口映射 → 直接映射 8770
# B. 没有公网 IP / CGNAT：反向隧道
./tunnel.sh nvidia@1.2.3.4               # 公网主机:8770 → 本机:8770
./tunnel.sh nvidia@1.2.3.4 18770 8770 nginx   # 公网侧只绑 127.0.0.1，用 nginx 反代
```

> 对外监听务必：改强密码、开 HTTPS、必要时改 `web.access_token`。

---

## 7. 配置详解

`config.yaml` 分 8 段。下面只列「会踩坑的」字段，其余见 `config.example.yaml` 注释。

### 7.1 `transport` + `servers.source.*`

`transport` 是开关：`s3` / `ftp` / `sftp` / `local`，决定用 `servers.source` 下哪一套（可以三套都留着，改一个字母切换）。

| 字段（S3） | 说明 |
| --- | --- |
| `endpoint` | `http://host[:port]`，也可以是 `https://` |
| `host_header` | endpoint 写成裸 IP 时必须补，网关按 Host 头路由；否则 404 |
| `bucket` / `root` | 桶名 / 桶内前缀（留空=桶根） |
| `access_key` / `secret_key` | 留空读环境变量 `S3_ACCESS_KEY` / `S3_SECRET_KEY` |
| `verify` | https + 自签证书时设 `false` |

S3 只用到 ListObjectsV2 / HeadObject / GetObject 三个只读接口，SigV4 自己实现，**不需要装 boto3**。

### 7.2 `servers.targets[]`

| 字段 | 说明 |
| --- | --- |
| `name` | 目标名（`-t B`、页面按钮都用它） |
| `note` | 只用于界面显示，写 `13.70-60T` 这种；报告台的 `machine_map` 靠它识别机器 |
| `paths.landing` | 原包落地目录；留空 `""` = 只分发 Ai/.so，不落包 |
| `paths.ai_parent` | 最终落地 `<ai_parent>/Ai` |
| `paths.lib` | `libai_service.so` 的目标目录 |
| `password` / `key_file` | 二选一，`~` 会展开 |

### 7.3 `match`

包名匹配规则。`search_depth` 是源目录下钻层数，**S3 上限 4**（路径里 `/` 不能超过 4 段）。
`payload_root` 是解压后先进入的子目录，再在里面找 `Ai` / `lib`。

### 7.4 `behavior`

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `confirm` | true | CLI 执行前等 y；Web 走页面确认，不看它 |
| `keep_bak_days` | 2 | `.bak` 保留天数，按文件名里的时间戳清理 |
| `sudo` | false | 目标目录属主就是登录用户时保持 false |
| `sudo_fallback` | true | sudo 要密码时降级为当前账号；false=直接报错 |
| `verify_sha256` | true | 全量校验；S3 的 ETag 不是 sha256，会自动降级为大小校验 |
| `retries` | 3 | 单文件失败重试 |

### 7.5 `web`

| 字段 | 说明 |
| --- | --- |
| `host` / `port` | 监听地址端口；默认取配置，可被 `--host/--port` 覆盖 |
| `auth.username` / `password`（或 `password_sha256`） | 登录账号；`password_sha256` 生成：`python3 -c "import hashlib;print(hashlib.sha256(b'密码').hexdigest())"` |
| `session_days` | 「记住我」有效天数 |
| `secret_key` | 会话签名密钥，留空自动生成存 `.web_secret` |
| `access_token` | 脚本用：`?token=xxx` 或 `X-Auth-Token: xxx` |
| `allow_insecure` | 对外监听且完全没鉴权时是否放行，默认 false（拒绝启动） |
| `tls.cert` / `tls.key` | HTTPS 证书；或启动加 `--self-signed` |

登录失败 5 次锁 5 分钟（`FAIL_LIMIT` / `FAIL_WINDOW`）。

### 7.6 `pipeline`

| 字段 | 说明 |
| --- | --- |
| `python` | 本机跑报告用的解释器，留空=控制台自身 python |
| `scripts_dir` / `script_stat` / `script_report` | 两个业务脚本的位置 |
| `address` | 数据目录下的预测标签子目录（脚本 2 的 `address`） |
| `mode` / `auto_mode` | 1=可见光 2=高光谱 3=高光谱可见光；0=手动 1=遍历 2=混合 |
| `sample_image_limit` | 每个二级明细最多嵌几张样例图 |
| `auto_chain` | 统计成功后自动接报告（否则分两步点） |
| `category_xlsx` / `pinglei_name` | 品类编码表 / 输出品类目录名（留空取数据目录名） |
| `machine_map` | 机器代号 → `targets[].name`，如 `{"60T": "B", "40T": "C"}` |
| `remote_work_dir` / `remote_python` | 远端执行时脚本上传位置 / 兜底解释器 |
| `machines.<代号>` | 按机器覆盖 `python`、`category_xlsx` 等 |

解释器优先级：页面「解释器 python」> `pipeline.machines.<tag>.python` > `pipeline.python`（本机）/ `pipeline.remote_python`（远端）。

---

## 8. 使用教程

### 8.1 部署：从选包到上线

1. 左栏「服务器A 候选包」找到包（可搜索、可点 ↻ 从源端重拉）。名字可只写主名，会自动补 `.tar.gz/.tar/.tgz`。
2. 先点 **预演 (dry-run)**：会真下载解压，但不写目标机，用来确认清单对不对。
3. 点 **全部部署**（或某台机器的按钮）：弹出计划清单 → **确认执行**。
4. 右栏看阶段条和日志滚动；两台机按顺序分发，每台：上传临时区 → sha256 → 备份 `.bak` → 切换 → 清理。
5. 结束：成功会显示「数据目录」卡片，`复制数据目录` / `去第二页 →` 直接带去报告台；失败则自动回滚，日志里有原因。

按钮状态是全局同步的：别的网页/同事正在部署 → 你的按钮禁用并显示倒计时；点 **强制结束** 可以打断卡死任务（目标机可能已写了一半，需人工确认）。

### 8.2 服务器终端

- 上方 `B / C` 是两台机的独立会话（各自的 cwd、输出、历史），切换互不影响。
- 目录区：点文件夹进入，点文件把**完整路径**复制走；`↑` 回上级；`↻` 刷新。
- 目录搜索：输入框默认**只过滤当前目录**（不区分大小写、包含匹配，显示「匹配 N / 共 M」，`Esc` 清空）；点「深度搜索」则在目标机上 `find` 递归查找当前目录下的子项（最多 3 层、最多 200 条、15 秒超时），结果可点目录进入、点文件复制路径，与普通列表操作一致。
- 快捷指令：`ls -lh`、`df -h`、`nvidia-smi`、进程检查… 点击即执行，`Shift+点击` 只填入不执行。
- 模板指令：`lyzh_test_execute` / `mainCalPercision` 点一下填入前缀（`./xxx ./Ai/det/Yy ./`），再点上方**文件名**补全后两个参数（第四参数后缀自动从 `./Ai/det/Yy` 读第一个名字）。
- 复制模式（📋）：开启后 `Ctrl+点` 文件夹 = 复制名称，右键 = 复制完整路径；不开复制模式时右键复制名称。
- 快捷键：`↑/↓` 历史、`Tab` 补全、`Ctrl+↑` 上级、`Ctrl+C` 中断、`Ctrl+L` 清屏、`Esc` 关闭复制模式/清空输入。
- 同一台机同时只允许一条测试指令（锁 + 倒计时 + 强制结束），避免两个人同时跑把机器拖死。

### 8.3 报告生成台

1. 选机器 `60T·B` / `40T·C`，自动带出数据目录前缀与解释器（点「检测环境」可扫一遍候选 python）。
2. 填 `check_error`（品类 ID，逗号/分号/空格分隔），确认数据目录（可从第一页复制或点「粘贴」）。
3. 选执行位置：
   - **自动**：本机能 stat 到数据目录就地跑；看不到就把 `pipeline_runner.py` + 两个脚本上传到目标机跑，产物按需 SFTP 取回。
   - **仅本地 / 仅远端**：不自动切换。
4. 点「开始统计并生成报告」（或「仅生成报告」跳过统计）。
5. 右栏：阶段条、日志（可复制/清空/自动滚动）、产物列表（报告本机版、分享版、明细 TXT，可打开/下载）。
6. 产物文件名带机器后缀，如 `TEST_xxx_60T_B_report.html`；60T 与 40T 各自独立产出，不会互相覆盖。

页面切换与多开：

- 顶部「报告生成台」是**页内切换**（iframe），控制台的日志/终端/事件流都不会被卸载；地址栏会变成 `/#pipeline`，刷新还停在报告台。
- 想并排两个显示器：直接新开标签访问 `/pipeline`（独立页，功能一样）。
- 切走再回来，两边的日志都在（`sessionStorage`，最后 1200 行）；如果切走时部署/报告还在跑，回来会自动**接回事件流**继续刷。

### 8.4 复制失败怎么办

浏览器在 `http://局域网IP` 下不提供剪贴板 API，代码会依次降级：异步剪贴板 → `execCommand` → IE `clipboardData` → 弹框让你手动 `Ctrl+C`。
想彻底不用降级：用 HTTPS 或 `localhost` 访问。

---

## 9. 命令行用法

### 9.1 `deploy_ai.py`

```bash
python3 deploy_ai.py <包名> --dry-run          # 只打印计划，不动文件
python3 deploy_ai.py <包名> -y                 # 跳过确认直接执行
python3 deploy_ai.py <包名> -t B               # 只发到 B
python3 deploy_ai.py <包名> -t B,C -v          # 两台 + 调试日志
python3 deploy_ai.py <包名> -c other.yaml      # 用别的配置
python3 deploy_ai.py <包名> --keep-work        # 保留 _work 临时目录（排障）
python3 deploy_ai.py <包名> --transport local  # 临时覆盖源端传输方式
```

退出码：`0` 成功 / `1` 未匹配 / `2` 连接失败 / `3` 解压失败 / `4` 权限不足 / `5` 校验失败 / `6` 已回滚 / `7` 配置或参数错误。

### 9.2 `pipeline_runner.py`

Web 端就是拿它当子进程跑；单独跑用于调脚本：

```bash
python3 pipeline_runner.py --stage all \
  --stat-script  /path/2_all算法单独品类统计_ffw迭代5.py \
  --report-script /path/3_分析数据迭代16_HTML生成.py \
  --data-dir /path/to/bin/TEST_xxx \
  --check-error 83,86,109 \
  --category-xlsx /path/瓶子编码表.xlsx \
  --machine-label "60T · B"
```

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--stage` | all | `stat` / `report` / `all` |
| `--data-dir` | 必填 | 脚本 2 的 `target_folder` |
| `--stat-root` | `<data_dir>/数据结果统计` | 统计输出 |
| `--out-dir` | `<stat_root>/analysis_output` | 报告输出 |
| `--address` | `00_output_pred_label_distribute_revised` | 预测标签子目录 |
| `--check-error` | 空 | 品类 ID（逗号/分号） |
| `--mode` / `--auto-mode` | 1 / 0 | MODE / AUTO_MODE |
| `--pinglei-name` | 空 | 品类目录名，空=数据目录名 |
| `--category-xlsx` | 空 | 品类编码表 |
| `--sample-limit` | 100 | 样例图上限 |
| `--machine-label` | 空 | 机器标签，写进报告徽标 |

它和 Web 之间靠「协议行」通信：`__PHASE__:xxx`、`__ARTIFACT__:{json}`、`__SUMMARY__:{json}`，其余行当普通日志。

---

## 10. 接口文档

所有接口需登录（cookie）或带 `?token=` / `X-Auth-Token`。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` `/pipeline` | 两个页面（`/#pipeline` 直接开报告台视图） |
| GET/POST | `/login` `/logout` | 登录页 / 退出 |
| GET | `/api/config` | 环境信息：源端、目标清单、阶段名 |
| GET | `/api/packages` | 包列表：`?kw=` 过滤、`?sort=time|size`、`?offset=&limit=`（默认 300、上限 500）、`?refresh=1` 强制重拉；返回 `items[].mtime` 并支持 `If-None-Match` → 304 |
| POST | `/api/deploy` | 发起部署 `{name, dry_run, target, client}`；`client` 是幂等键，重复点击复用同一任务 |
| GET | `/api/deploy/status` | 当前锁 `busy[]` + 正在跑的部署 `deploy{task_id,title,running_sec}` |
| POST | `/api/deploy/force` | 强制结束部署/测试指令 |
| GET | `/api/deploy/events` | 全局锁事件流（多网页按钮同步） |
| POST | `/api/exec` | 终端执行 `{command, cwd, target}` |
| POST | `/api/task/<tid>/confirm` `/api/task/<tid>/stop` | 确认计划 / 停止任务 |
| GET | `/api/browse` | 目录列举 `?target=B&path=...`（最多 2000 条，超了带 `truncated`） |
| GET | `/api/search` | 目录递归搜索 `?target=B&path=...&kw=xx&depth=3&limit=200`（只读、限 `ai_parent` 之下，15 秒超时） |
| GET | `/api/quick/probe` | 模板指令第四参数探测（`./Ai/det/Yy` 下第一个名字） |
| GET | `/api/pipeline/config` | 机器清单、默认值、依赖、`busy`（正在跑的报告任务） |
| GET | `/api/pipeline/env` | 探测候选解释器与依赖版本（60 秒缓存） |
| POST | `/api/pipeline/run` | 启动报告任务 `{stage, machine, where, check_error, data_dir, ...}` |
| POST | `/api/pipeline/stop/<tid>` | 停止报告任务（本地杀进程组 / 远端关通道） |
| GET | `/api/pipeline/report` | 打开/下载产物（白名单校验，远端按需取回） |
| GET | `/api/pipeline/pathinfo` | 地址存在/可写检查（本地 + 可选远端） |
| GET | `/api/stream/<tid>` | 通用 SSE，`?from=<seq>` 或 `Last-Event-ID` 支持续传 |

---

## 11. 运行时目录、任务与锁

| 路径 | 内容 | 说明 |
| --- | --- | --- |
| `logs/` | `deploy_YYYYmmdd_HHMMSS.log` | 每次部署的完整日志 |
| `_logs/` | `stdout.log` `error.log` `watchdog.log` `*.pid` | 守护进程与 Web 服务日志、PID |
| `_work/` | 下载/解压临时目录、报告产物拷贝 | 结束自动清理；`--keep-work` 保留 |
| `_state/` | `deploy_lock.json` | 锁状态落盘，多个进程/实例之间互斥 |
| `.web_secret` | 会话签名密钥 | 首次启动自动生成 |

- **任务**：每次部署/终端命令/报告都是一个 `Task`，事件存内存队列（最多 2 万条），SSE 按 `seq` 增量拉。结束超过 6 小时或总数超 120 的旧任务自动回收（`TASK_TTL_SEC` / `TASK_KEEP_MAX`）。
- **部署锁**：租约 60s、线程每 5s 心跳、15 分钟无进展判卡死、单任务绝对上限 1 小时、等确认最多 15 分钟；僵尸会被自动回收并释放。
- **报告任务**：`PIPELINE_STATE` 全局只允许一个，防两个人同时跑同一份数据。

---

## 12. 排障手册

| 现象 | 原因 / 处理 |
| --- | --- |
| `S3 域名解析失败` | 这台机没有该域名 DNS：① `/etc/hosts` 指到网关 IP；② endpoint 改 IP + 补 `host_header` |
| 部署按钮灰着 / 提示「XX 正在执行」 | 有人/别的标签页在跑；等倒计时或「强制结束」。锁状态在 `_state/deploy_lock.json` |
| `sudo 需要密码` | 目标目录不归登录用户：`behavior.sudo: false`，或给免密 sudo（`sudo -n true` 能过） |
| 解压失败 / CRC 不通过 | 包被截断或不是 tar：源端重新上传；`--keep-work` 留现场 |
| `sha256 校验失败` | 传输中断/磁盘满；查目标机 `df -h`，重跑（会自动重试 3 次） |
| 报告台提示缺 `pandas/openpyxl/pillow` | 换解释器（检测环境→一键采用），或 `python -m pip install pandas openpyxl pillow` |
| 报告台「看不到数据目录」 | 控制台本机没挂载 → 选「仅远端」或保持「自动」（会 SFTP 上传脚本到目标机跑） |
| 复制没反应 / 提示复制失败 | 局域网 http 下只能降级；用 HTTPS 或 `localhost`（见 8.4） |
| 切页面日志没了 | 已修：`sessionStorage` 持久化 + 自动接回；强刷一次页面确认 |
| 端口被占用 | `ss -ltnp | grep 8770`；或 `./stop.sh` 后换端口 `nohup ./start_bg.sh 9000 &` |
| 改了 config 不生效 | 配置按 mtime 自动失效重载；页面点「刷新状态」或重启服务 |

看日志：`tail -f _logs/stdout.log _logs/error.log`；单次部署细节看 `logs/deploy_*.log`。

---

## 13. 性能与优化

已做的、可感知的点：

| 位置 | 优化 | 收益 |
| --- | --- | --- |
| 后端配置 | `_load_cfg()` / `_targets()` 按文件 mtime 缓存 | 每次 API 不再重复解析 YAML |
| 包列表 | 60s 进程内缓存 + 后台预热线程（启动拉一次、每 60s 刷新） | 首屏直接命中内存，不再等源端 LIST |
| 包列表 | 服务端分页（默认 100/批，上限 500）+ `ETag`/304 | 数千条也只传一页；重复请求零传输 |
| 包列表 | `walk_files_meta` 一次列举带 mtime（S3 用 LastModified、SFTP 用 listdir_attr） | 不再逐文件 HEAD/stat，SFTP 少 N 次往返 |
| 后端任务 | 结束任务按 TTL/数量回收，SSE 事件上限 2 万 | 长时间运行不会把内存吃满 |
| 后端目录 | `/api/browse` 单次最多 2000 条 + `truncated` 标记 | 超大目录不再一次吐几百 KB JSON |
| 后端日志 | 传输用 `listdir_attr` 一次往返拿 size | 目录列举少 2 次 stat/文件 |
| 前端日志（控制台） | 队列 + `requestAnimationFrame` 合帧写入，DOM 上限 3000 行 | 高频日志不卡输入 |
| 部署进度 | 后端按「≥150ms 或 ≥1%」节流，前端按帧合并写 DOM；进度条改 `transform` 合成动画 | 大包部署时浏览器 CPU 明显下降，进度仍连续 |
| 锁 UI | 每秒只更新倒计时文字，按钮可用性只在锁集合变化时重算 | 部署期间不再每秒重刷一批按钮属性 |
| SSE 增量 | `Task` 按 `_base_seq` 切片，O(新增) 而非每次全量扫描 | 日志量大时推送不再退化成 O(N²) |
| 前端日志（报告台） | 30ms 批量 append + 每批只改一次计数/滚动 | 统计脚本几千行输出不再逐条重排 |
| 前端持久化 | 2 秒 + 脏标记合并写 `sessionStorage`（切页/隐藏时强制落盘），每块 1200 行 / 700KB | 切页不丢日志，部署期间也不持续序列化大数组 |
| 前端目录 | 会话内缓存 `items`，只有切目录才重新拉 | 切服务器不重复 SSH |
| 前端包列表 | 首屏 100 条 + 滚到底自动加载下一批；相对时间每分钟只更新文字 | 数千条也不卡主线程 |
| 页面切换 | 报告台用 iframe 常驻，只切 `display` | 切换零重载，事件流不断 |

还可继续做（见规划）：SSE 日志批量下发、报告产物分块下载、终端输出虚拟滚动。

---

## 14. 开发与自检

```bash
python3 _selftest.py        # 本地回归：mock 两台机 + Flask test_client，170+ 断言
```

自检用 `_config_local.yaml` + `_mock/` 目录，不会碰真实服务器。覆盖：正常/未匹配/坏包/回滚/权限/备份清理、锁与僵尸回收、报告台参数校验与越权拦截、任务回收等。

改代码的约定：

- 业务逻辑只写在 `deploy_ai.py`，Web 层只做「参数校验 + 起线程 + 推事件」，不要复制一份逻辑。
- 前端两页脚本各自独立（没有模块系统），公共行为靠「约定」：日志都走 `appendLine` / `appendLog`，复制都走 `copyAndToast`。
- 新增阶段：`deploy_ai` 里 `phase_hook` 发 `phase`，`webapp.STAGES` 里登记名字，前端自动点亮。
- 新增接口：记得加鉴权、参数校验、错误码；产物类接口必须走白名单（参考 `/api/pipeline/report`）。

---

## 15. 后续规划

**近期（1–2 周，稳定性优先）**

1. SSE 日志合批下发（服务端 100ms 合并同阶段日志），减少小包往返。
2. 部署任务断点重连接口化：`/api/deploy/status` 已有 `deploy`，补齐「按 tid 回放 + 前端自动接」的完整链路测试。
3. `_selftest` 补前端关键路径（iframe 切换、日志持久化）的浏览器级用例。

**中期（1 个月，可用性）**

4. 历史记录页：把 `logs/deploy_*.log` 结构化入库（SQLite），支持按包/时间/结果检索与重放。
5. 报告台任务队列：当前全局只允许一个报告任务，改成按机器并行 + 排队。
6. 终端输出虚拟滚动（只渲染可视区），支撑 `tail -f` 级别的输出。
7. 部署前后置钩子（`pre_deploy` / `post_deploy` 命令），接入产线自检脚本。

**长期（季度级，产品化）**

8. 多用户与权限（管理员/只读/仅报告），操作审计。
9. 配置中心化：把 `config.yaml` 收到服务端数据库，页面内编辑 + 版本回滚。
10. 打包成容器镜像 + systemd unit，一键部署到新机器。
11. 指标与告警：部署耗时趋势、失败率、目标机磁盘水位接入 Prometheus。

---

## 附：一页速查

```bash
cp config.example.yaml config.yaml && vi config.yaml
python3 -m pip install -r requirements.txt
nohup ./start_bg.sh &                      # 起服务：http://<IP>:8770
python3 webapp.py --self-signed            # 需要 HTTPS（剪贴板/局域网推荐）
./stop.sh                                  # 停止
python3 deploy_ai.py TEST_xxx -y -t B      # 命令行发一台
python3 _selftest.py                       # 自检
tail -f _logs/error.log                    # 看错误
```
