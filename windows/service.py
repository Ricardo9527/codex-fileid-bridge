"""Windows process ownership and per-user login settings for Codex Bridge."""
import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import winreg

import psutil
from macos import control as common


class Manager(common.Manager):
    def __init__(self, home, port=18766, test=False):
        super().__init__(home, port=port)
        self.state = (home/'AppData/Local' if test else Path(os.environ['LOCALAPPDATA']))/'Codex File ID Bridge'
        self.record = self.state/'service.json'
        self.test = test

    def command(self):
        return [str(self.helper), 'serve', '--state', str(self.root), '--port', str(self.port)]

    def startup(self, name, desired=None):
        if self.test:
            return False
        path = r'Software\Microsoft\Windows\CurrentVersion\Run'
        args = self.command() if name == 'CodexFileIDBridge' else [str(self.helper),'--login']
        command = subprocess.list2cmdline(args)
        try:
            key = (winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) if desired is None
                   else winreg.CreateKey(winreg.HKEY_CURRENT_USER, path))
        except FileNotFoundError:
            return False
        with key:
            try:
                previous = winreg.QueryValueEx(key, name)[0]
            except FileNotFoundError:
                previous = None
            if desired is None:
                return previous == command
            if previous and previous != command:
                raise common.Problem('已有其他安装路径的登录项，请先从旧版停用。')
            if desired:
                winreg.SetValueEx(key, name, 0, winreg.REG_SZ, command)
            elif previous is not None:
                winreg.DeleteValue(key, name)

    def login_enabled(self):
        return self.startup('CodexBridgeManager')

    def set_login(self, enabled):
        self.startup('CodexBridgeManager', enabled)

    def process(self):
        try:
            data = json.loads(self.record.read_bytes())
            process = psutil.Process(data['pid'])
            if (process.create_time() == data['start'] and
                    Path(process.exe()).resolve() == self.helper and
                    process.cmdline()[1:] == self.command()[1:]):
                return process
        except (OSError, ValueError, TypeError, KeyError, psutil.Error):
            pass
        return None

    def agent(self):
        return self.process() is not None or self.startup('CodexFileIDBridge')

    def service(self):
        p = self.process()
        try:
            listeners = [c for c in psutil.net_connections(kind='tcp4')
                         if c.status == psutil.CONN_LISTEN and c.laddr.port == self.port
                         and c.laddr.ip in ('127.0.0.1','0.0.0.0')]
        except psutil.Error:
            return 'unknown'
        if not listeners:
            return 'stopped'
        if not p or any(c.pid != p.pid for c in listeners):
            return 'occupied'
        return self.health()

    def stop(self):
        self.startup('CodexFileIDBridge',False)
        p = self.process()
        if p:
            with contextlib.suppress(psutil.NoSuchProcess):
                p.terminate()
                p.wait(timeout=10)
        self.record.unlink(missing_ok=True)

    def enable(self):
        before = self.config()
        common.edited(before, True)
        if common.route(before) == 'bridge' and not (self.state/'managed').exists():
            raise common.Problem('已有其他桥接配置，请先在原工具中停用。')
        status = self.service()
        if status in ('occupied','unknown'):
            raise common.Problem('端口被占用或无法确认归属，未修改配置。')
        if status != 'running':
            self.stop()
            self.root.mkdir(parents=True, exist_ok=True)
            child = subprocess.Popen(self.command(), stdin=subprocess.DEVNULL,
                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                  creationflags=subprocess.CREATE_NO_WINDOW, close_fds=True)
            try:
                for _ in range(100):
                    if child.poll() is not None:
                        break
                    if self.record.exists() and self.service() == 'running':
                        break
                    time.sleep(.1)
                if self.service() != 'running':
                    raise common.Problem('后台桥接启动失败，已保留原配置。')
            except Exception:
                if child.poll() is None:
                    child.terminate()
                raise
        try:
            self.startup('CodexFileIDBridge', True)
            common.atomic(self.state/'managed', b'1')
            self.write(before, True)
        except Exception:
            if common.route(self.config()) == 'default':
                self.stop()
            raise


def serve():
    import certifi
    os.environ.setdefault('SSL_CERT_FILE', certifi.where())
    import bridge
    root = Path(sys.argv[sys.argv.index('--state')+1])
    root.mkdir(parents=True,exist_ok=True)
    manager = Manager(Path.home())
    manager.state.mkdir(parents=True,exist_ok=True)
    sys.stdout = (root/'bridge.log').open('a',encoding='utf-8',buffering=1)
    sys.stderr = (root/'error.log').open('a',encoding='utf-8',buffering=1)
    # Record ownership only after this process has actually bound its listener.
    def bound(_message):
        proc = psutil.Process()
        common.atomic(manager.record, json.dumps(dict(pid=proc.pid,start=proc.create_time())).encode())
    del sys.argv[1]
    bridge.main(on_listening=bound)
