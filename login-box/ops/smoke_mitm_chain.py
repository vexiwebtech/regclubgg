"""Loopback-only HTTPS/MITM/authenticated-upstream smoke test; no account actions."""
import base64
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import select
import socket
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from dotenv import dotenv_values
import requests

ROOT = Path(__file__).resolve().parents[1]
HOST = 'signin01.plservice01.com'
TOKEN = 'LOCAL_TEST_TOKEN_NEVER_PUBLISH'
AUTH = 'Basic ' + base64.b64encode(b'smoke-user:smoke-password').decode()


def run():
    config = {**dotenv_values(ROOT / '.env'), **os.environ}
    confdir = Path(config.get('MITM_CONF_DIR') or Path.home() / '.mitmproxy')
    checks = {'client_tls_verified': False, 'upstream_authenticated': False,
              'authentication_evidence_written': False, 'evidence_session_matches': False,
              'secrets_redacted': False}
    with tempfile.TemporaryDirectory(prefix='clubgg-loopback-') as directory:
        directory = Path(directory)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, HOST)])
        now = datetime.now(timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(hours=1))
                .add_extension(x509.SubjectAlternativeName([x509.DNSName(HOST)]), critical=False)
                .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
                .sign(key, hashes.SHA256()))
        certificate = directory / 'server.pem'
        certificate.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        private_key = directory / 'server-key.pem'
        private_key.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                  serialization.NoEncryption()))

        class Target(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get('Content-Length', 0)))
                body = json.dumps({'accessToken': TOKEN}).encode()
                self.send_response(201)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        target = ThreadingHTTPServer(('127.0.0.1', 0), Target)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(certificate, private_key)
        target.socket = tls.wrap_socket(target.socket, server_side=True)

        class Upstream(socketserver.StreamRequestHandler):
            def handle(self):
                first = self.rfile.readline(16384).decode('ascii', errors='replace').strip()
                headers = {}
                while True:
                    line = self.rfile.readline(16384)
                    if line in (b'\r\n', b'\n', b''):
                        break
                    name, _, value = line.decode('ascii', errors='replace').partition(':')
                    headers[name.lower()] = value.strip()
                if headers.get('proxy-authorization') != AUTH or first != f'CONNECT {HOST}:443 HTTP/1.1':
                    self.wfile.write(b'HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\n\r\n')
                    return
                checks['upstream_authenticated'] = True
                with socket.create_connection(target.server_address, timeout=5) as remote:
                    self.wfile.write(b'HTTP/1.1 200 Connection Established\r\n\r\n')
                    self.wfile.flush()
                    while True:
                        ready, _, _ = select.select([self.connection, remote], [], [], 10)
                        if not ready:
                            return
                        for incoming in ready:
                            data = incoming.recv(65536)
                            if not data:
                                return
                            (remote if incoming is self.connection else self.connection).sendall(data)

        class ProxyServer(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        upstream = ProxyServer(('127.0.0.1', 0), Upstream)
        for server in (target, upstream):
            threading.Thread(target=server.serve_forever, daemon=True).start()
        with socket.socket() as reservation:
            reservation.bind(('127.0.0.1', 0))
            port = reservation.getsockname()[1]
        session_id = 'smoke-' + uuid.uuid4().hex
        results = directory / 'results.json'
        env = {**os.environ, 'MITM_SESSION_ID': session_id, 'MITM_UPSTREAM_AUTH': 'smoke-user:smoke-password',
               'MITM_RESULT_PATH': str(results), 'MITM_CAPTURE_HOSTS': HOST}
        # Prevent configured discovery/rules from changing this isolated test.
        env.pop('MITM_DISCOVERY_PATH', None)
        env.pop('MITM_RULES_PATH', None)
        command = [str(ROOT / '.venv/Scripts/mitmdump.exe'), '--listen-host', '127.0.0.1',
                   '--listen-port', str(port), '--mode', f'upstream:http://127.0.0.1:{upstream.server_address[1]}',
                   '-s', str(ROOT / 'registration_flow/mitm_result_addon.py'),
                   '--set', f'confdir={confdir}', '--set', f'ssl_verify_upstream_trusted_ca={certificate}']
        process = None
        try:
            with (directory / 'mitm.log').open('w') as log:
                process = subprocess.Popen(command, env=env, stdout=log, stderr=log,
                                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                deadline = time.monotonic() + 45
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        raise RuntimeError('MITM exited during startup')
                    try:
                        with socket.create_connection(('127.0.0.1', port), timeout=0.2):
                            break
                    except OSError:
                        time.sleep(0.1)
                else:
                    raise RuntimeError('MITM startup timed out')
                client = requests.Session()
                client.trust_env = False
                response = client.post(f'https://{HOST}/v1/onepass/auth/login', json={},
                                       proxies={'https': f'http://127.0.0.1:{port}'},
                                       verify=str(confdir / 'mitmproxy-ca-cert.pem'), timeout=15)
                checks['client_tls_verified'] = response.status_code == 201
                saved = results.read_text()
                record = json.loads(saved)['records'][-1]
                checks['authentication_evidence_written'] = record['payload'].get('authenticated') is True
                checks['evidence_session_matches'] = record['session_id'] == session_id
                checks['secrets_redacted'] = TOKEN not in saved and 'smoke-password' not in saved
        finally:
            if process is not None and process.poll() is None:
                process.terminate()
                process.wait(timeout=10)
            for server in (upstream, target):
                server.shutdown()
                server.server_close()
    return {'passed': all(checks.values()), 'checks': checks, 'external_network_used': False,
            'system_proxy_changed': False, 'real_dashboard_proxy_tested': False}


if __name__ == '__main__':
    try:
        report = run()
    except Exception as exc:
        report = {'passed': False, 'error_type': type(exc).__name__}
    print(json.dumps(report, indent=2))
    sys.exit(0 if report['passed'] else 1)
