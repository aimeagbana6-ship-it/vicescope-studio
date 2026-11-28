"""Exercise the real yt-dlp, FFmpeg and HTTP delivery with generated local tracks."""
import functools
import http.server
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from app import full_downloads as full


class FullDownloadTest(unittest.TestCase):
    def test_transfer_and_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(['ffmpeg','-loglevel','error','-f','lavfi','-i','color=s=640x360:r=3',
                            '-t','2','-c:v','libx264',str(root/'v.mp4')], check=True)
            subprocess.run(['ffmpeg','-loglevel','error','-f','lavfi','-i','sine',
                            '-t','2','-c:a','aac',str(root/'a.m4a')], check=True)
            handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=tmp)
            server = http.server.ThreadingHTTPServer(('127.0.0.1',0), handler)
            self.addCleanup(server.server_close)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.shutdown)
            origin = 'http://127.0.0.1:'+str(server.server_port)
            tracks = [dict(format_id='v',url=origin+'/v.mp4',ext='mp4',height=360,
                           protocol='http',vcodec='avc1',acodec='none'),
                      dict(format_id='a',url=origin+'/a.m4a',ext='m4a',
                           protocol='http',vcodec='none',acodec='mp4a')]
            metadata = dict(id='fixture',title='Fixture',duration=2,extractor='generic',
                            extractor_key='Generic',webpage_url=origin,formats=tracks)
            fixture = root/'fixture.json'
            fixture.write_text(json.dumps(metadata))
            app = FastAPI()
            full.install(app, root, lambda request: None)
            source = dict(url='https://youtu.be/aaaaaaaaaaa',authorized=True,resolution=360)
            # Use a local extractor response for both inspections and the transfer.
            with patch.object(full,'CLI',full.CLI+['--load-info-json',str(fixture)]), TestClient(app) as client:
                client.headers['x-studio-user']='owner'
                self.assertEqual(client.post('/api/full',json={**source,'authorized':False}).status_code,400)
                self.assertEqual(client.post('/api/full/info',json=source).json()['resolutions'],[360])
                self.assertEqual(client.post('/api/full',json={**source,'resolution':2160}).status_code,422)
                path='/api/full/'+client.post('/api/full',json=source).json()['id']
                deadline=time.monotonic()+40
                while time.monotonic()<deadline:
                    data=client.get(path).json()
                    if data['stage'] in ('done','failed'):
                        break
                    time.sleep(.3)
                self.assertEqual(data['stage'],'done',data)
                self.assertEqual(data['media']['height'],360)
                self.assertGreater(data['received_bytes'],0)
                self.assertEqual(client.get(path+'/file',headers={'x-studio-user':'other'}).status_code,404)
                self.assertEqual(client.get(path+'/file',headers={'range':'bytes=0-7'}).status_code,206)
                output=root/'received.mp4'
                output.write_bytes(client.get(path+'/file').content)
                subprocess.run(['ffmpeg','-v','error','-xerror','-i',str(output),
                                '-map','0:v','-map','0:a','-f','null','-'],check=True)
                self.assertTrue(client.post(path+'/confirm').json()['confirmed'])
                self.assertEqual(client.get(path).status_code,404)
                second='/api/full/'+client.post('/api/full',json=source).json()['id']
                self.assertEqual(client.post(second+'/cancel').json()['stage'],'cancelled')
                self.assertEqual(client.get(second+'/file').status_code,409)
                time.sleep(2)


if __name__=='__main__':
    unittest.main()
