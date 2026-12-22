# Shop PM Agent 源码交接

版本日期为 2026 年 12 月 9 日。Shop PM Agent 提供 SeaTalk 文字私聊，以及面向已绑定 PM 的 Zoom 静音代听、转录处理和会后纪要回传。

## 源码导览

| 目录或文件 | 用途 |
| --- | --- |
| `shop-agent-websocket/receiver.py`、`chat.py` | SeaTalk WebSocket、私聊身份校验、独立的对话上下文、Codex 文本回复 |
| `shop-agent-websocket/recall_trial.py`、`recall_*.py`、`zoom_jobs.py` | Recall.ai 入会、签名回调、转录接收和 SeaTalk 纪要投递 |
| `scripts/shirley_bot_meeting.py` | 共享会议桥。Shop PM Agent 使用 `--profile shop-agent` |
| `scripts/listening_minutes.py`、`semantic_minutes.py`、`company_minutes_model.py` | 纪要结构、生成、复核及公司 Codex 接入 |
| `templates/`、`config/` | 纪要和授权模板、示例配置、运行依赖 |
| `vendor/`、`container/` | 所需的 SeaTalk SDK 和共享模块，以及可选的 Joinly 浏览器代听源码和容器扩展 |

## 本地验证

建议使用 macOS 和 Python 3.12。从解压后的项目根目录执行以下命令。单元测试使用模拟数据。

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -B -m unittest discover -s shop-agent-websocket -p 'test_*.py'
```

共享会议测试另外需要 Joinly 客户端。用已安装的 `uv` 从包内锁定版本安装，再安装项目依赖。

```bash
UV_PROJECT_ENVIRONMENT="$PWD/.venv" uv sync --project vendor/joinly --package joinly-client --locked --no-dev
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -B -m unittest discover -s tests -p 'test_*.py'
```

## 启动 SeaTalk 私聊

1. 在 SeaTalk 开放平台准备有权限的测试 App，启用 Bot，使用 WebSocket 订阅私聊消息事件 `message_from_bot_subscriber`，并配置应用服务范围。
2. 安装并登录获准使用 `gpt-6.2-sol` 的 Codex CLI。将 App 的公开 App ID 导出为 `SHOP_AGENT_SEATALK_APP_ID`，再运行 `.venv/bin/python -B shop-agent-websocket/start_local.py`。
3. 打开终端显示的一次性本机页面，输入该 App 的 App Secret。接收器连接后，在 SeaTalk 私聊中发送页面生成的绑定消息。由接手人配置普通私聊名单。它保存在 `shop-agent-websocket/.runtime/chat-allowlist.json`，格式为 JSON 数组，存放规范化员工邮箱的小写 SHA-256 摘要，文件权限为 `0600`。

同一 App 迁移时，先协调原服务的切换时间。使用公司 Connector 取凭据时，还要配置 `SHOP_AGENT_SEATALK_COMPANY_ID` 和 `SHOP_AGENT_SEATALK_PORTAL_APP_ID`，并完成 SeaTalk Open 登录。普通私聊只提供文字处理，会议指令由原绑定账号的权限控制。

## 配置 Recall.ai 与纪要

1. 将获准测试的 Zoom 会议链接写入 `.runtime/shop-agent-seatalk/recall-pilot-meeting.txt`，使用 `/j/会议号` 形式，省略查询参数。当前稳定回调入口使用东京工作区 `ap-northeast-1`。
2. 通过公司密钥管理提供 `RECALL_API_KEY` 和 `RECALL_WORKSPACE_VERIFICATION_SECRET`。运行 `.venv/bin/python -B shop-agent-websocket/recall_trial.py --stable`，将受管 HTTPS 入口的 `/recall-webhook` 转发到本机 `127.0.0.1:8260/recall-webhook`，并在 Recall 工作区配置 Bot、录音和转录事件回调。
3. 从已绑定的 SeaTalk 私聊发送完整测试链接。主持人结束会议并有可用转录后，服务按会议授权整理并投递纪要。公司模型复核需要新环境配置获准使用的公司 Codex 通道，并由绑定人重新授权。纪要服务读取 `config/client.env`，公司模型配置可参考 `config/client.codex.env.example`。

可选的 Joinly 代听路径使用 `scripts/setup.sh` 构建本机容器与客户端，依赖 Colima、容器镜像和模型下载。`vendor/joinly` 基于上游 v0.5.4，基础提交为 `aa729ff44bf7c3e9716e38adaeabd032d3258e21`，其中三处浏览器文件包含本项目的适配。

## 交接范围

源码包采用示例 App 标识、空资料登记、配置模板及脱敏测试用例。正式凭据、现有账号绑定与权限、聊天记录、会议链接、会议转录和纪要均由各环境独立管理。包内将原机路径改为相对路径，保留 Shop PM Agent 所用的共享模块。上线时需在接手环境完成一次 SeaTalk 私聊和 Recall 测试会议验收。

