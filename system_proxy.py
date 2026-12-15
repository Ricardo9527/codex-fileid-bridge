"""Read the current user's manual proxy settings for each outgoing request."""
from fnmatch import fnmatchcase
from ipaddress import ip_address, ip_network
import re
import sys
from urllib.parse import urlsplit


def mac_settings():
    # SystemConfiguration, independent of the shell / launchd environment.
    import _scproxy
    proxies = _scproxy._get_proxies()
    rules = _scproxy._get_proxy_settings()
    return proxies, rules.get('exceptions', ()), bool(rules.get('exclude_simple'))


def windows_settings():
    import winreg
    path = r'Software\Microsoft\Windows\CurrentVersion\Internet Settings'
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, path)
    except FileNotFoundError:
        return {}, [], False
    with key:
        def setting(name):
            try:
                return winreg.QueryValueEx(key, name)[0]
            except FileNotFoundError:
                return ''
        if not setting('ProxyEnable'):
            return {}, [], False
        return parse_windows(setting('ProxyServer'), setting('ProxyOverride'))


def parse_windows(value, exceptions):
    parts = [v.strip() for v in value.split(';') if v.strip()]
    if len(parts) == 1 and '=' not in parts[0]:
        proxies = {'http': parts[0]}
    else:
        proxies = {k.lower().strip(): v.strip() for k, sep, v in
                   (p.partition('=') for p in parts) if sep and v}
    rules = [v.strip().lower() for v in exceptions.split(';') if v.strip()]
    return proxies, rules, '<local>' in rules


def resolve(target, settings):
    proxies, rules, local = settings
    url = urlsplit(target)
    host = (url.hostname or '').lower()
    secure = url.scheme in ('https','wss')
    port = url.port or (443 if secure else 80)
    if host == 'localhost' or (local and '.' not in host):
        return None
    try:
        address = ip_address(host)
    except ValueError:
        address = None
    if address and address.is_loopback:
        return None
    for rule in rules or ():
        rule = rule.strip().lower()
        if not rule:
            continue
        if address and '/' in rule:
            try:
                if address in ip_network(rule, strict=False):
                    return None
            except ValueError:
                pass
        if fnmatchcase(host, rule) or fnmatchcase(f'{host}:{port}', rule):
            return None
    raw = (proxies.get('https') if secure else None) or proxies.get('http')
    if not raw:
        if proxies.get('socks'):
            raise ValueError('系统仅开启了 SOCKS 代理，请开启 HTTP 或混合代理端口。')
        return None
    try:
        proxy = urlsplit(raw if '://' in raw else 'http://' + raw)
        if (proxy.scheme not in ('http', 'https') or not proxy.hostname or
                proxy.username is not None or proxy.query or proxy.fragment or
                proxy.path not in ('', '/') or re.search(r'\s', raw) or proxy.port == 0):
            raise ValueError
        return f'{proxy.scheme}://{proxy.netloc}'
    except ValueError:
        raise ValueError('无法识别系统 HTTP 代理地址，请检查系统网络设置。') from None


def system_proxy(target):
    if sys.platform == 'darwin':
        return resolve(target, mac_settings())
    if sys.platform == 'win32':
        return resolve(target, windows_settings())
    return None
