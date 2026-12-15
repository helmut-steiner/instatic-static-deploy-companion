"""Local preview with optional transfers configured by Instatic."""
import json, os, re, secrets, time
import http.server, logging, shutil, tempfile, threading, urllib.parse
from pathlib import Path
import deploy

class Local(deploy.Service):
    def _deploy(self,profile=None,force=False,export_dir=None):
        with tempfile.TemporaryDirectory(dir=self.state) as tmp:
            stage=Path(tmp)/'new'
            exporter=deploy.Exporter(self.c['source_url'], self.c['uploads_dir'], self.c['public_origin'],
                                     self.c.get('extra_public_files',[]), self.c.get('robots_rules',deploy.DEFAULT_RULES))
            files=exporter.export(stage)
            for warning in exporter.warnings:
                logging.warning('%s',warning)
            site=self.state/'site'
            previous=self.state/'previous'
            if not site.exists() and previous.exists():
                previous.rename(site)
            if previous.exists():
                shutil.rmtree(previous)
            if site.exists():
                site.rename(previous)
            try:
                stage.rename(site)
            except Exception:
                if previous.exists(): previous.rename(site)
                raise
            result={'files':len(files),'optional':exporter.sources,'warnings':exporter.warnings}
            if self.c.get('remote_enabled'):
                # Re-read before any network transfer. Never reuse cached credentials.
                fresh=self.read_plugin()
                if not fresh.get('automatic') or not fresh.get('remote_enabled') or fresh!=self.c:
                    raise deploy.DeployError('Settings changed before transfer')
                result['transfer']=self.transfer(site,files,fresh)
            return result

    def transfer(self,site,files,c):
        if not c.get('paired') or not c.get('remote'):
            raise deploy.DeployError('Pair companion before enabling remote uploads')
        r=c['remote']
        proto=r['protocol']
        if proto not in ('ftp','ftps','sftp'): raise deploy.DeployError('Invalid protocol')
        port=r['port'] or (22 if proto=='sftp' else 21)
        if type(port) is not int or not 1<=port<=65535: raise deploy.DeployError('Invalid port')
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]*',r['host']):
            raise deploy.DeployError('Enter a server hostname without scheme or path')
        target={k:r[k] for k in ('protocol','host','username','remote_root')}
        target['port']=port
        target['id']='gui-'+deploy.digest(json.dumps(target,sort_keys=True).encode())[:24]
        target['_password']=r.get('password','')
        target.update({k:r.get(k) is True for k in ('allow_insecure_ftp','passive','delete_managed')})
        if proto!='sftp':
            return deploy.sync(target,site,files,self.state)
        with tempfile.TemporaryDirectory(dir='/tmp') as td:
            if not r.get('known_hosts','').strip(): raise deploy.DeployError('Verified SFTP host key required')
            for k,field in [('known_hosts','known_hosts'),('ssh_key','key_file')]:
                if r.get(k):
                    path=Path(td)/k
                    path.write_text(r[k].strip()+chr(10),encoding='utf-8')
                    target[field]=str(path)
            try: import paramiko
            except ImportError: raise deploy.DeployError('Rebuild deploy with the SFTP image') from None
            return deploy.sync(target,site,files,self.state)

    def read_plugin(self):
        key=(self.state/'pairing-key.txt').read_text().strip()
        if not re.fullmatch('[a-f0-9]{64}',key): raise ValueError('Pairing key invalid')
        url=self.c['source_url']+'/admin/api/cms/plugins/staticdeploy.companion/runtime/export-settings'
        request=deploy.req.Request(url,headers={'X-Companion-Key':key,'Cache-Control':'no-cache'})
        with deploy.OPENER.open(request,timeout=5) as response:
            if response.status!=200: raise ValueError('Plugin unavailable')
            data=json.loads(response.read(65536))
        options=validate_settings({k:data[k] for k in ('poll_seconds','settle_seconds','automatic','extra_public_files')})
        rules=data.get('robots_rules',deploy.DEFAULT_RULES)
        if not isinstance(rules,str) or len(rules.encode())>32768: raise ValueError('Invalid robots rules')
        options['robots_rules']=rules
        options.update(source_url=self.c['source_url'],uploads_dir=self.c['uploads_dir'],
                       public_origin=deploy.validate_origin(data['public_origin']),paired=data.get('paired') is True,
                       remote_enabled=data.get('remote_enabled') is True)
        if options['paired'] and options['automatic'] and options['remote_enabled']:
            options['remote']=data['remote']
        return options

    def watch(self):
        key=self.state/'pairing-key.txt'
        if not key.exists():
            with key.open('x') as out:
                os.chmod(key,0o600)
                out.write(secrets.token_hex(32))
        last=applied=None
        check=scan=retry=stable=0
        while not self.stop.is_set():
            now=time.monotonic()
            try:
                if now>=check:
                    check=now+10
                    try:
                        new=self.read_plugin()
                    except Exception as exc:
                        self.c.pop('remote',None)
                        self.c.update(remote_enabled=False,automatic=False)
                        code=getattr(exc,'code',None)
                        deploy.save_json(self.state/'effective-settings.json',{'source':'unavailable','error':type(exc).__name__,'http':code})
                        raise deploy.DeployError('Plugin settings unavailable. Automatic export paused.') from None
                    if new!=self.c or not (self.state/'effective-settings.json').exists():
                        self.c=new
                        safe={k:new[k] for k in ('automatic','poll_seconds','settle_seconds','extra_public_files','paired','remote_enabled','public_origin')}
                        deploy.save_json(self.state/'effective-settings.json',dict(source='plugin',**safe))
                        logging.info('Applied plugin settings. Automatic: %s, remote: %s',new['automatic'],new['remote_enabled'])
                        applied=last=None
                        scan=retry=0
                if self.c['automatic'] and now>=scan:
                    scan=now+self.c['poll_seconds']
                    sig=deploy.slot_snapshot(Path(self.c['uploads_dir']).resolve())
                    if sig!=last: last=sig; stable=now; retry=0
                if self.c['automatic'] and last is not None and last!=applied and now>=max(stable+self.c['settle_seconds'],retry):
                    current=deploy.slot_snapshot(Path(self.c['uploads_dir']).resolve())
                    if current!=last:
                        last=current; stable=now
                        continue
                    result=self.deploy()
                    applied=last
                    deploy.save_json(self.state/'status.json',dict(status='success',result=result,time=time.time()))
                    logging.info('Export complete: %s',result)
            except Exception as exc:
                msg=str(exc) if isinstance(exc,deploy.DeployError) else type(exc).__name__
                deploy.save_json(self.state/'status.json',dict(status='error',message=msg,time=time.time()))
                logging.warning('Export paused: %s',msg)
                retry=now+60
            self.stop.wait(1)


