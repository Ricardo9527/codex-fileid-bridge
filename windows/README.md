# Windows x64

Use a clean Windows x64 checkout, PowerShell 7 and Python 3.14 with Tk. The CI workflow builds a portable folder and tests its extracted copy.

```powershell
python -m venv build/pack
./build/pack/Scripts/Activate.ps1
python -m pip install -r requirements.lock -r windows/build.lock
python -m unittest -q test_bridge test_public_defaults test_protocol_repair test_system_proxy
./windows/build.ps1
```

The smoke test renders the home and diagnostics views and runs two service activation and restore cycles on a temporary port with a disposable profile. It avoids login changes and upstream calls. Verify tray interaction, actual login startup and account connectivity on a Windows desktop separately.

The app uses the default user profile, a per-user startup entry for the enabled background bridge, and an independent optional manager login entry. Close Codex before stopping the bridge. Keep the app at the original path on upgrade. See [recovery](../MAINTENANCE.md).
