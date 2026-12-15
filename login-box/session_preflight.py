"""Local session-worker readiness checks; never contacts the dashboard or logs secrets."""
import ctypes
import hashlib
import json
import os
from pathlib import Path
import shutil
import ssl
import sys

from club_native_decoder import supported_build

ROOT = Path(__file__).resolve().parent


def check_setup(require_admin=True):
    from dotenv import dotenv_values
    config = {**dotenv_values(ROOT / '.env'), **os.environ}
    enabled = lambda name, default='0': config.get(name, default) == '1'
    mitm = config.get('USE_MITM', config.get('USE_MITMPROXY', '0')) == '1'
    checks = {
        'windows': sys.platform == 'win32',
        'administrator': sys.platform == 'win32' and bool(ctypes.windll.shell32.IsUserAnAdmin()),
        'api_configured': bool(config.get('API_BASE_URL') and config.get('API_KEY')),
        'mitm_enabled': mitm,
        'native_capture_enabled': enabled('NATIVE_CAPTURE_ENABLED'),
        'dashboard_proxy_enabled': enabled('USE_DASHBOARD_PROXY', '1'),
        'dashboard_proxy_required': enabled('REQUIRE_DASHBOARD_PROXY'),
        'mitmdump_installed': bool(shutil.which('mitmdump') or (ROOT / '.venv/Scripts/mitmdump.exe').is_file()),
        'launcher_installed': Path(r'C:\Program Files\ClubGG\launcher.exe').is_file(),
        'capture_helper_installed': (ROOT / 'ops/capture_club_netsh.ps1').is_file(),
    }
    try:
        install = Path(r'C:\Program Files\ClubGG')
        checks['native_decoder_build_matches'] = supported_build(install / 'GameAssembly.dll', install / 'ClubGG_Data/il2cpp_data/Metadata/global-metadata.dat')
    except OSError:
        checks['native_decoder_build_matches'] = False
    try:
        confdir = Path(config.get('MITM_CONF_DIR') or Path.home() / '.mitmproxy')
        certificate = ssl.PEM_cert_to_DER_cert((confdir / 'mitmproxy-ca-cert.pem').read_text())
        fingerprint = hashlib.sha256(certificate).digest()
        checks['mitm_signing_key_present'] = (confdir / 'mitmproxy-ca.pem').is_file()
        checks['mitm_ca_trusted'] = any(hashlib.sha256(cert).digest() == fingerprint
                                          for cert, encoding, _ in ssl.enum_certificates('ROOT') if encoding == 'x509_asn')
    except (OSError, ValueError, AttributeError):
        checks['mitm_signing_key_present'] = False
        checks['mitm_ca_trusted'] = False
    try:
        coordinates = json.loads((ROOT / 'coordinates.json').read_text(encoding='utf-8-sig'))
        checks['login_coordinates_present'] = all(key in coordinates.get('login', {}) for key in
            ('signin_button', 'login_email_next', 'login_password_next'))
        checks['join_coordinates_present'] = all(key in coordinates.get('club', {}) for key in
            ('search_club_field', 'club_id_field', 'club_id_confirm', 'ref_id_field', 'ref_id_confirm', 'search_button', 'join_club_button', 'join_final_confirm'))
    except (OSError, ValueError, TypeError):
        checks['login_coordinates_present'] = checks['join_coordinates_present'] = False
    failed = [name for name, value in checks.items() if not value and (require_admin or name != 'administrator')]
    return {'ready': not failed, 'checks': checks, 'failed_checks': failed,
            'network_proxy_route_tested': False, 'dashboard_trigger_tested': False}
