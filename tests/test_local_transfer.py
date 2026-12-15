import socket, socketserver, sys, tempfile, threading, unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import deploy
from local_preview import Local

class LoopbackFTP(socketserver.StreamRequestHandler):
    def handle(self):
        def reply(msg): self.wfile.write((msg+'\r\n').encode())
        reply('220 Test')
        self.request.settimeout(4)
        for line in self.rfile:
            op,_,arg=line.decode().strip().partition(' ')
            if op=='USER': reply('331 password')
            elif op=='PASS': reply('230 ok' if arg=='dummy-only' else '530 denied')
            elif op in ('CWD','TYPE','MKD'): reply('250 ok')
            elif op=='PASV':
                listener=socket.socket()
                listener.bind(('127.0.0.1',0))
                listener.listen(1)
                listener.settimeout(4)
                port=listener.getsockname()[1]
                reply(f'227 Passive (127,0,0,1,{port//256},{port%256})')
            elif op=='STOR':
                reply('150 data')
                with listener,listener.accept()[0] as data:
                    data.settimeout(4)
                    with data.makefile('rb') as f: self.server.files[arg]=f.read()
                reply('226 done')
            elif op=='RNFR': old=arg; reply('350 ok')
            elif op=='RNTO': self.server.files[arg]=self.server.files.pop(old); reply('250 renamed')
            elif op=='QUIT': reply('221 bye');return
            else: reply('500 unknown')

class Transfer(unittest.TestCase):
    def test_paired_transfer(self):
        with tempfile.TemporaryDirectory() as td, socketserver.TCPServer(('127.0.0.1',0),LoopbackFTP) as server:
            server.files={}
            threading.Thread(target=server.serve_forever,daemon=True).start()
            try:
                root=Path(td)
                svc=Local({},root)
                r=dict(protocol='ftp',host='127.0.0.1',port=server.server_address[1],username='fixture',password='dummy-only',remote_root='/site',passive=True)
                options=dict(paired=False,remote=r)
                body=b'<h1>Test</h1>'
                (root/'index.html').write_bytes(body)
                files={'index.html':deploy.digest(body)}
                def run(): return svc.transfer(root,files,options)
                with self.assertRaisesRegex(deploy.DeployError,'Pair'): run()
                options['paired']=True
                with self.assertRaisesRegex(deploy.DeployError,'explicit'): run()
                r['allow_insecure_ftp']=True
                self.assertEqual(run()['uploaded'],1)
                self.assertEqual(server.files,{'/site/index.html':body})
                self.assertEqual(run()['uploaded'],0)
                for f in root.glob('*.json'): self.assertNotIn('dummy-only',f.read_text())
            finally: server.shutdown()
