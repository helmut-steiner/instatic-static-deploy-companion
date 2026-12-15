#!/usr/bin/env python3
"""Static deployment companion for Instatic. No CMS writes or database access."""
import argparse
import io, struct
import xml.etree.ElementTree as ET
import contextlib
import ftplib
import sys
if sys.platform == "win32":
    import msvcrt
else:
    import fcntl
import hashlib
import hmac
import http.server
import json
import logging
import os
import re
import shutil
import ssl
import stat
import tempfile
import threading
import time
import urllib.error
import urllib.parse as u
import urllib.request as req
import uuid
from pathlib import Path
from html.parser import HTMLParser

LOG = logging.getLogger('instatic-deploy')
MAX_FILE = 100 * 1024 * 1024
SAFE_ID = re.compile(r'^[a-zA-Z0-9_-]{1,60}$')
ALLOWED = ('/_instatic/css/', '/_instatic/assets/', '/_instatic/module-js/', '/_instatic/runtime/cache/', '/uploads/')
DYNAMIC = ('/_instatic/hole', '/_instatic/loop', '/_instatic/plugins/', '/_instatic/forms', '/_instatic/member', '/admin/')
CSS_URL = re.compile(r'''url\(\s*(?:"([^"]*)"|'([^']*)'|([^)]*?))\s*\)|@import\s+(?:"([^"]+)"|'([^']+)')''', re.I)
JS_IMPORT = re.compile(r'''(?:\bimport\s*(?:\(\s*)?|\b(?:import|export)\s+[^;\n]*?\sfrom\s*)["']((?:\.{1,2}/|/)[^"']+)["']''')
ASSET_EXT = {'.css','.js','.mjs','.json','.map','.webmanifest','.ico','.jpg','.jpeg','.png','.gif','.webp','.avif','.svg','.bmp','.tif','.tiff','.woff','.woff2','.ttf','.otf','.eot','.pdf','.txt','.xml','.mp4','.webm','.ogv','.mp3','.ogg','.wav','.m4a','.aac','.wasm','.vtt','.glb','.gltf','.bin','.ktx2'}
UNSAFE_EXT = {'.php','.php3','.php4','.php5','.php7','.php8','.phtml','.phar','.cgi','.pl','.py','.sh','.asp','.aspx','.jsp','.exe','.dll','.so','.htaccess','.htpasswd','.sqlite','.db','.sql','.env'}

class DeployError(Exception): pass
class Changed(DeployError): pass

def digest(data): return hashlib.sha256(data).hexdigest()
def read_json(p, default=None):
    if not p.exists() and default is not None: return default
    return json.loads(p.read_text(encoding='utf-8'))
def save_json(p, value):
    p.parent.mkdir(parents=True, exist_ok=True)
    t=p.with_name(p.name+'.tmp'); t.write_text(json.dumps(value,indent=2),encoding='utf-8'); os.replace(t,p)

def safe_rel(path):
    if not isinstance(path,str) or not path or path.startswith('/') or '\\' in path or any(ord(c)<32 or ord(c)==127 for c in path):
        raise DeployError(f'Unsafe file path: {path!r}')
    parts=path.split('/')
    if any(p in ('','.','..') or p.startswith('.') or p.endswith(('.', ' ')) or ':' in p or any(ext.lower() in UNSAFE_EXT for ext in Path(p).suffixes) for p in parts):
        raise DeployError(f'Unsafe file path: {path!r}')
    return path

def remote_path(path):
    if not isinstance(path,str) or not path.startswith('/') or path == '/' or path.endswith('/'):
        raise DeployError('remote_root must be a dedicated absolute directory, not /')
    return '/'+safe_rel(path[1:])

def origin(url):
    p=u.urlsplit(url)
    return (p.scheme.lower(), p.hostname, p.port or (443 if p.scheme=='https' else 80))

def validate_origin(url):
    p=u.urlsplit(url)
    if p.scheme not in ('http','https') or not p.hostname or p.username or p.password or p.query or p.fragment or p.path not in ('','/'):
        raise DeployError('source_url and public_origin must be HTTP(S) origins without a path')
    return url.rstrip('/')

class NoRedirect(req.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs): return None

