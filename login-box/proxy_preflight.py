"""Check an upstream CONNECT tunnel without sending ClubGG account data."""
import base64
import socket
import ssl


def check_proxy(config, timeout=8):
    if not config or config.get('scheme') not in ('http', 'https'):
        return {'success': False, 'error': 'Login requires an HTTP or HTTPS CONNECT proxy; SOCKS is unsupported'}
    try:
        with socket.create_connection((config['host'], config['port']), timeout=timeout) as connection:
            if config['scheme'] == 'https':
                connection = ssl.create_default_context().wrap_socket(connection, server_hostname=config['host'])
            with connection:
                headers = ['CONNECT signin01.plservice01.com:443 HTTP/1.1',
                           'Host: signin01.plservice01.com:443']
                if config.get('username'):
                    credentials = f"{config['username']}:{config.get('password') or ''}".encode()
                    headers.append('Proxy-Authorization: Basic ' + base64.b64encode(credentials).decode('ascii'))
                connection.sendall(('\r\n'.join(headers) + '\r\n\r\n').encode('ascii'))
                response = b''
                while b'\r\n' not in response and len(response) < 4096:
                    chunk = connection.recv(1024)
                    if not chunk:
                        break
                    response += chunk
                parts = response.split(b'\r\n', 1)[0].split()
                if len(parts) < 2 or not parts[0].startswith(b'HTTP/'):
                    return {'success': False, 'error': 'Selected proxy did not answer as HTTP CONNECT; check its protocol and port'}
                if parts[1] == b'200':
                    return {'success': True}
                if parts[1] == b'407':
                    return {'success': False, 'error': 'Selected proxy rejected its saved credentials (HTTP 407)'}
                return {'success': False, 'error': 'Selected proxy refused the ClubGG authentication tunnel'}
    except (OSError, ValueError, UnicodeError):
        return {'success': False, 'error': 'Selected proxy connection failed; check endpoint, protocol, credentials and reachability'}
