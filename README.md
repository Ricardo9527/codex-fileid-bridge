# Codex File ID Bridge

[简体中文](README.zh-CN.md) · [How it works](#how-it-works) · [Troubleshooting](#troubleshooting)

A local proxy for image-heavy Codex conversations. When Codex resends a screenshot, the bridge replaces the inline Base64 bytes with an existing ChatGPT file ID. It can reduce large uploads when resuming a chat, forking a thread, or reconnecting after a network interruption.

**Who this helps** — You use Codex with ChatGPT sign-in, work with lots of images, and see long pauses or repeated `Reconnecting… 5/5` when old images travel with a new request. The bridge keeps those images available to the model. Slow network routes, provider outages, and model processing time can still cause delays.

> Independent experimental software. The bridge receives your model requests and credentials in memory and uploads images to ChatGPT using the same account. It depends on undocumented ChatGPT endpoints that may change. Use on a trusted, single-user computer. [Privacy and security](SECURITY.md)

**Compatibility warning** · Copy the repair instruction into a fresh text-only Codex chat. [Recovery guide](MAINTENANCE.md). Detection uses existing requests only. No scheduled probes or automatic updates.

## Mac menu bar app

[Download Codex Bridge v0.3.0](https://github.com/Ricardo9527/codex-fileid-bridge/releases/download/v0.3.0/Codex-Bridge-0.3.0-macOS-arm64.zip) · [Release notes and checksum](https://github.com/Ricardo9527/codex-fileid-bridge/releases/tag/v0.3.0) · [Build from source](macos/README.md)

**Apple Silicon, macOS 26 or later.** Bundled runtime, Simplified Chinese UI. The app is ad hoc signed and has no Apple notarization. macOS may block the download from opening. Verify the source before use.

1. Unzip, move the app to Applications and open it. Click the stacked photos icon in the menu bar.
2. Enable 图片桥接 and confirm. Quit Codex completely with ⌘Q and reopen it.
3. Check unexpired cache entries, reuse rate and aggregate request size reduction. Separate uploads and transport compression affect actual traffic.
4. For recovery, open 诊断与修复 and choose 恢复原版 Codex. Quit Codex and reopen it. See [manual recovery](MAINTENANCE.md).

仅退出管理器 leaves the bridge running. Before moving or removing the app, turn off login startup and the bridge, close Codex clients and wait for the service to stop. The cache is retained.

Use the app with ChatGPT sign-in, the default `~/.codex/config.toml` and direct connectivity. If migrating from CLI, restore the original endpoint, reopen Codex and stop the old service first. For an explicit HTTP proxy or custom setup use the CLI below.

## Quick start

Tested on macOS with Python 3.14. Use a recent Python 3.14 on macOS or Linux with Git and venv. The service uses POSIX resource APIs. Error messages include Chinese text.

```sh
git clone https://github.com/Ricardo9527/codex-fileid-bridge.git
cd codex-fileid-bridge
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.lock
.venv/bin/python bridge.py
```

The bridge listens on IPv4 loopback. Keep that terminal open. For a network that requires an HTTP CONNECT proxy, start the bridge with your own proxy address, for example `.venv/bin/python bridge.py --proxy http://127.0.0.1:7897`. It uses a direct connection by default and ignores proxy environment variables.

In another terminal check startup, then try it for one CLI session with ChatGPT sign-in:

```sh
curl -fsS http://127.0.0.1:18766/health
codex -c 'openai_base_url="http://127.0.0.1:18766/backend-api/codex"'
```

Expect `"status": "ok"` and `"revision": "0.3.0"`. Send a test screenshot twice in separate turns. The terminal reports `images`, `cached`, `before_bytes`, and `after_bytes` for each request. Reuse requires identical prepared image bytes. Native incremental turns can omit the image entirely. A successful health check verifies the local process only.

### Desktop or persistent CLI

Back up `~/.codex/config.toml`. If you already have an `openai_base_url` or a custom provider, resolve that routing first. The bridge forwards to a fixed ChatGPT destination. Add this single top-level line **before the first TOML section**:

```toml
openai_base_url = "http://127.0.0.1:18766/backend-api/codex"
```

Start the bridge before opening Codex, then reopen Codex when ready. If the port is occupied, choose another free port with `--port` and update both URLs. The foreground command starts no background service.

### Disable or remove

For a one-session trial, exit that CLI session. For persistent use, remove the line you added or restore the previous endpoint, then reopen Codex. Stop the bridge with Ctrl+C. The checkout and its virtual environment can now be removed. The default cache lives in `~/.codex-fileid-bridge/`. Remove that directory separately if you want to discard the local mappings. Remote files follow the provider's lifecycle.

## How it works

1. Inspect model-visible image blocks in messages and tool results. Pass ordinary text, URLs and existing file references through.
2. Hash the prepared bytes and look up the account and image digest in SQLite. Concurrent requests for the same image share one upload.
3. On a miss, create a file, upload its bytes to the provider's signed destination and finalize it. Replace the inline data with `input_image.file_id`. The first upload still transfers the image.
4. Prefer server expiry metadata when available. Otherwise use seven days, based on observed Codex file lifetimes. Refresh referenced expired images on demand. Recognized prediction requests only reuse valid entries.
5. Relay WebSocket and HTTP/SSE responses. If the service rejects file references, invalidate named or individually confirmed missing entries. Preserve ambiguous entries and report a diagnostic ID.

The bridge leaves Codex history on disk intact. The client still sends its original payload to localhost. Image tokens and context length are separate from network bytes.

## Measurements

An earlier local build was tested with the same 8.39 MB synthetic PNG, the same outbound proxy, fresh WebSocket connections, and `generate=false`. Times run from sending the request on an open connection to `response.completed`.

| Path | Elapsed |
| --- | ---: |
| Inline WebSocket | 22.83 s |
| Bridge, first file upload | 26.71 s |
| Bridge, cached ID | 3.23 s |

The model request shrank from 11,187,675 to 296 bytes before transport compression. This excludes the separate file upload. These are individual observations, not a throughput guarantee. The largest gains occur when Codex needs to resend full image history.

## Troubleshooting

- **Connection refused** — Check the port and the running process, or restore the previous endpoint.
- **401/403** — Check ChatGPT sign-in and the upstream route. An API key alone does not supply the ChatGPT account headers used here.
- **Unknown file ID** — Confirmed missing entries refresh from inline bytes on retry. If metadata is available but the model still rejects a reference, keep the diagnostic ID and retry the message.
- **Slow first upload** — Compare `uploaded` and `request` timings. The storage route may differ from the model route. The bridge sends periodic progress events during long WebSocket uploads. Client display varies.
- **Repeated reconnects** — Check the failure stage. See the [reported size-limit reproduction](https://github.com/openai/codex/issues/55730) and [Codex HTTP fallback change](https://github.com/openai/codex/pull/60840). Server limits vary.

## Development

```sh
.venv/bin/python -m unittest discover -q
```

Tests use temporary databases, synthetic inputs, and loopback servers. The socket stress test holds 270 tunnels simultaneously and needs sufficient open file descriptors. No ChatGPT login is required for the suite.

Licensed under [Apache-2.0](LICENSE). Third-party dependencies are installed separately and retain their respective licenses.