OPENER=req.build_opener(req.ProxyHandler({}), NoRedirect())

def fetch(base,path):
    # The origin is operator configuration, never supplied by page content. No cookies or redirects.
    if not path.startswith('/') or path.startswith('//'): raise DeployError('Invalid source path')
    url=base+path
    try:
        with OPENER.open(req.Request(url,headers={'Accept-Encoding':'identity','User-Agent':'InstaticStaticDeploy/0.1'}),timeout=20) as r:
            if r.status != 200: raise DeployError(f'Source returned HTTP {r.status} for {path}')
            if 'no-store' in r.headers.get('Cache-Control','').lower() or 'private' in r.headers.get('Cache-Control','').lower():
                raise DeployError(f'Non-public cache policy for {path}')
            data=r.read(MAX_FILE+1)
            if len(data)>MAX_FILE: raise DeployError(f'File exceeds limit: {path}')
            return data, r.headers.get_content_type()
    except urllib.error.HTTPError as e:
        code=e.code; e.close(); raise DeployError(f'Source returned HTTP {code} for {path}') from None
    except (OSError,urllib.error.URLError) as e: raise DeployError(f'Cannot fetch source path {path}: {type(e).__name__}') from None

def active_slot(root):
    pointer=root/'published'/'current'
    if pointer.is_symlink():
        slot=pointer.resolve()
        if slot not in ((root/'published'/'a').resolve(),(root/'published'/'b').resolve()): raise DeployError('Unexpected current symlink')
    elif pointer.is_file():
        name=pointer.read_text(encoding='utf-8').strip().rstrip('/')
        if name not in ('a','b'): raise DeployError('Unexpected publish pointer content')
        slot=pointer.parent/name
    else: raise DeployError('No published/current pointer; publish the site first')
    if slot.is_symlink() or not slot.is_dir(): raise DeployError('Active slot is not a regular directory')
    return slot

def slot_snapshot(root):
    slot=active_slot(root); entries={}
    for p in sorted(slot.rglob('*')):
        if p.is_symlink(): raise DeployError('Symlink inside published slot')
        if not p.is_file(): continue
        rel=p.relative_to(slot).as_posix()
        if rel.endswith('.tmp'): continue
        safe_rel(rel)
        s=p.stat(); entries[rel]=(s.st_size,s.st_mtime_ns,s.st_ino)
    if 'index.html' not in entries: raise DeployError('Published home page missing; run a full-site publish')
    return slot,entries

def route_for(rel):
    if rel=='index.html': return '/'
    if rel.endswith('/index.html'): return '/'+rel[:-10]
    return '/'+rel[:-5]

def quoted(path): return u.quote(path,safe='/:@!$&\'()*+,;=-._~')

def css_refs(s): return [next(x for x in m.groups() if x is not None).strip() for m in CSS_URL.finditer(s)]

