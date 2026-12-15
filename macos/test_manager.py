import json
import tempfile
import time
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch
if __package__:
    from . import control as c
else:
    import control as c


class Controls(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.m = c.Manager(Path(folder.name))
        self.m.root.mkdir(parents=True)
        self.m.cfg.parent.mkdir()
        self.m.state.mkdir(parents=True)
        (self.m.state/"managed").touch()
        self.orig = b'# keep\r\nmodel = "my-model"\r\n[project]\r\nopenai_base_url="other"\r\n'
        self.m.cfg.write_bytes(self.orig)

    def test_second_line(self):
        raw = self.orig.replace(b'model =', b"openai_base_url = '"+c.BASE.encode()+b"' # enabled\r\nmodel =")
        self.m.cfg.write_bytes(raw)
        self.m.restore(True)
        self.assertEqual(self.m.config(),self.orig)
        self.assertEqual(next((self.m.state/'Backups').glob('*')).read_bytes(),raw)

    def test_preserve(self):
        for raw in [self.orig,b'',b'key=1\n',b'# comment']:
            self.assertEqual(c.edited(c.edited(raw,True),False),raw)
        for raw in [b'openai_base_url="https://else"', b'[bad', b'model_provider="custom"']:
            with self.assertRaises(c.Problem):
                c.edited(raw,True)

    def test_conflict(self):
        self.m.cfg.write_bytes(b'model="other"')
        with self.assertRaises(c.Problem):
            self.m.write(self.orig,True)

    def test_port(self):
        with patch.object(self.m,'agent',return_value=True),patch.object(self.m,'service',return_value='occupied'):
            with self.assertRaises(c.Problem):
                self.m.enable()
        self.assertEqual(self.m.config(), self.orig)

    def test_stats(self):
        line = json.dumps(dict(event='request',images=4,cached=3,before_bytes=84,after_bytes=23)).encode()
        self.m.log.write_bytes(line+b'\n'+line)
        self.assertEqual(self.m.stats()['hits'],3)
        with self.m.log.open('ab') as f:
            f.write(b'\n{"event":"protocol_mismatch","incident_id":"123456abcdef"}\n')
        self.assertEqual(self.m.stats()['hits'],6)
        self.assertEqual(self.m.stats()['reduction'],122)
        self.assertEqual(self.m.stats()['incident'],'123456abcdef')

    def test_expiry(self):
        self.m.db.parent.mkdir(exist_ok=True)
        db=sqlite3.connect(self.m.db)
        db.executescript('create table files(file_id,created);create table file_expiry(file_id,expires_at);')
        db.executemany('insert into files values (?,?)',[(1,0),(2,time.time()),(3,0),(4,time.time())])
        db.executemany('insert into file_expiry values (?,?)',[(1,time.time()+1000),(4,1)])
        db.commit()
        db.close()
        self.assertEqual(self.m.cache(),2)

    def test_dead_core(self):
        self.m.write(self.orig,True)
        self.m.restore()
        self.assertEqual(self.m.config(),self.orig)

    def test_foreign_installation_is_preserved(self):
        (self.m.state/'managed').unlink()
        raw = c.edited(self.orig,True)
        self.m.cfg.write_bytes(raw)
        for action in [self.m.enable, self.m.restore]:
            with self.assertRaises(c.Problem):
                action()
            self.assertEqual(self.m.config(),raw)

    def test_missing_config_and_custom_agent(self):
        self.m.cfg.unlink()
        self.assertEqual(self.m.config(),b'')
        self.m.plist.parent.mkdir(parents=True)
        self.m.plist.write_bytes(c.plistlib.dumps(dict(Label="foreign")))
        with self.assertRaises(c.Problem):
            self.m.install()

    def test_existing_address_with_unrelated_config_edit(self):
        self.m.write(self.orig,True)
        self.m.cfg.write_bytes(self.m.config()+b'# later change\n')
        self.m.restore(True)
        self.assertEqual(self.m.config(),self.orig+b'# later change\n')