class Preview(http.server.SimpleHTTPRequestHandler):
    def list_directory(self,path):
        self.send_error(404)
    def end_headers(self):
        self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff')
        super().end_headers()
    def send_head(self):
        if self.headers.get('Host','').split(':')[0].lower() not in ('localhost','127.0.0.1'):
            return self.send_error(403)
        path=urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
        if any(part.startswith('.') for part in path.split('/')) or chr(92) in path:
            return self.send_error(404)
        target=Path(self.translate_path(self.path))
        if not target.exists() and Path(str(target)+'.html').is_file():
            self.path=urllib.parse.quote(path.rstrip('/'))+'.html'
        return super().send_head()

def validate_settings(settings):
    defaults = dict(automatic=True, poll_seconds=3, settle_seconds=6, extra_public_files=[])

    if not isinstance(settings, dict) or settings.keys() - defaults.keys():
        raise ValueError('Unknown local export setting')
    values = defaults | settings
    if type(values['automatic']) is not bool:
        raise ValueError('automatic must be true or false')
    for key, minimum in [('poll_seconds', 2), ('settle_seconds', 5)]:
        if type(values[key]) is not int or not minimum <= values[key] <= 86400:
            raise ValueError(f'{key} must be an integer from {minimum} to 86400')
    extra = values['extra_public_files']
    if not isinstance(extra, list) or any(x not in ('/robots.txt', '/sitemap.xml', '/favicon.ico') for x in extra):
        raise ValueError('Invalid extra_public_files')
    return values

def main():
    logging.basicConfig(level=logging.INFO)
    svc=Local(dict(uploads_dir='/instatic/uploads', source_url='http://instatic:3001',
                   public_origin='http://localhost:3001',automatic=False),Path('/output'))
    def handler(*args): return Preview(*args,directory=str(svc.state/'site'))
    with http.server.ThreadingHTTPServer(('0.0.0.0',8787),handler) as server:
        threading.Thread(target=svc.watch,daemon=True).start()
        server.serve_forever()

if __name__=='__main__': main()