class Scan(HTMLParser):
    def __init__(self): super().__init__(convert_charrefs=True); self.refs=[]; self.errors=[]; self.noindex=False; self.in_style=False; self.in_importmap=False; self.importmap=''; self.in_script=False; self.script=''
    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        if tag=='meta' and (a.get('name') or '').strip().lower() in ('robots','googlebot','bingbot'):
            if set(re.split(r'[,\s]+',(a.get('content') or '').lower())) & {'noindex','none'}:
                self.noindex=True
        if tag=='instatic-hole': self.errors.append('dynamic Instatic hole')
        if tag=='form': self.errors.append('HTML form (requires review/backend)')
        if tag=='base': self.errors.append('base tag (unsupported URL resolution)')
        if tag=='style': self.in_style=True
        if tag=='script':
            self.in_importmap=a.get('type')=='importmap'; self.in_script=not a.get('src') and not self.in_importmap; self.importmap=''; self.script=''
        for k in ('src','poster','data-src','data-poster'):
            if a.get(k): self.refs.append((a[k], 'asset'))
        if tag=='object' and a.get('data'): self.refs.append((a['data'],'asset'))
        if tag in ('iframe','object','embed'): self.errors.append(f'{tag} requires manual review')
        for k in ('srcset','data-srcset','imagesrcset'):
            if a.get(k) and not a[k].lstrip().startswith('data:'):
                for item in a[k].split(','):
                    if item.strip(): self.refs.append((item.strip().split()[0],'asset'))
        if tag=='link' and a.get('href'):
            rel=set((a.get('rel') or '').lower().split())
            if rel & {'stylesheet','preload','modulepreload','manifest'}: self.refs.append((a['href'],'asset'))
            elif rel & {'icon','shortcut','apple-touch-icon','mask-icon'}: self.refs.append((a['href'],'icon'))
        if tag in ('a','area') and a.get('href'): self.refs.append((a['href'],'link'))
        if a.get('style'): self.refs += [(v,'asset') for v in css_refs(a['style'])]
        if tag=='meta' and a.get('content') and (a.get('property') or a.get('name') or '') in ('og:image','og:image:url','twitter:image'): self.refs.append((a['content'],'asset'))
    def handle_startendtag(self,tag,attrs): self.handle_starttag(tag,attrs); self.handle_endtag(tag)
    def handle_data(self,data):
        if self.in_style: self.refs += [(v,'asset') for v in css_refs(data)]
        if self.in_importmap: self.importmap+=data
        if self.in_script: self.script+=data
    def handle_endtag(self,tag):
        if tag=='style': self.in_style=False
        if tag=='script':
            if self.in_importmap:
                try:
                    j=json.loads(self.importmap); values=list(j.get('imports',{}).values())
                    for mapping in j.get('scopes',{}).values(): values+=list(mapping.values())
                    for v in values:
                        if not isinstance(v,str) or v.endswith('/'): self.errors.append('import-map directory prefix requires manual export')
                        else: self.refs.append((v,'asset'))
                except (ValueError,TypeError,AttributeError): self.errors.append('invalid import map')
            if self.in_script:
                self.refs += [(v,'asset') for v in JS_IMPORT.findall(self.script)]
                if any(v in self.script for v in DYNAMIC): self.errors.append('inline script uses CMS runtime endpoint')
            self.in_importmap=False; self.in_script=False

APACHE='''# Generated by Instatic Deploy. Apache 2.4, site at domain root.
DirectoryIndex index.html
RewriteEngine On
RewriteCond %{REQUEST_FILENAME} !-f
RewriteCond %{DOCUMENT_ROOT}/$1.html -f
RewriteRule ^(.+?)/?$ $1.html [L]
'''

DEFAULT_RULES='User-agent: *\nAllow: /'
OPTIONAL=('/sitemap.xml','/robots.txt','/favicon.ico')

def valid_ico(data):
    if len(data)<22 or data[:4]!=b'\0\0\1\0': return False
    count=struct.unpack_from('<H',data,4)[0]
    if not 1<=count<=256 or len(data)<6+16*count: return False
    for i in range(count):
        size,start=struct.unpack_from('<II',data,14+16*i)
        if start<6+16*count or size<8 or start+size>len(data): return False
    return True

def convert_icon(data):
    if valid_ico(data): return data
    # ICO can embed a square PNG without resampling or recompression.
    if data.startswith(b'\x89PNG\r\n\x1a\n') and data[12:16]==b'IHDR' and b'IEND' in data[24:]:
        w,h=struct.unpack_from('>II',data,16)
        if w==h and 0<w<=256:
            return struct.pack('<HHHBBBBHHII',0,1,1,w%256,h%256,0,0,1,32,len(data),22)+data
    try:
        from PIL import Image, ImageOps
        with Image.open(io.BytesIO(data),formats=['PNG','JPEG','WEBP','GIF','BMP']) as source:
            if source.width*source.height>16000000: return None
            icon=ImageOps.pad(source.convert('RGBA'),(256,256),color=(0,0,0,0))
            buf=io.BytesIO()
            icon.save(buf,format='ICO',sizes=[(n,n) for n in (16,32,48,64,128,256)])
            return buf.getvalue()
    except (ImportError,ValueError,OSError,SyntaxError):
        return None

def usable_optional(path,data):
    if not data.strip(): return False
    if path=='/favicon.ico': return valid_ico(data)
    if path=='/robots.txt':
        try: return not data.decode('utf-8-sig').lstrip().startswith(('<','{','[')) and b'\0' not in data
        except UnicodeError: return False
    if b'<!DOCTYPE' in data.upper(): return False
    try: return ET.fromstring(data).tag.split('}')[-1] in ('urlset','sitemapindex')
    except (ET.ParseError,LookupError,ValueError): return False

