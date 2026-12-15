$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
python -m PyInstaller --noconfirm --onedir --windowed --paths . --name CodexBridge --hidden-import pystray._win32 --collect-data certifi --specpath build windows/app.py
Copy-Item LICENSE dist/CodexBridge/LICENSE.txt
python macos/notices.py dist/CodexBridge/ThirdPartyNotices.txt
$zip = "dist/Codex-Bridge-0.4.0-Windows-x64.zip"
Compress-Archive -Path dist/CodexBridge -DestinationPath $zip -Force
Expand-Archive $zip -DestinationPath build/check -Force
python windows/smoke.py build/check/CodexBridge/CodexBridge.exe
Get-FileHash $zip -Algorithm SHA256
