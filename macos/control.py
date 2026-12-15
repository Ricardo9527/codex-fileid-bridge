"""Local manager for the bundled macOS service. No upstream requests."""
import contextlib
import http.client
import json
import os
from pathlib import Path
import plistlib
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib

BASE = 'http://127.0.0.1:18766/backend-api/codex'
LABEL = 'org.codexfileid.bridge.service'
LOGIN = 'org.codexfileid.bridge.manager'
DOMAIN = f'gui/{os.getuid()}' if sys.platform == 'darwin' else ''


class Problem(Exception):
    pass


def atomic(path, data, check=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        if check:
            check()
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def route(raw):
    try:
        conf = tomllib.loads(raw.decode())
    except (UnicodeError, tomllib.TOMLDecodeError):
        return 'invalid'
    url = conf.get('openai_base_url')
    if url == BASE:
        return 'bridge'
    if url is not None or conf.get('model_provider', 'openai') != 'openai':
        return 'custom'
    return 'default'


def edited(raw, enable):
    state = route(raw)
    if state in ('invalid', 'custom'):
        raise Problem('配置格式异常或使用了其他服务地址，已保留原文件。')
    if (state == 'bridge') == enable:
        return raw
    original = tomllib.loads(raw.decode())
    if enable:
        original['openai_base_url'] = BASE
        result = f'openai_base_url = "{BASE}"'.encode() + (b'\r\n' if b'\r\n' in raw else b'\n') + raw
    else:
        del original['openai_base_url']
        # Only remove an assignment that semantically changes exactly this top-level key.
        lines = raw.splitlines(keepends=True)
        for i, line in enumerate(lines):
            if not re.match(rb"""^\s*["']?openai_base_url["']?\s*=""", line):
                continue
            try:
                if tomllib.loads(line.decode()) != {'openai_base_url': BASE}:
                    continue
                result = b''.join(lines[:i] + lines[i+1:])
                if tomllib.loads(result.decode()) == original:
                    return result
            except tomllib.TOMLDecodeError:
                continue
        raise Problem('未找到可安全移除的独立配置行，原文件未改动。')
    if tomllib.loads(result.decode()) != original:
        raise Problem('配置校验失败，已取消操作。')
    return result


def run(*args):
    return subprocess.run(args, capture_output=True, text=True, timeout=10)


class Manager:
    def __init__(self, home, label=LABEL, port=18766, executable=None):
        self.root = home / '.codex-fileid-bridge'
        self.helper = Path(executable or sys.executable).resolve()
        self.app = self.helper.parents[2]
        self.cfg = home / '.codex/config.toml'
        self.db = self.root / 'cache.sqlite3'
        self.log = self.root / 'bridge.log'
        self.state = home / 'Library/Application Support/Codex File ID Bridge'
        self.label, self.port = label, port
        self.job = DOMAIN + '/' + label
        agents = home / 'Library/LaunchAgents'
        self.plist = agents / (label + '.plist')
        self.login = agents / (LOGIN + '.plist')

    def config(self):
        return self.cfg.read_bytes() if self.cfg.exists() else b''

    def write(self, before, enable):
        if self.cfg.is_symlink():
            raise Problem('配置使用了符号链接，请在原文件手动修改。')
        after = edited(before, enable)
        if before == after:
            return
        def check():
            if self.config() != before:
                raise Problem('配置已被其他程序修改，请刷新后重试。')
        check()
        atomic(self.state / 'Backups' / f'{time.time_ns()}.toml', before)
        atomic(self.cfg, after, check)

    def arguments(self):
        return [str(self.helper), 'serve', '--port', str(self.port), '--state', str(self.root)]

    def agent(self):
        try:
            data = plistlib.loads(self.plist.read_bytes())
            return data.get('Label') == self.label and data.get('ProgramArguments') == self.arguments()
        except (OSError, ValueError, AttributeError, TypeError, plistlib.InvalidFileException):
            return False

    def install(self):
        if self.agent():
            return
        if self.plist.exists() or self.plist.is_symlink():
            raise Problem('服务路径变化或配置冲突。请恢复原安装位置，未覆盖已有服务。')
        if 'AppTranslocation' in self.app.parts or str(self.app).startswith('/Volumes/'):
            raise Problem('请先将应用移到“应用程序”文件夹后重试。')
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        data = dict(Label=self.label, ProgramArguments=self.arguments(), KeepAlive=True,
                    RunAtLoad=True, StandardOutPath=str(self.log), StandardErrorPath=str(self.root/'error.log'))
        atomic(self.plist, plistlib.dumps(data))

    def service(self):
        proc = run('/bin/launchctl', 'print', self.job)
        match = re.search(r'(?m)^\s*pid = (\d+)$', proc.stdout)
        listeners = run('/usr/sbin/lsof', '-nP', '-t', f'-iTCP:{self.port}', '-sTCP:LISTEN').stdout.split()
        if listeners and (not match or set(listeners) != {match[1]}):
            return 'occupied'
        if not listeners:
            return 'stopped'
        if not self.agent():
            return 'missing'
        return self.health()

    def health(self):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=2)
        try:
            conn.request('GET', '/health')
            response = conn.getresponse()
            data = json.loads(response.read())
            if response.status == 200 and data.get('status') == 'ok' and data.get('image_transport') == 'file_id':
                return 'running'
        except (OSError, ValueError, AttributeError, http.client.HTTPException):
            pass
        finally:
            conn.close()
        return 'unhealthy'

    def ctl(self, *args):
        if run('/bin/launchctl', *args).returncode:
            raise Problem('系统未完成服务操作。请刷新诊断，检查登录项与后台权限。')

    def stop(self):
        if not self.agent():
            return
        self.ctl('disable', self.job)
        if run('/bin/launchctl', 'print', self.job).returncode == 0:
            self.ctl('bootout', self.job)

    def enable(self):
        before = self.config()
        edited(before, True)
        if not self.agent() and route(before) == 'bridge':
            raise Problem('已有其他桥接配置，请先在原工具中停用。')
        state = self.service()
        if state == 'occupied':
            raise Problem('端口已被其他程序占用。未改配置，也未结束其他进程。')
        loaded = run('/bin/launchctl', 'print', self.job).returncode == 0
        if loaded and not self.agent():
            raise Problem('发现其他后台服务，未改变现有配置。')
        self.install()
        self.ctl('enable', self.job)
        try:
            if not loaded:
                self.ctl('bootstrap', DOMAIN, str(self.plist))
            elif state != 'running':
                self.ctl('kickstart', '-k', self.job)
            for _ in range(30):
                status = self.service()
                if status == 'running':
                    atomic(self.state/'managed', b'1')
                    self.write(before, True)
                    return
                if status == 'occupied':
                    break
                time.sleep(0.15)
            raise Problem('服务未通过健康检查，已保留原配置。')
        except Exception:
            if not loaded and route(self.config()) == 'default':
                self.stop()
            raise

    def restore(self, defer=False):
        before = self.config()
        if route(before) == 'bridge' and not (self.agent() or (self.state/'managed').exists()):
            raise Problem('此地址由其他工具设置，请先在原工具中停用。')
        if route(before) == 'custom':
            raise Problem('配置已变更，未修改自定义地址。')
        self.write(before, False)
        (self.state/'managed').unlink(missing_ok=True)
        if not defer:
            self.stop()

    def set_login(self, enabled):
        if self.login.exists():
            if plistlib.loads(self.login.read_bytes()).get('Label') != LOGIN:
                raise Problem('登录项冲突，未修改。')
        if enabled:
            app = self.app
            if app.suffix != '.app':
                raise Problem('请从已安装的应用中设置登录启动。')
            atomic(self.login, plistlib.dumps(dict(Label=LOGIN, RunAtLoad=True,
                ProgramArguments=['/usr/bin/open', '-g', str(app), '--args', '--login'])))
        else:
            self.login.unlink(missing_ok=True)

    def cache(self):
        with contextlib.closing(sqlite3.connect(self.db.as_uri()+'?mode=ro', uri=True, timeout=1)) as db:
            return db.execute('SELECT count(*) FROM files f LEFT JOIN file_expiry e USING(file_id) '
                              'WHERE coalesce(e.expires_at, f.created+604800)>?', (time.time(),)).fetchone()[0]

    def stats(self):
        path = self.state / 'totals-v1.json'
        with self.log.open('rb') as log:
            st = os.fstat(log.fileno())
            try:
                s = json.loads(path.read_bytes())
                if s['inode'] != st.st_ino or s['offset'] > st.st_size:
                    raise ValueError()
            except (OSError, ValueError, KeyError):
                s = dict(inode=st.st_ino, offset=0, images=0, hits=0, reduction=0, issue='', incident='')
            log.seek(s['offset'])
            for line in log:
                if not line.endswith(b'\n'):
                    break
                s['offset'] += len(line)
                try:
                    row = json.loads(line)
                    event = row.get('event')
                    if event == 'request' and row.get('images', 0):
                        s['images'] += row['images']
                        s['hits'] += row.get('cached', 0)
                        s['reduction'] += row['before_bytes'] - row['after_bytes']
                        s.update(issue='', incident='')
                    elif event == 'protocol_mismatch':
                        token = row.get('incident_id','')
                        s.update(issue='protocol',incident=token if re.fullmatch('[0-9a-f]{12}', token) else '')
                    elif event == 'upload_stage_failed' and not s['incident']:
                        s['issue'] = 'network'
                    elif event == 'file_reference_resolution_failed' and not s['incident']:
                        s['issue'] = 'reference'
                except (ValueError, TypeError, KeyError, AttributeError):
                    continue
        atomic(path, json.dumps(s).encode())
        return s

    def login_enabled(self):
        return self.login.exists()

    def snapshot(self):
        info = dict(login=self.login_enabled(), agent=self.agent())
        try:
            info['route'] = route(self.config())
            if info['route'] == 'bridge' and not (info['agent'] or (self.state/'managed').exists()):
                info['route'] = 'custom'
        except OSError:
            info['route'] = 'invalid'
        try:
            info['service'] = self.service()
        except (OSError, subprocess.SubprocessError):
            info['service'] = 'unknown'
        with contextlib.suppress(sqlite3.Error):
            info['valid'] = self.cache()
        with contextlib.suppress(OSError):
            info.update(self.stats())
        return info

    def action(self, name):
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (self.state/'manager.lock').open('a') as lock:
            if sys.platform == 'win32':
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX)
            error = ''
            try:
                if name == 'enable':
                    self.enable()
                elif name == 'restore':
                    self.restore()
                elif name == 'defer':
                    self.restore(True)
                elif name == 'finish' and route(self.config()) == 'default':
                    self.stop()
                elif name in ('login-on','login-off'):
                    self.set_login(name == 'login-on')
            except Problem as exc:
                error = str(exc)
            except (OSError, ValueError, subprocess.SubprocessError, plistlib.InvalidFileException):
                error = '未完成操作，请检查配置文件和后台权限。'
            return dict(self.snapshot(), error=error)


def main():
    os.umask(0o077)
    if sys.argv[1] == 'serve':
        # Set up the CA bundle before aiohttp creates its SSL contexts.
        import certifi
        os.environ.setdefault('SSL_CERT_FILE', certifi.where())
        import bridge
        del sys.argv[1]
        bridge.main()
    else:
        print(json.dumps(Manager(Path.home()).action(sys.argv[1])))


if __name__ == '__main__':
    main()