def sitemap_xml(public, routes):
    root=ET.Element('urlset',xmlns='http://www.sitemaps.org/schemas/sitemap/0.9')
    for route in sorted(routes):
        ET.SubElement(ET.SubElement(root,'url'),'loc').text=public+quoted(route)
    return ET.tostring(root,encoding='utf-8',xml_declaration=True)+b'\n'

class Exporter:
    def __init__(self,source,uploads,public_origin=None,extra_files=(),robots_rules=DEFAULT_RULES):
        self.source=validate_origin(source); self.uploads=Path(uploads).resolve(); self.public=validate_origin(public_origin) if public_origin else self.source
        self.origins={origin(self.source),origin(self.public)}
        if any(f not in ('/robots.txt','/sitemap.xml','/favicon.ico') for f in extra_files): raise DeployError('Unsupported extra_public_files entry')
        self.extra_files=extra_files
        self.rules=robots_rules
        self.warnings=[]; self.sources={}
    def export(self,out):
        slot,before=slot_snapshot(self.uploads); out.mkdir(parents=True,exist_ok=True)
        pages={route_for(rel):rel for rel in before if rel.endswith('.html') and not rel.startswith('_instatic/')}
        if len(pages)>10000: raise DeployError('Page limit exceeded')
        normalized={r.rstrip('/') or '/' for r in pages}
        if len(normalized)!=len(pages): raise DeployError('Conflicting slash and non-slash page routes')
        self.warnings=[]; self.sources={}
        indexable=[]; icons=[]; refs=[]; written=set(); query_versions={}; total=0
        def write(rel,data):
            nonlocal total
            safe_rel(rel); target=out/rel
            if rel not in written: total+=len(data)
            if total>2*1024**3: raise DeployError('Export exceeds 2 GiB safety limit')
            if target.exists() and target.read_bytes()!=data: raise DeployError(f'Asset collision: {rel}')
            target.parent.mkdir(parents=True,exist_ok=True); target.write_bytes(data); written.add(rel)
        for route,rel in sorted(pages.items()):
            path=slot/rel
            if before[rel][0]>MAX_FILE: raise DeployError(f'Page too large: {rel}')
            data=path.read_bytes()
            public_data,ctype=fetch(self.source,quoted(route))
            if ctype!='text/html' or data!=public_data: raise DeployError(f'{route}: baked HTML differs from anonymous public response; check access or run full publish')
            scan=Scan(); scan.feed(data.decode('utf-8')); scan.close()
            if scan.errors: raise DeployError(f'{route}: '+', '.join(sorted(set(scan.errors))))
            if not scan.noindex: indexable.append(route)
            write(rel,data); refs.extend((route,v,k) for v,k in scan.refs)
        seen=set(); i=0
        while i<len(refs):
            base,value,kind=refs[i]; i+=1
            if len(refs)>100000: raise DeployError('Reference limit exceeded')
            value=value.strip()
            if not value or value.startswith('#') or value.startswith(('data:','mailto:','tel:','blob:','javascript:')): continue
            resolved=u.urlsplit(u.urljoin(self.public+quoted(base),value))
            if resolved.scheme not in ('http','https'): continue
            if origin(resolved.geturl()) not in self.origins: continue # external assets intentionally left external
            if resolved.username or resolved.password: raise DeployError('Credentials in page URL')
            if origin(resolved.geturl())==origin(self.source) and origin(self.source)!=origin(self.public) and u.urlsplit(value).netloc:
                raise DeployError(f'{base}: absolute link to the private CMS origin; use a root-relative or public URL')
            path=u.unquote(resolved.path or '/')
            if any(path.startswith(x) for x in DYNAMIC): raise DeployError(f'{base}: requires CMS endpoint {path}')
            if kind=='link' and path in pages:
                if re.search(r'(?:^|&)loop_.*_page=',resolved.query): raise DeployError(f'{base}: server-side loop pagination')
                continue
            if path in self.extra_files: continue
            if path in OPTIONAL: pass
            elif not any(path.startswith(p) for p in ALLOWED):
                raise DeployError(f'{base}: unresolved local {kind} {path}; full publish or use supported public assets')
            if path.startswith('/uploads/published/') or (path.startswith('/uploads/plugins/') and not re.match(r'^/uploads/plugins/[^/]+/[^/]+/(frontend|assets)/',path)):
                raise DeployError(f'Non-public upload namespace: {path}')
            rel=safe_rel(path.lstrip('/'))
            if Path(rel).suffix.lower() not in ASSET_EXT: raise DeployError(f'Unsupported asset extension: {path}')
            if kind=='icon' and rel not in icons: icons.append(rel)
            key=(rel,resolved.query)
            if key in seen: continue
            # Always check the public response, even for baked assets; never copy all uploads.
            url=quoted(path)+('?' + resolved.query if resolved.query else '')
            try:
                data,ctype=fetch(self.source,url)
                if ctype=='text/html': raise DeployError(f'Asset returned HTML: {path}')
            except DeployError:
                if kind!='icon' and path not in OPTIONAL: raise
                self.warnings.append(f'Optional asset unavailable: {path}')
                continue
            seen.add(key)
            if rel in before and (slot/rel).read_bytes()!=data: raise DeployError(f'Baked asset differs from public response: {path}')
            if rel in query_versions and query_versions[rel]!=digest(data): raise DeployError(f'Query-dependent asset cannot be exported: {path}')
            query_versions[rel]=digest(data); write(rel,data)
            if rel.endswith('.css') or ctype=='text/css': refs.extend((path,v,'asset') for v in css_refs(data.decode('utf-8')))
            if rel.endswith(('.js','.mjs')):
                text=data.decode('utf-8'); refs.extend((path,v,'asset') for v in JS_IMPORT.findall(text))
                if any(v in text for v in DYNAMIC): raise DeployError(f'{path}: script uses CMS runtime endpoint')
        # Always prefer root files supplied by the CMS, even after a previous fallback.
        for path in OPTIONAL:
            if path not in self.extra_files: continue
            name=path[1:]
            try:
                data,ctype=fetch(self.source,path)
                if ctype=='text/html' or not usable_optional(path,data):
                    raise DeployError('invalid content')
            except DeployError as exc:
                self.warnings.append(f'{name}: CMS file unavailable ({exc})')
                self.sources[name]='generated'
                if name=='sitemap.xml':
                    data=sitemap_xml(self.public,indexable)
                elif name=='robots.txt':
                    rules=self.rules.strip()
                    if 'sitemap.xml' in written and not re.search(r'(?im)^\s*sitemap\s*:',rules):
                        rules+='\n\nSitemap: '+self.public+'/sitemap.xml'
                    data=(rules.strip()+'\n').encode()
                else:
                    data=None
                    for candidate in icons:
                        if candidate in written:
                            try: data=convert_icon((out/candidate).read_bytes())
                            except Exception: data=None
                            if data: break
                    if not data:
                        self.sources[name]='skipped'
                        self.warnings.append('No convertible published favicon. Choose a square PNG up to 256 px or an ICO.')
                        continue
            else:
                self.sources[name]='cms'
            write(name,data)
        (out/'.htaccess').write_text(APACHE,encoding='utf-8'); written.add('.htaccess')
        after=slot_snapshot(self.uploads)
        if after!=(slot,before): raise Changed('Publish changed during export; retry')
        return {p:digest((out/p).read_bytes()) for p in sorted(written)}

