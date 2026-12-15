# Build the Mac menu bar app

The published build targets Apple Silicon and macOS 26+. It uses the public bridge directly, with a SwiftUI menu bar and a packaged Python helper. Use the Apple developer tools, Homebrew Python 3.14 and a fresh checkout. Run from the repository root.

```sh
python3.14 -m venv build/pack
build/pack/bin/python -m pip install -r requirements.lock -r macos/build.lock
build/pack/bin/python -m unittest discover -q
build/pack/bin/python -m unittest discover -s macos -q
bash macos/build.sh
ditto -x -k dist/Codex-Bridge-0.4.0-macOS-arm64.zip build/check
build/pack/bin/python macos/smoke.py 'build/check/Codex Bridge.app'
```

The smoke test uses a temporary home, a unique per-user launchd job and an ephemeral loopback port. It checks the packaged helper and exercises service startup, delayed stop, restart and restore. No ChatGPT login or upload is needed. Test the menu on a Mac before release. The local build is ad hoc signed. Review the bundled notices if changing the runtime or native libraries.

The app manages the default Codex profile. Keep it at a stable local path. The login toggle controls the manager alone. The service is separate and restarts on login while enabled. The update button checks GitHub on demand. See [recovery](../MAINTENANCE.md) and [privacy](../SECURITY.md).
