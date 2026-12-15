# Security and privacy

This unofficial local proxy receives sensitive Codex requests, including ChatGPT authorization headers, in memory. Run only code you trust. It forwards model requests to chatgpt.com and sends image bytes to ChatGPT or the provided HTTPS upload URL on an oaiusercontent.com subdomain. An optional HTTP CONNECT proxy is used for outbound requests.

The listener binds to 127.0.0.1. It has no separate local authentication or fixed input size limit. Other local processes can access the listener. Use a trusted single-user machine, keep the port private, and restore the original Codex endpoint before stopping the service. A process taking over that port could receive subsequent requests. Large inputs can consume substantial memory.

Protect the state directory like other account data. SQLite stores account and image hashes, remote file IDs and timestamps. On a protocol mismatch the local repair_incidents table also stores a random incident ID, timestamp, bridge revision, stage, a fixed reason label and optional HTTP status. These records remain in the state database until removed. Standard output includes operational statistics. Optional connection tracing also stores thread IDs and connection metadata. Share only redacted diagnostics. Never attach your database, auth files, private images, signed URLs, or full conversation logs to a public issue.

Please use GitHub private vulnerability reporting if enabled, or open an issue requesting private contact without disclosing sensitive details.

The Mac app uses a per-user LaunchAgent for the service. Enabling the bridge backs up the complete Codex configuration to `~/Library/Application Support/Codex File ID Bridge/Backups/`. Treat these copies as sensitive. The service writes operational logs in `~/.codex-fileid-bridge/`. The manager saves aggregate counts and the most recent issue category locally. Turning off the bridge retains those files. Clicking the update check contacts GitHub for the latest release tag. No automatic update is installed.

Windows uses per-user startup entries for the enabled bridge and optional manager. Backups are stored under `%LOCALAPPDATA%\Codex File ID Bridge\Backups`. A complete configuration backup may contain sensitive fields. Keep the extracted app in a directory writable only by trusted users. Disable the bridge before moving or deleting it. On Mac and Windows the bridge follows manual system HTTP/HTTPS proxy settings. Use only trusted network configurations. PAC and WPAD are not evaluated.