class FTPRemote:
    def __init__(self,p):
        protocol=p['protocol']
        timeout=p.get('_timeout',30)
        self.ftp=(ftplib.FTP_TLS(context=ssl.create_default_context(),timeout=timeout)
                  if protocol=='ftps' else ftplib.FTP(timeout=timeout))
        try:
            self.ftp.connect(p['host'],int(p.get('port',21)))
            self.ftp.login(p['username'],secret(p))
            if protocol=='ftps': self.ftp.prot_p()
            self.ftp.set_pasv(p.get('passive',True))
        except Exception:
            self.ftp.close()
            raise
    def __enter__(self): return self
    def __exit__(self,*args):
        try: self.ftp.quit()
        except Exception: self.ftp.close()
    def check_root(self,path): self.ftp.cwd(path)
    def mkdirs(self,path):
        acc=''
        for part in path.strip('/').split('/'):
            acc+='/'+part
            try: self.ftp.cwd(acc)
            except ftplib.error_perm:
                try: self.ftp.mkd(acc)
                except ftplib.error_perm: pass
                self.ftp.cwd(acc)
    def upload(self,local,remote):
        self.mkdirs(remote.rsplit('/',1)[0]); tmp=remote+'.deploy-'+uuid.uuid4().hex+'.tmp'
        try:
            with local.open('rb') as f: self.ftp.storbinary('STOR '+tmp,f)
            self.ftp.rename(tmp,remote) # fail safely if server disallows overwrite; never delete existing first
        except Exception:
            with contextlib.suppress(Exception): self.ftp.delete(tmp)
            raise
    def delete(self,path):
        try: self.ftp.delete(path)
        except ftplib.error_perm as e:
            # 550 is ambiguous (permission or missing); do not silently forget the managed file.
            raise DeployError(f'FTP deletion failed for {path}') from None

