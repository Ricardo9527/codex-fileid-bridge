"""Use a fresh profile and ephemeral port. No login startup changes, no model calls."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from windows.service import Manager,common

exe=Path(sys.argv[1]).resolve()
with tempfile.TemporaryDirectory() as tmp:
    home=Path(tmp)
    os.environ.update(USERPROFILE=tmp,LOCALAPPDATA=str(home/'AppData/Local'))
    subprocess.run([exe,'--test-ui'],check=True,timeout=30)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0))
        port=sock.getsockname()[1]
    common.BASE=f'http://127.0.0.1:{port}/backend-api/codex'
    m=Manager(home,port,True)
    m.helper=exe
    m.cfg.parent.mkdir()
    original=b'# existing\r\nmodel="example"\r\n'
    m.cfg.write_bytes(original)
    try:
        for action in ['enable','restore','enable','restore']:
            result=m.action(action)
            print(action,result,flush=True)
            assert not result['error'],result
            if action=='enable':
                assert result['route']=='bridge' and result['service']=='running'
                conn=common.http.client.HTTPConnection('127.0.0.1',port,timeout=3)
                conn.request('GET','/health')
                health=json.loads(conn.getresponse().read())
                assert health['proxy_mode']=='system' and health['revision']=='0.4.0'
                conn.close()
            else:
                assert result['service']=='stopped' and m.cfg.read_bytes()==original
    finally:
        m.stop()
        if (m.root/'error.log').exists():
            print((m.root/'error.log').read_text(encoding='utf-8')[-1500:])
