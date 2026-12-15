"""Test an unpacked release using a disposable launchd label, state and Codex home."""
from pathlib import Path
import json
import os
import socket
import subprocess
import sys
import tempfile
import uuid
import control as c

app = Path(sys.argv[1]).resolve()
helper = app/'Contents/MacOS/BridgeHelper'
subprocess.run(['codesign','--verify','--deep','--strict',str(app)],check=True)
with tempfile.TemporaryDirectory() as tmp:
    home = Path(tmp)
    with socket.socket() as s:
        s.bind(('127.0.0.1',0))
        port = s.getsockname()[1]
    c.BASE = f'http://127.0.0.1:{port}/backend-api/codex'
    m = c.Manager(home, 'org.codexfileid.test.'+uuid.uuid4().hex, port, helper)
    env = dict(os.environ, HOME=tmp)
    for action in ('status','login-on','login-off'):
        status = json.loads(subprocess.check_output([helper,action],env=env))
        assert status['route']=='default' and not status['error'],status
        assert m.login.exists() == (action=='login-on')
    try:
        for action,route,service in [('enable','bridge','running'),('defer','default','running'),
                                     ('finish','default','stopped'),('enable','bridge','running'),
                                     ('restore','default','stopped')]:
            result = m.action(action)
            print(action,result['route'],result['service'],result['error'],flush=True)
            assert (result['route'],result['service'],result['error'])==(route,service,''),result
            if action=='enable':
                assert result['valid']==0
                conn = c.http.client.HTTPConnection('127.0.0.1',port,timeout=3)
                conn.request('GET','/health')
                health=json.loads(conn.getresponse().read())
                assert health['revision']=='0.4.0' and health['proxy_mode']=='system'
                print('System proxy active for ChatGPT:',health['proxy_active'])
                conn.close()
        assert not m.config()
    finally:
        c.run('/bin/launchctl','bootout',m.job)
        c.run('/bin/launchctl','enable',m.job)