class SFTPRemote:
    def __init__(self,p):
        import paramiko
        timeout=p.get('_timeout',20)
        self.ssh=paramiko.SSHClient()
        try:
            self.ssh.load_host_keys(p['known_hosts'])
            self.ssh.set_missing_host_key_policy(paramiko.RejectPolicy())
            kwargs={'hostname':p['host'],'port':int(p.get('port',22)),'username':p['username'],
                    'timeout':timeout,'banner_timeout':timeout,'auth_timeout':timeout,
                    'channel_timeout':timeout,'allow_agent':False,'look_for_keys':False}
            if p.get('key_file'):
                kwargs['key_filename']=p['key_file']
                kwargs['passphrase']=secret(p,optional=True)
            else: kwargs['password']=secret(p)
            self.ssh.connect(**kwargs)
            self.sftp=self.ssh.open_sftp()
            self.sftp.get_channel().settimeout(timeout if '_timeout' in p else 30)
        except Exception:
            self.ssh.close()
            raise
    def __enter__(self): return self
    def __exit__(self,*args):
        try: self.sftp.close()
        finally: self.ssh.close()
    def check_root(self,path):
        # Reject symlinks in every ancestor to avoid writing outside the configured tree.
        acc=''
        for part in path.strip('/').split('/'):
            acc+='/'+part
            if not stat.S_ISDIR(self.sftp.lstat(acc).st_mode): raise DeployError(f'Remote directory missing or symlink: {acc}')
    def mkdirs(self,path):
        acc=''
        for part in path.strip('/').split('/'):
            acc+='/'+part
            try: mode=self.sftp.lstat(acc).st_mode
            except FileNotFoundError: self.sftp.mkdir(acc); mode=self.sftp.lstat(acc).st_mode
            if not stat.S_ISDIR(mode): raise DeployError(f'Remote directory is not a real directory: {acc}')
    def upload(self,local,remote):
        self.mkdirs(remote.rsplit('/',1)[0]); tmp=remote+'.deploy-'+uuid.uuid4().hex+'.tmp'
        try:
            self.sftp.put(str(local),tmp,confirm=True)
            try: self.sftp.posix_rename(tmp,remote)
            except OSError:
                # Standard SFTP rename is fine for a new file, but may not overwrite; never remove existing data first.
                self.sftp.rename(tmp,remote)
        except Exception:
            with contextlib.suppress(Exception): self.sftp.remove(tmp)
            raise
    def delete(self,path):
        self.check_root(path.rsplit('/',1)[0]);
        try: self.sftp.remove(path)
        except FileNotFoundError: pass

def secret(p,optional=False):
    if '_password' in p:
        if not p['_password'] and not optional: raise DeployError('Missing transfer password')
        return p['_password'] or None
    path=p.get('password_file'); value=Path(path).read_text(encoding='utf-8').rstrip('\r\n') if path else os.environ.get(p.get('password_env',''),'')
    if not value and not optional: raise DeployError(f'Missing credential for {p["id"]}')
    return value or None

