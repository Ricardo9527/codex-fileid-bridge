# Codex File ID Bridge

[简体中文](README.zh-CN.md) · [How it works](#how-it-works) · [Troubleshooting](#troubleshooting)

A local proxy for image-heavy Codex conversations. When Codex resends a screenshot, the bridge replaces the inline Base64 bytes with an existing ChatGPT file ID. It can reduce large uploads when resuming a chat, forking a thread, or reconnecting after a network interruption.

**Who this helps** — You use Codex with ChatGPT sign-in, work with lots of images, and see long pauses or repeated `Reconnecting… 5/5` when old images travel with a new request. The bridge keeps those images available to the model. Slow network routes, provider outages, and model processing time can still cause delays.

> Independent experimental software. The bridge receives your model requests and credentials in memory and uploads images to ChatGPT using the same account. It depends on undocumented ChatGPT endpoints that may change. Use on a trusted, single-user computer. [Privacy and security](SECURITY.md)

**Compatibility warning** · Copy the repair instruction into a fresh text-only Codex chat. [Recovery guide](MAINTENANCE.md). Detection uses existing requests only. No scheduled probes or automatic updates.

## Windows tray and Mac menu bar apps

[Windows x64 ZIP](https://github.com/Ricardo9527/codex-fileid-bridge/releases/download/v0.4.0/Codex-Bridge-0.4.0-Windows-x64.zip) · [Mac Apple Silicon ZIP](https://github.com/Ricardo9527/codex-fileid-bridge/releases/download/v0.4.0/Codex-Bridge-0.4.0-macOS-arm64.zip) · [SHA-256](https://github.com/Ricardo9527/codex-fileid-bridge/releases/tag/v0.4.0)

Both packages include the runtime and a Simplified Chinese UI. The Windows executable is unsigned. The Mac app is ad hoc signed without Apple notarization. Verify the download before use.

- **Windows x64** · Extract the entire folder to a stable location, keep `_internal` beside `CodexBridge.exe`, then run the executable. Double-click the tray icon to reopen the panel.
- **Apple Silicon, macOS 26+** · Move the extracted app to Applications and open it from the menu bar.

Use ChatGPT sign-in and the default Codex config directory. Restore the original route and stop any other bridge first. Enable 图片桥接 and fully quit and reopen Codex. For recovery, close Codex and choose 诊断与修复 → 恢复原版 Codex. Quitting only the manager keeps the service running. Before moving, replacing or removing the app, turn off login startup, close Codex, disable the bridge and exit the manager. Upgrade in place to preserve paths.

**System proxy** · Both platforms follow manual system HTTP/HTTPS proxy settings and exclusions on new connections. Existing WebSockets stay open. With no manual proxy, normal OS routing applies, including TUN. PAC, WPAD, SOCKS-only and authenticated system proxy settings are unsupported. For networks requiring PAC use an explicit HTTP proxy endpoint via CLI. The manager reports request size reduction before separate uploads and transport compression.

[Recovery](MAINTENANCE.md) · [Mac build](macos/README.md) · [Windows build](windows/README.md)

## Quick start

Use Python 3.14 and Git. For Windows replace python3 with python and .venv/bin/python with .venv\Scripts\python.exe.

```sh
git clone https://github.com/Ricardo9527/codex-fileid-bridge.git
cd codex-fileid-bridge
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.lock
.venv/bin/python bridge.py
```

Keep the loopback service running. macOS and Windows use manual system proxy settings. Linux defaults to direct. Shell proxy variables are ignored. Use `--direct` to opt out or `--proxy http://127.0.0.1:7897` to specify your own HTTP proxy.

In another terminal check startup, then try it for one CLI session with ChatGPT sign-in:

```sh
curl -fsS http://127.0.0.1:18766/health
codex -c 'openai_base_url="http://127.0.0.1:18766/backend-api/codex"'
```

Expect `"status": "ok"` and `"revision": "0.4.0"`. Send a test screenshot twice in separate turns. The terminal reports `images`, `cached`, `before_bytes`, and `after_bytes` for each request. Reuse requires identical prepared image bytes. Native incremental turns can omit the image entirely. A successful health check verifies the local process only.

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
