# Codex 图片桥接

[English](README.md) · [隐私与安全](SECURITY.md)

在 Codex 里反复改图、继续旧对话或从长对话分叉时，客户端有时需要重新发送整段历史。大量 Base64 图片会拖慢上传，也可能触发 WebSocket 消息大小限制，出现反复重连 1/5 到 5/5。

这个工具在你的电脑上运行。首次遇到图片时，它用当前 ChatGPT 账号上传图片，后续用服务器的 `file_id` 引用同一张图。模型仍能看到这些历史图片，Codex 的本地聊天记录保持原样。它主要减少重复传输，图片占用的模型上下文仍然存在。

**适用环境**　使用 ChatGPT 登录的 Codex。项目由社区独立维护，依赖可能变化的 ChatGPT 内部文件接口。桥接在内存中处理聊天内容、图片和登录凭据，请在可信的个人电脑上运行。只使用 API Key 的环境缺少这条上传路径所需的账号信息。

**兼容性提示**　如果上传接口返回的结构发生变化，或模型接口明确拒绝 `file_id` 参数，报错里会附带诊断编号和修复指令。复制到新开的纯文字聊天即可。只检查实际请求，不定时探测。详见[维护与应急恢复指南](MAINTENANCE.md)。

## Mac 菜单栏版

[下载 Codex Bridge v0.3.0](https://github.com/Ricardo9527/codex-fileid-bridge/releases/download/v0.3.0/Codex-Bridge-0.3.0-macOS-arm64.zip) · [发布说明与 SHA-256](https://github.com/Ricardo9527/codex-fileid-bridge/releases/tag/v0.3.0)

适用于 **Apple Silicon、macOS 26 及以上**。内置 Python 和桥接服务，界面为简体中文。本地临时签名，未经 Apple 公证，macOS 可能阻止首次打开。请先核对来源，也可以[自行构建](macos/README.md)。

1. 解压并把应用移到“应用程序”。打开后点击顶部菜单栏的叠图图标。
2. 打开“图片桥接”，确认配置变更。用 ⌘Q 完全退出 Codex 后重开。
3. 从主页查看有效缓存、图片复用率和累计减少的请求体积。该数值未扣除独立上传和网络压缩，不能当作实际节省的流量。
4. 遇到故障，打开“诊断与修复”，复制修复指令。文字也发不出去时，先选“恢复原版 Codex”，完全退出并重新打开 Codex。

“仅退出管理器”会保留后台桥接。**卸载或移动应用前**，先关闭登录启动和图片桥接，退出使用它的 Codex 会话，等服务停止后再删除应用。缓存会保留。[维护与手动恢复](MAINTENANCE.md)

菜单栏版适用于默认 `~/.codex/config.toml`、ChatGPT 登录和直连环境。若已装命令行版，先恢复原地址、重开 Codex 并停用旧服务。需要 HTTP 代理或自定义配置时，请使用下面的命令行版。两种方式选一种即可。

## 命令行安装与试用

已在 macOS、Python 3.14 下测试。建议使用 macOS 或 Linux、Python 3.14、Git 和 venv。程序使用 POSIX 系统接口。

```sh
git clone https://github.com/Ricardo9527/codex-fileid-bridge.git
cd codex-fileid-bridge
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.lock
.venv/bin/python bridge.py
```

默认直连，监听本机 `127.0.0.1:18766`。需要本地 HTTP 代理时，最后一行改成下面的命令，端口按自己的代理软件填写。程序忽略系统环境变量里的代理地址。

```sh
.venv/bin/python bridge.py --proxy http://127.0.0.1:7897
```

保留这个终端，另开一个终端检查服务并试用一次：

```sh
curl -fsS http://127.0.0.1:18766/health
codex -c 'openai_base_url="http://127.0.0.1:18766/backend-api/codex"'
```

看到 `status` 为 `ok`、`revision` 为 `0.3.0`，说明本机服务已启动。分两次发送同一张测试图，在桥接终端查看 `images`（图片引用数）、`cached`（命中数）和 `before_bytes / after_bytes`（转换前后请求体字节数）。客户端增量发送时也可能直接省略旧图。

## 桌面版接入与恢复

先备份 `~/.codex/config.toml`。如果已经有 `openai_base_url` 或自定义提供商，请先核对路由，避免重复配置。该桥接的上游固定为 ChatGPT。在配置文件第一段方括号之前添加：

```toml
openai_base_url = "http://127.0.0.1:18766/backend-api/codex"
```

先运行桥接，再重新打开 Codex。端口冲突时用 `--port` 指定空闲端口，并同步调整上面两个地址。桥接以前台进程运行，每次开机后需自行启动。

退出试用时关闭对应的 CLI 会话。桌面版先移除添加的配置行或恢复原地址，重新打开 Codex，再在桥接终端按 Ctrl+C。卸载时可移除项目目录。默认缓存单独保存在 `~/.codex-fileid-bridge/`，可按需删除。服务器文件由服务方管理。

## 缓存与故障处理

- 按账号和图片内容哈希复用。同图同时发送只上传一次。图片按客户端准备好的字节传输。
- 优先采用服务器给出的到期时间。缺少该字段时按实测的 7 天计算，正式发送前更新用到的过期图片。识别出的预测请求只读缓存。
- 支持 WebSocket、HTTP、SSE 和 zstd 请求。可确认失效的引用单独处理，查不清时保留缓存并给出诊断编号。
- 网络异常时检查报错中的代理地址、目标域名和失败阶段。401 或 403 时检查 ChatGPT 登录和网络通路。慢上传期间每 15 秒发送状态事件，界面显示取决于客户端。
- 终端输出运行统计。使用 `--state` 更改本地缓存目录，使用 `--trace` 启用含会话标识的连接追踪。分享日志前请先脱敏。

## 实测示例

早期本机版本用同一张 8.39 MB 合成 PNG、同一代理和独立 WebSocket 连接，测量从发送到预热完成的时间。直传 22.83 秒，桥接首次上传 26.71 秒，复用已有 ID 3.23 秒。模型请求体从 11,187,675 字节缩至 296 字节，首次上传图片的流量另计。实际收益取决于线路和历史图片重复发送的频率。

[原始问题讨论](https://github.com/openai/codex/issues/55730) · [官方超限回退改动](https://github.com/openai/codex/pull/60840) · [Apache 2.0 许可证](LICENSE)