def validate_profile(p):
    if not SAFE_ID.fullmatch(p.get('id','')): raise DeployError('Invalid profile id')
    if p.get('protocol') not in ('ftp','ftps','sftp'): raise DeployError('protocol must be ftp, ftps or sftp')
    if p['protocol']=='ftp' and p.get('allow_insecure_ftp') is not True: raise DeployError('Plain FTP requires explicit allow_insecure_ftp=true')
    if not p.get('host') or not p.get('username'): raise DeployError('Missing FTP host or username')
    if p['protocol']=='sftp' and not p.get('known_hosts'): raise DeployError('SFTP requires a verified known_hosts file')
    remote_path(p['remote_root'])
    return p

def sync(p,out,manifest,state_dir,force=False,remote_factory=None):
    p=validate_profile(p); root=remote_path(p['remote_root']); state=state_dir/(p['id']+'.json')
    identity={k:p.get(k) for k in ('protocol','host','port','username','remote_root')}
    previous=read_json(state,{'target':identity,'files':{}})
    if previous.get('target')!=identity: raise DeployError(f'Target changed for {p["id"]}; choose a new profile id')
    old=previous['files']; stale=set(old)-set(manifest)
    retained=set()
    if stale and not p.get('delete_managed',False):
        if any(n.endswith('.html') for n in stale):
            raise DeployError(f'{p["id"]}: previously managed pages were removed; review and enable delete_managed before proceeding')
        retained=stale; stale=set()
    for name in set(old)|set(manifest):
        if name!='.htaccess': safe_rel(name)
    changes=[n for n,h in manifest.items() if force or old.get(n)!=h]
    # Upload assets before HTML and entry page last. Server-wide atomic swap is not available on FTP.
    changes.sort(key=lambda n:(n.endswith('.html'),n=='index.html',n))
    factory=remote_factory or (SFTPRemote if p['protocol']=='sftp' else FTPRemote)
    if not changes and not stale: return {'uploaded':0,'deleted':0,'unchanged':len(manifest),'retained':len(retained)}
    with factory(p) as r:
        r.check_root(root)  # root MUST already exist; do not silently create a mistaken target.
        # Save successful operations individually so retries are safe after partial transfers.
        for n in changes:
            r.upload(out/n,root+'/'+n); old[n]=manifest[n]; save_json(state,previous)
        for n in sorted(stale,key=lambda n:(not n.endswith('.html'),n)):
            r.delete(root+'/'+n); old.pop(n,None); save_json(state,previous)
    return {'uploaded':len(changes),'deleted':len(stale),'unchanged':len(manifest)-len(changes),'retained':len(retained)}

class Service:
    def __init__(self,config,state):
        self.c=config; self.state=state; state.mkdir(parents=True,exist_ok=True); self.trigger=threading.Event(); self.stop=threading.Event(); self.lock=threading.Lock(); self.status=read_json(state/'status.json',{'status':'idle'})
        self.force=False
    def queue(self,force=False):
        with self.lock:
            self.force|=force; self.trigger.set()
            if self.status.get('status')!='running': self.status={'status':'queued'}
    def deploy(self,profile=None,force=False,export_dir=None):
        with (self.state/'deploy.lock').open('a') as lock:
            if sys.platform == 'win32':
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                fcntl.flock(lock, fcntl.LOCK_EX)
            return self._deploy(profile,force,export_dir)
    def _deploy(self,profile=None,force=False,export_dir=None):
        x=Exporter(self.c['source_url'],self.c['uploads_dir'],self.c.get('public_origin'),self.c.get('extra_public_files',[]))
        with tempfile.TemporaryDirectory(prefix='export-',dir=self.state) as tmp:
            out=Path(tmp); manifest=x.export(out)
            if export_dir is not None:
                target=Path(export_dir)
                if target.exists(): raise DeployError('Export target must not already exist')
                shutil.copytree(out,target); return {'files':len(manifest),'export':str(target)}
            profiles=[p for p in self.c['profiles'] if profile is None or p['id']==profile]
            if not profiles: raise DeployError('No matching target profile')
            if len({p['id'] for p in profiles})!=len(profiles): raise DeployError('Duplicate target profile IDs')
            for p in profiles: validate_profile(p)
            return {p['id']:sync(p,out,manifest,self.state,force) for p in profiles}
    def watch(self):
        last=None; applied=None; stable_since=time.monotonic(); retry_at=0; requested=False; force=False
        interval=max(2,int(self.c.get('poll_seconds',5))); quiet=max(5,int(self.c.get('settle_seconds',15)))
        while not self.stop.is_set():
            try:
                with self.lock:
                    if self.trigger.is_set(): requested=True; force|=self.force; self.force=False; self.trigger.clear(); retry_at=0; stable_since=time.monotonic()
                sig=slot_snapshot(Path(self.c['uploads_dir']).resolve())
                now=time.monotonic()
                if sig!=last: last=sig; stable_since=now
                auto=self.c.get('automatic',False) and sig!=applied
                if (requested or auto) and now-stable_since>=quiet and now>=retry_at:
                    self.status={'status':'running'}; LOG.info('Deployment started')
                    result=self.deploy(force=force); self.status={'status':'success','result':result,'time':time.time()}; save_json(self.state/'status.json',self.status); LOG.info('Deployment complete: %s',result)
                    applied=sig; requested=False; force=False
            except Exception as e:
                message=str(e) if isinstance(e,DeployError) else type(e).__name__
                self.status={'status':'error','message':message,'time':time.time()}; save_json(self.state/'status.json',self.status); LOG.warning('Deployment blocked: %s',message); retry_at=time.monotonic()+60
            self.stop.wait(interval)


