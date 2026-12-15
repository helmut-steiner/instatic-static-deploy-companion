"""Connection tests must authenticate and inspect the target without deploying."""
import io
import json
import socketserver
import ssl
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import deploy
import local_preview


class ReadOnlyFTP(socketserver.StreamRequestHandler):
    def handle(self):
        def reply(message):
            self.wfile.write((message + '\r\n').encode())

        self.request.settimeout(4)
        reply('220 Local test')
        for line in self.rfile:
            command, _, value = line.decode().rstrip('\r\n').partition(' ')
            self.server.commands.append(command)
            if command == 'USER':
                reply('331 Password required')
            elif command == 'PASS':
                reply('230 OK' if value == 'fixture' else '530 Authentication denied')
            elif command == 'CWD':
                reply('250 OK' if value == '/html/site' else '550 Directory unavailable')
            elif command == 'QUIT':
                reply('221 Bye')
                return
            else:
                reply('500 Unexpected command')


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        self.remote = dict(protocol='ftp', host='127.0.0.1', port=0, username='tester',
                           password='fixture', remote_root='/html/site', passive=True,
                           allow_insecure_ftp=True, known_hosts='', ssh_key='')
        for owner, method in ((deploy, 'sync'), (local_preview.Local, 'deploy'),
                              (local_preview.Local, 'transfer'), (deploy.Exporter, 'export')):
            guard = patch.object(owner, method, side_effect=AssertionError(method))
            self.addCleanup(guard.start().assert_not_called)
            self.addCleanup(guard.stop)

    def check_ftp(self, expected, **options):
        with socketserver.TCPServer(('127.0.0.1', 0), ReadOnlyFTP) as server:
            server.commands = []
            worker = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
            worker.start()
            try:
                profile = dict(self.remote, port=server.server_address[1], **options)
                self.assertEqual(local_preview.check_connection(profile), expected)
            finally:
                server.shutdown()
                worker.join(timeout=5)
            return server.commands

    def test_ftp_only_authenticates_and_checks_directory(self):
        self.assertEqual(self.check_ftp('ok'), ['USER', 'PASS', 'CWD', 'QUIT'])

    def test_ftp_denied_login_does_not_attempt_directory(self):
        commands = self.check_ftp('auth', password='wrong')
        self.assertIn(commands, (['USER', 'PASS'], ['USER', 'PASS', 'QUIT']))

    def test_ftp_missing_directory_is_never_created(self):
        self.assertEqual(self.check_ftp('directory', remote_root='/missing'),
                         ['USER', 'PASS', 'CWD', 'QUIT'])

    def test_invalid_profiles_do_not_connect(self):
        with patch.object(deploy.ftplib, 'FTP') as ftp, patch.object(deploy.ftplib, 'FTP_TLS') as tls:
            for changes, expected in [
                ({'allow_insecure_ftp': False}, 'insecure'),
                ({'port': 65536}, 'invalid'),
                ({'host': ''}, 'invalid'),
                ({'remote_root': '/../bad'}, 'invalid'),
                ({'protocol': 'http'}, 'invalid'),
            ]:
                with self.subTest(changes=changes):
                    self.assertEqual(local_preview.check_connection(self.remote | changes), expected)
            ftp.assert_not_called()
            tls.assert_not_called()

    def test_explicit_ftps_verifies_certificate_and_protects_data(self):
        with patch.object(deploy.ftplib, 'FTP_TLS') as tls:
            self.assertEqual(local_preview.check_connection(dict(self.remote, protocol='ftps')), 'ok')
            context = tls.call_args.kwargs['context']
            self.assertTrue(context.check_hostname)
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            self.assertEqual(tls.return_value.method_calls, [
                call.connect('127.0.0.1', 21), call.login('tester', 'fixture'),
                call.prot_p(), call.set_pasv(True), call.cwd('/html/site'), call.quit(),
            ])

    def test_tls_failure_does_not_downgrade(self):
        with patch.object(deploy.ftplib, 'FTP_TLS') as tls, patch.object(deploy.ftplib, 'FTP') as plain:
            tls.return_value.login.side_effect = ssl.SSLCertVerificationError('untrusted')
            self.assertEqual(local_preview.check_connection(dict(self.remote, protocol='ftps')), 'tls')
            plain.assert_not_called()
            tls.return_value.cwd.assert_not_called()

    def test_sftp_requires_known_host_key(self):
        with patch.dict(sys.modules, {'paramiko': Mock()}), patch.object(deploy, 'SFTPRemote') as remote:
            self.assertEqual(local_preview.check_connection(dict(self.remote, protocol='sftp')), 'host_key')
            remote.assert_not_called()

    def test_sftp_verifies_each_directory_and_closes(self):
        profile = dict(self.remote, protocol='sftp', known_hosts='127.0.0.1 ssh-ed25519 fixture')
        paramiko = Mock()
        ssh = paramiko.SSHClient.return_value
        sftp = ssh.open_sftp.return_value
        sftp.lstat.return_value = SimpleNamespace(st_mode=stat.S_IFDIR)
        with patch.dict(sys.modules, {'paramiko': paramiko}):
            self.assertEqual(local_preview.check_connection(profile), 'ok')
        ssh.load_host_keys.assert_called_once()
        ssh.set_missing_host_key_policy.assert_called_once_with(paramiko.RejectPolicy.return_value)
        self.assertEqual(ssh.connect.call_args.kwargs['port'], 22)
        self.assertEqual(sftp.method_calls, [
            call.get_channel(), call.lstat('/html'), call.lstat('/html/site'),
            call.chdir('/html/site'), call.close(),
        ])
        ssh.close.assert_called_once()

    def test_sftp_missing_dependency_reports_setup_issue(self):
        profile = dict(self.remote, protocol='sftp', known_hosts='127.0.0.1 ssh-ed25519 fixture')
        with patch.dict(sys.modules, {'paramiko': None}):
            self.assertEqual(local_preview.check_connection(profile), 'sftp_missing')

    def test_test_job_is_not_a_settings_change_or_transfer(self):
        settings = dict(automatic=True, remote_enabled=False, paired=True, poll_seconds=3,
                        settle_seconds=6, extra_public_files=[], public_origin='http://localhost:3001')
        job = dict(id='sample-id', target=self.remote)
        requests = []

        def fake_cms(request, timeout):
            requests.append(request)
            data = settings if len(requests) == 1 else dict(settings, test_job=job)
            response = io.BytesIO(json.dumps(data).encode())
            response.status = 200
            return response

        with tempfile.TemporaryDirectory() as td, patch.object(deploy.OPENER, 'open', fake_cms), \
                patch.object(local_preview, 'check_connection', return_value='ok') as check:
            path = Path(td)
            (path/'pairing-key.txt').write_text('a' * 64)
            service = local_preview.Local(dict(source_url='http://instatic:3001', uploads_dir=td), path)
            before = service.read_plugin()
            self.assertEqual(service.read_plugin(accept_check=True), before)
            service._check_thread.join(timeout=3)
            self.assertFalse(service.trigger.is_set())
            self.assertEqual(list(path.iterdir()), [path/'pairing-key.txt'])
            check.assert_called_once_with(self.remote)
            self.assertEqual(len(requests), 3)
            self.assertTrue(requests[-1].full_url.endswith('/test-result'))
            self.assertEqual(json.loads(requests[-1].data), {'id': job['id'], 'code': 'ok'})


if __name__ == '__main__':
    unittest.main()
