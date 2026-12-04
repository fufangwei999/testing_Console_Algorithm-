# testing_console_algorithm

算法包分发 / 部署控制台：在浏览器里完成「选包 → 预演 → 部署 → 查看实时日志」，也可以直接在命令行批量分发。

## 功能

- **Web 控制台**（`webapp.py`）：包列表、部署预演、流水线进度、实时日志、多目标服务器终端
- **命令行部署**（`deploy_ai.py`）：从 S3 / FTP / SFTP / 本地目录拉包，解压后把 `Ai` 目录和 `libai_service.so` 分发到各目标服务器
- **传输校验**：sha256 全量校验、`.bak` 备份与保留期清理、失败重试、并发锁
- **多目标**：`config.yaml` 中 `servers.targets` 可配置多台目标机，按顺序逐个分发

## 目录结构

```
webapp.py              Web 控制台服务端（Flask）
deploy_ai.py           部署主逻辑（CLI 与 Web 共用）
deploy_lock.py         部署互斥锁
_selftest.py           自检脚本
upnp_map.py            UPnP 端口映射工具
web/                   前端静态页面（index.html / login.html / app.js / style.css）
start_bg.sh / stop.sh  后台守护启动与停止（含崩溃自动拉起）
tunnel.sh              内网穿透脚本
setup_conda_yolo26.sh  conda 环境初始化
config.example.yaml    配置模板（复制为 config.yaml 后填写）
requirements.txt       依赖
```

## 安装

```bash
python -m pip install -r requirements.txt
cp config.example.yaml config.yaml
# 编辑 config.yaml：填写 S3 凭据、目标服务器账号、Web 登录密码等
```

## 使用

```bash
# Web 控制台
python webapp.py                          # http://127.0.0.1:8770
python webapp.py --host 0.0.0.0 --port 9000
nohup ./start_bg.sh &                     # 后台守护启动，日志在 _logs/
./stop.sh

# 命令行部署
python deploy_ai.py <包名> --dry-run      # 只打印计划
python deploy_ai.py <包名> -y             # 直接执行
python deploy_ai.py <包名> -t B,C         # 只分发到指定目标
```

## 配置说明

`config.yaml` 不纳入版本库（已在 `.gitignore` 中），仓库只提供脱敏的 `config.example.yaml`：

- `servers.source.*`：源端（S3 / FTP / SFTP），由 `transport` 开关选择
- `servers.targets[]`：目标服务器连接信息与落地目录
- `match.*`：包名匹配规则、解压后 `Ai` / `lib` 目录约定
- `web.*`：监听地址、端口、登录账号密码、会话密钥、HTTPS 证书

凭据建议改用环境变量（`S3_ACCESS_KEY` / `S3_SECRET_KEY`）或只写 `password_sha256`，不要把明文密码提交到仓库。
# testing_Console_Algorithm-
# testing_Console_Algorithm-
