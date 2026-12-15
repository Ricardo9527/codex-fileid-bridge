"""Expiry preflight on isolated caches; no model calls or public uploads."""
import asyncio
import hashlib
import json
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from multidict import CIMultiDict
import bridge


class FileExpiryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state = Path(self.temp.name)
        self.b = bridge.Bridge(self.state, None)
        self.headers = CIMultiDict({'Authorization':'Bearer fixture','ChatGPT-Account-Id':'account'})
        self.key = (hashlib.sha256(b'account').hexdigest(), hashlib.sha256(b'image').hexdigest())
        self.uploads = 0
        async def upload(*args):
            self.uploads += 1
            await asyncio.sleep(.01)
            return 'file_new_' + str(self.uploads)
        self.b.upload = upload

    async def asyncTearDown(self):
        if self.b.session: await self.b.session.close()
        self.b.db.close()
        self.temp.cleanup()

    def seed(self, created, fid='file_old'):
        self.b.db.execute('INSERT INTO files VALUES (?,?,?,?)', (*self.key,fid,created))
        self.b.db.commit()

    async def test_legacy_cache_before_and_at_seven_day_boundary(self):
        now=time.time();self.seed(now-bridge.FILE_TTL_SECONDS+.01)
        with patch.object(bridge.time,'time',return_value=now):
            self.assertEqual(await self.b.reference(b'image','image/png',self.headers),('file_old',True))
        with patch.object(bridge.time,'time',return_value=now+.01):
            self.assertEqual(await self.b.reference(b'image','image/png',self.headers),('file_new_1',False))
        self.assertEqual(self.uploads,1)

    async def test_server_deadline_overrides_legacy_age_in_both_directions(self):
        now=time.time();self.seed(now-8*86400)
        self.b.remember_expiration('file_old',{'expiration_time':datetime.fromtimestamp(now+3600,timezone.utc).isoformat()})
        self.assertEqual(await self.b.reference(b'image','image/png',self.headers),('file_old',True))
        self.b.remember_expiration('file_old',{'expiration_time':datetime.fromtimestamp(now-1,timezone.utc).isoformat()})
        self.assertEqual(await self.b.reference(b'image','image/png',self.headers),('file_new_1',False))
        self.assertEqual(self.b.db.execute('select count(*) from file_expiry').fetchone()[0],0)

    async def test_prediction_leaves_expired_cache_untouched(self):
        self.seed(time.time()-8*86400)
        with self.assertRaises(bridge.FileReferenceError):
            await self.b.reference(b'image','image/png',self.headers,cache_only=True)
        self.assertEqual(self.uploads,0)
        self.assertEqual(self.b.db.execute('select file_id from files').fetchone()[0],'file_old')

    async def test_failed_refresh_preserves_old_entry(self):
        self.seed(time.time()-8*86400)
        async def fail(*args):raise bridge.UploadError('fixture failure')
        self.b.upload=fail
        with self.assertRaises(bridge.UploadError):
            await self.b.reference(b'image','image/png',self.headers)
        self.assertEqual(self.b.db.execute('select file_id from files').fetchone()[0],'file_old')

    async def test_cancelled_refresh_preserves_old_entry_and_releases_slot(self):
        self.seed(time.time()-8*86400);started=asyncio.Event()
        async def slow(*args):
            started.set();await asyncio.Event().wait()
        self.b.upload=slow
        task=asyncio.create_task(self.b.reference(b'image','image/png',self.headers))
        await started.wait();task.cancel()
        with self.assertRaises(asyncio.CancelledError):await task
        self.assertEqual(self.b.db.execute('select file_id from files').fetchone()[0],'file_old')
        self.assertEqual(self.b.upload_slots._value,3)

    async def test_concurrent_requests_refresh_same_expired_image_once(self):
        self.seed(time.time()-8*86400)
        results=await asyncio.gather(*(self.b.reference(b'image','image/png',self.headers) for _ in range(20)))
        self.assertEqual(self.uploads,1)
        self.assertEqual({r[0] for r in results},{'file_new_1'})
        self.assertEqual(sum(not r[1] for r in results),1)

    async def test_unrelated_accounts_are_unchanged(self):
        self.seed(time.time()-8*86400)
        self.b.db.execute('insert into files values (?,?,?,?)',('other',self.key[1],'file_other',0));self.b.db.commit()
        await self.b.reference(b'image','image/png',self.headers)
        self.assertEqual(self.b.db.execute('select file_id from files where account=?',('other',)).fetchone()[0],'file_other')

    async def test_reopening_legacy_db_preserves_four_column_rollback_contract(self):
        self.b.db.close()
        db=sqlite3.connect(self.state/'cache.sqlite3')
        db.execute('drop table file_expiry');db.execute('insert into files values (?,?,?,?)',(*self.key,'file_old',0));db.commit();db.close()
        self.b=bridge.Bridge(self.state,None)
        self.assertEqual(len(self.b.db.execute('pragma table_info(files)').fetchall()),4)
        self.assertEqual(self.b.db.execute('select file_id from files').fetchone()[0],'file_old')
        self.b.db.execute('insert into files values (?,?,?,?)',('legacy','legacy','file_legacy',time.time()));self.b.db.commit()

    async def test_real_upload_flow_persists_final_server_expiry(self):
        deadline=datetime.now(timezone.utc).timestamp()+12345
        calls=[]
        async def api(stage,*args):
            calls.append(stage)
            if stage=='create_file':return {'file_id':'file_uploaded','upload_url':'https://fixture.oaiusercontent.com/upload','expiration_time':datetime.fromtimestamp(deadline-100,timezone.utc).isoformat()}
            return {'status':'success','expiration_time':datetime.fromtimestamp(deadline,timezone.utc).isoformat()}
        self.b.api_json=api
        class Response:
            status=201
            headers={}
            async def read(self):return b''
            async def __aenter__(self):return self
            async def __aexit__(self,*args):pass
        class Session:
            def request(self,*args,**kwargs):return Response()
            async def close(self):pass
        self.b.session=Session()
        fid=await bridge.Bridge.upload(self.b,b'image','image/png',self.headers,'digest')
        self.assertEqual(fid,'file_uploaded')
        self.assertEqual(calls,['create_file','finalize_file'])
        self.assertAlmostEqual(self.b.db.execute('select expires_at from file_expiry where file_id=?',(fid,)).fetchone()[0],deadline,places=5)

    async def test_formal_http_request_refreshes_before_first_model_request(self):
        import base64
        self.seed(time.time()-8*86400);received=[]
        async def remote(request):
            received.append((await request.json())['input'][0]['file_id'])
            return web.Response(body=b'data: {"type":"response.completed"}\n\n',content_type='text/event-stream')
        upstream=web.Application();upstream.router.add_post(bridge.PREFIX+'/responses',remote)
        local=web.Application();local.router.add_post(bridge.PREFIX+'/responses',self.b.route)
        self.b.session=aiohttp.ClientSession()
        async with TestServer(upstream) as server,TestClient(TestServer(local)) as client:
            with patch.object(bridge,'ROOT',str(server.make_url('')).rstrip('/')):
                r=await client.post(bridge.PREFIX+'/responses',headers=self.headers,json={'input':[{'type':'input_image','image_url':'data:image/png;base64,'+base64.b64encode(b'image').decode()}]})
                self.assertIn(b'response.completed',await r.read())
        self.assertEqual(received,['file_new_1'])
        self.assertEqual(self.uploads,1)