def serve(service,token,port):
    if len(token)<32: raise DeployError('API token must be at least 32 characters')
    class Handler(http.server.BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(15); super().setup()
        def log_message(self,*args): pass
        def reply(self,status,data):
            body=json.dumps(data).encode(); self.send_response(status); self.send_header('Content-Type','application/json'); self.send_header('Cache-Control','no-store'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body)
        def authorized(self): return hmac.compare_digest(self.headers.get('Authorization','').encode(),('Bearer '+token).encode())
        def do_GET(self):
            if not self.authorized(): return self.reply(401,{'error':'Unauthorized'})
            if self.path=='/status': return self.reply(200,service.status)
            return self.reply(404,{'error':'Not found'})
        def do_POST(self):
            if not self.authorized(): return self.reply(401,{'error':'Unauthorized'})
            if self.path!='/deploy': return self.reply(404,{'error':'Not found'})
            if self.headers.get('Content-Length','0')!='0' or self.headers.get('Transfer-Encoding'): return self.reply(400,{'error':'Empty request required'})
            service.queue(); return self.reply(202,{'status':'queued'})
    server=http.server.ThreadingHTTPServer(('0.0.0.0',port),Handler); server.daemon_threads=True
    worker=threading.Thread(target=service.watch,daemon=True); worker.start()
    try: server.serve_forever()
    finally: service.stop.set(); server.server_close()

def main():
    parser=argparse.ArgumentParser(description=__doc__); parser.add_argument('--config',default=os.getenv('DEPLOY_CONFIG','/config/deploy.json')); parser.add_argument('--state',default=os.getenv('DEPLOY_STATE','/state'))
    sub=parser.add_subparsers(dest='command',required=True); e=sub.add_parser('export'); e.add_argument('directory'); d=sub.add_parser('deploy'); d.add_argument('--profile'); d.add_argument('--force',action='store_true'); sub.add_parser('serve'); sub.add_parser('status')
    a=parser.parse_args(); logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
    c=read_json(Path(a.config)); state=Path(a.state); svc=Service(c,state)
    try:
        if a.command=='export': print(json.dumps(svc.deploy(export_dir=a.directory),indent=2))
        elif a.command=='deploy': print(json.dumps(svc.deploy(profile=a.profile,force=a.force),indent=2))
        elif a.command=='status': print(json.dumps(read_json(state/'status.json',{'status':'no daemon run yet'}),indent=2))
        else:
            token=Path(c['api_token_file']).read_text().strip() if c.get('api_token_file') else os.getenv('DEPLOY_API_TOKEN','')
            serve(svc,token,int(c.get('api_port',8787)))
    except Exception as e:
        LOG.error('%s',str(e) if isinstance(e,DeployError) else type(e).__name__); raise SystemExit(1)

if __name__=='__main__': main()
