import contextlib
import http.server
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import deploy as d

class Site(http.server.BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def do_GET(self):
        item=self.server.responses.get(self.path)
        if item is None: self.send_error(404); return
        status,ctype,body,headers=item
        self.send_response(status); self.send_header('Content-Type',ctype)
        for k,v in headers.items(): self.send_header(k,v)
        self.end_headers(); self.wfile.write(body)

def item(body,ctype='text/html',status=200,headers=None): return (status,ctype,body,headers or {})

class ExportTests(unittest.TestCase):
    def setUp(self):
        self.t=tempfile.TemporaryDirectory(); self.root=Path(self.t.name); self.uploads=self.root/'uploads'; self.slot=self.uploads/'published'/'a'; self.slot.mkdir(parents=True)
        (self.slot.parent/'current').write_text('a\n'); self.out=self.root/'out'
        self.http=http.server.ThreadingHTTPServer(('127.0.0.1',0),Site); self.http.responses={}; self.thread=threading.Thread(target=self.http.serve_forever,daemon=True); self.thread.start(); self.origin=f'http://127.0.0.1:{self.http.server_port}'
    def tearDown(self): self.http.shutdown(); self.http.server_close(); self.t.cleanup()
    def page(self,rel,body,public=True):
        f=self.slot/rel; f.parent.mkdir(parents=True,exist_ok=True); f.write_bytes(body)
        if public: self.http.responses[d.quoted(d.route_for(rel))]=item(body)
    def asset(self,path,body,ctype): self.http.responses[path]=item(body,ctype)
    def export(self,**kwargs): return d.Exporter(self.origin,self.uploads,**kwargs).export(self.out)
    def test_static_site_css_media_and_js(self):
        self.page('index.html',b'<html><link rel="stylesheet" href="/_instatic/css/a.css"><a href="/posts/hello">Read</a><script src="/_instatic/assets/1/main.js"></script><img srcset="/uploads/1.webp 1x, /uploads/2.webp 2x"></html>')
        self.page('posts/hello.html',b'<html><a href="/">Home</a></html>')
        self.asset('/_instatic/css/a.css',b'@import "b.css"; .a{background:url(/uploads/a.png)}','text/css')
        self.asset('/_instatic/css/b.css',b'@font-face{src:url(/uploads/f.woff2)}','text/css')
        self.asset('/_instatic/assets/1/main.js',b'import "./chunk.js";','text/javascript')
        self.asset('/_instatic/assets/1/chunk.js',b'export const a=1;','text/javascript')
        for name,typ in [('1.webp','image/webp'),('2.webp','image/webp'),('a.png','image/png'),('f.woff2','font/woff2')]: self.asset('/uploads/'+name,b'test',typ)
        (self.uploads/'private.txt').write_text('do not copy')
        result=self.export(); self.assertEqual(len(result),11); self.assertTrue((self.out/'uploads/f.woff2').is_file()); self.assertNotIn('private.txt',result); self.assertTrue((self.out/'.htaccess').exists())
    def test_dynamic_holes(self):
        self.page('index.html',b'<instatic-hole></instatic-hole>'); self.assertRaisesRegex(d.DeployError,'dynamic Instatic hole',self.export)
    def test_native_form(self):
        self.page('index.html',b'<form method="post"></form>'); self.assertRaisesRegex(d.DeployError,'HTML form',self.export)
    def test_protected_page(self):
        self.page('index.html',b'<html>secret</html>',False); self.http.responses['/']=item(b'login',status=403); self.assertRaisesRegex(d.DeployError,'HTTP 403',self.export)
    def test_anonymous_mismatch(self):
        self.page('index.html',b'<html>secret</html>'); self.http.responses['/']=item(b'<html>login</html>'); self.assertRaisesRegex(d.DeployError,'differs',self.export)
    def test_redirect_not_followed(self):
        self.page('index.html',b'<html>hi</html>'); self.http.responses['/']=item(b'',status=302,headers={'Location':'/other'}); self.assertRaisesRegex(d.DeployError,'HTTP 302',self.export)
    def test_unreferenced_media_not_copied(self):
        self.page('index.html',b'<html>hi</html>'); self.asset('/uploads/draft.png',b'private','image/png'); self.assertNotIn('uploads/draft.png',self.export())
    def test_stale_slot_pointer(self):
        self.page('index.html',b'<html>hi</html>'); other=self.slot.parent/'b'; other.mkdir(); (other/'index.html').write_bytes(b'<html>next</html>'); self.http.responses['/']=item(b'<html>next</html>'); self.slot.parent.joinpath('current').write_text('b'); self.assertIn('index.html',self.export()); self.assertIn(b'next',(self.out/'index.html').read_bytes())
    def test_publish_changes_during_export(self):
        self.page('index.html',b'<html>hi</html>'); original=d.fetch
        def changed(*args):
            value=original(*args); (self.slot/'index.html').write_bytes(b'<html>changed</html>'); return value
        with patch.object(d,'fetch',changed): self.assertRaises(d.Changed,self.export)
    def test_unsafe_upload(self):
        self.page('index.html',b'<img src="/uploads/x.php.jpg">'); self.assertRaisesRegex(d.DeployError,'Unsafe file path',self.export)
    def test_missing_asset(self):
        self.page('index.html',b'<img src="/uploads/missing.png">'); self.assertRaisesRegex(d.DeployError,'HTTP 404',self.export)
    def test_external_asset_not_fetched(self):
        self.page('index.html',b'<img src="https://cdn.example.com/image.png">'); self.assertEqual(set(self.export()),{'index.html','.htaccess'})
    def test_same_path_different_query_bytes(self):
        self.page('index.html',b'<img src="/uploads/a.png?v=1"><img src="/uploads/a.png?v=2">'); self.asset('/uploads/a.png?v=1',b'one','image/png'); self.asset('/uploads/a.png?v=2',b'two','image/png'); self.assertRaisesRegex(d.DeployError,'Query-dependent asset',self.export)
    def test_private_origin_absolute(self):
        self.page('index.html',f'<img src="{self.origin}/uploads/a.png">'.encode()); self.assertRaisesRegex(d.DeployError,'private CMS origin',lambda:self.export(public_origin='https://example.com'))
    def test_extra_public_file(self):
        self.page('index.html',b'<html>hi</html>'); self.asset('/robots.txt',b'User-agent: *','text/plain'); self.assertIn('robots.txt',self.export(extra_files=['/robots.txt']))

    def test_optional_generation_then_cms_precedence(self):
        import base64
        png=base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=')
        self.page('index.html',b'<link rel="icon" href="/uploads/logo.png">')
        self.page('private.html',b'<meta content="follow, NOINDEX" name="robots">')
        self.page('news/index.html',b'<h1>News</h1>')
        self.page('more & more.html',b'<h1>More</h1>')
        self.asset('/uploads/logo.png',png,'image/png')
        x=d.Exporter(self.origin,self.uploads,'https://example.org',d.OPTIONAL,'User-agent: *\nDisallow: /test')
        result=x.export(self.out)
        self.assertIn('private.html',result)
        self.assertEqual(set(x.sources.values()),{'generated'})
        self.assertEqual((self.out/'robots.txt').read_text(),'User-agent: *\nDisallow: /test\n\nSitemap: https://example.org/sitemap.xml\n')
        tree=d.ET.parse(self.out/'sitemap.xml')
        self.assertEqual([e.text for e in tree.findall('.//{*}loc')],['https://example.org/','https://example.org/more%20&%20more','https://example.org/news/'])
        ico=(self.out/'favicon.ico').read_bytes()
        self.assertTrue(d.valid_ico(ico))
        self.assertEqual(ico[22:],png)
        cms={'robots.txt':b'User-agent: *\nDisallow: /','sitemap.xml':b'<sitemapindex/>','favicon.ico':ico}
        for name,value in cms.items(): self.asset('/'+name,value,'application/octet-stream')
        other=self.root/'next'
        x.export(other)
        self.assertEqual(set(x.sources.values()),{'cms'})
        self.assertFalse(x.warnings)
        for name,value in cms.items(): self.assertEqual((other/name).read_bytes(),value)

    def test_missing_optional_icon_and_invalid_sitemap(self):
        self.page('index.html',b'<link rel="icon" href="/uploads/gone.png">')
        self.asset('/sitemap.xml',b'<html>not found</html>','text/html')
        x=d.Exporter(self.origin,self.uploads,None,d.OPTIONAL)
        result=x.export(self.out)
        self.assertNotIn('favicon.ico',result)
        self.assertEqual(x.sources['favicon.ico'],'skipped')
        self.assertEqual(x.sources['sitemap.xml'],'generated')
        self.assertTrue(x.warnings)

    def test_no_duplicate_sitemap_directive(self):
        self.page('index.html',b'Home')
        self.export(extra_files=d.OPTIONAL,robots_rules='User-agent: *\nSitemap: https://example.com/custom.xml')
        self.assertEqual((self.out/'robots.txt').read_text().count('Sitemap:'),1)

class FakeRemote:
    def __init__(self,ops): self.ops=ops
    def __enter__(self): return self
    def __exit__(self,*args): pass
    def check_root(self,p): self.ops.append(('root',p))
    def upload(self,local,remote): self.ops.append(('upload',remote,local.read_bytes()))
    def delete(self,p): self.ops.append(('delete',p))

class SyncTests(unittest.TestCase):
    def setUp(self):
        self.t=tempfile.TemporaryDirectory(); self.root=Path(self.t.name); self.out=self.root/'out'; self.out.mkdir(); self.state=self.root/'state'; self.ops=[]
        self.profile={'id':'test','protocol':'ftps','host':'example.com','username':'u','remote_root':'/html'}
    def tearDown(self): self.t.cleanup()
    def manifest(self,files):
        for path,data in files.items():
            f=self.out/path; f.parent.mkdir(parents=True,exist_ok=True); f.write_bytes(data)
        return {p:d.digest(v) for p,v in files.items()}
    def sync(self,m,**kwargs): return d.sync(self.profile,self.out,m,self.state,remote_factory=lambda p:FakeRemote(self.ops),**kwargs)
    def test_initial_and_incremental(self):
        m=self.manifest({'index.html':b'html','x.css':b'css'}); self.assertEqual(self.sync(m)['uploaded'],2); self.assertEqual(self.ops[1][1],'/html/x.css'); self.assertEqual(self.ops[2][1],'/html/index.html'); self.ops.clear(); self.assertEqual(self.sync(m)['uploaded'],0); self.assertEqual(self.ops,[])
        m=self.manifest({'index.html':b'new','x.css':b'css'}); self.assertEqual(self.sync(m)['uploaded'],1)
    def test_managed_delete_opt_in(self):
        self.sync(self.manifest({'index.html':b'html','old.html':b'old','a.css':b'css'})); m=self.manifest({'index.html':b'html'}); self.assertRaisesRegex(d.DeployError,'pages were removed',lambda:self.sync(m)); self.profile['delete_managed']=True; self.ops.clear(); self.assertEqual(self.sync(m)['deleted'],2); self.assertIn(('delete','/html/old.html'),self.ops); self.assertIn(('delete','/html/a.css'),self.ops)
    def test_retain_obsolete_assets(self):
        self.sync(self.manifest({'index.html':b'html','a.css':b'css'})); self.ops.clear(); result=self.sync(self.manifest({'index.html':b'html','b.css':b'new'})); self.assertEqual(result['retained'],1); self.assertFalse(any(o[0]=='delete' for o in self.ops))
    def test_target_identity(self):
        m=self.manifest({'index.html':b'html'}); self.sync(m); self.profile['remote_root']='/wrong'; self.assertRaisesRegex(d.DeployError,'Target changed',lambda:self.sync(m))
    def test_force(self):
        m=self.manifest({'index.html':b'html'}); self.sync(m); self.assertEqual(self.sync(m,force=True)['uploaded'],1)
    def test_plain_ftp_opt_in(self):
        self.profile['protocol']='ftp'; self.assertRaisesRegex(d.DeployError,'explicit',lambda:d.validate_profile(self.profile)); self.profile['allow_insecure_ftp']=True; d.validate_profile(self.profile)
    def test_sftp_hostkey_required(self):
        self.profile['protocol']='sftp'; self.assertRaisesRegex(d.DeployError,'known_hosts',lambda:d.validate_profile(self.profile))
    def test_remote_root_validation(self):
        for p in ['/','/../etc','relative','/html/','/a\nb']:
            with self.subTest(p=p): self.assertRaises(d.DeployError,d.remote_path,p)

if __name__=='__main__': unittest.main()
