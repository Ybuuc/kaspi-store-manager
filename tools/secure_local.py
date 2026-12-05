"""Private TLS server for the existing installation; no firewall or startup changes."""
import argparse
from datetime import datetime, timedelta, timezone
import ipaddress
import os
from pathlib import Path
import ssl
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def certificates(directory, host):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID, ExtendedKeyUsageOID
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    ca_file, cert_file, key_file = [directory/name for name in ('local-ca.crt', 'server.crt', 'server.key')]
    identity = x509.DNSName(host) if host == 'localhost' else x509.IPAddress(ipaddress.ip_address(host))
    if cert_file.exists() or key_file.exists() or ca_file.exists():
        if not all(p.is_file() for p in (ca_file, cert_file, key_file)):
            raise ValueError('Неполный комплект TLS. Используйте отдельную папку --tls-dir; существующие файлы не заменяются.')
        cert = x509.load_pem_x509_certificate(cert_file.read_bytes())
        if identity not in cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value:
            raise ValueError('Сертификат выпущен для другого адреса. Укажите отдельную папку --tls-dir.')
        if cert.not_valid_after_utc <= datetime.now(timezone.utc):
            raise ValueError('Сертификат истёк. Укажите новую папку --tls-dir.')
        return ca_file, cert_file, key_file
    now = datetime.now(timezone.utc)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'Kaspi Store local CA')])
    ca = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(ca_key.public_key())
          .serial_number(x509.random_serial_number()).not_valid_before(now-timedelta(minutes=5))
          .not_valid_after(now+timedelta(days=365)).add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
          .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
          .sign(ca_key, hashes.SHA256()))
    server_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    leaf = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)]))
            .issuer_name(name).public_key(server_key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now-timedelta(minutes=5)).not_valid_after(now+timedelta(days=90))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName([identity]), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(ca_key, hashes.SHA256()))
    # Exclusive creation: never silently replace an operator's certificate/key.
    for path, data in ((ca_file, ca.public_bytes(serialization.Encoding.PEM)),
                       (cert_file, leaf.public_bytes(serialization.Encoding.PEM)),
                       (key_file, server_key.private_bytes(serialization.Encoding.PEM,
                        serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))):
        with path.open('xb') as stream:
            stream.write(data)
    # CA private key is not persisted. Only its public certificate is installed on devices.
    return ca_file, cert_file, key_file


def private_host(host):
    if host == 'localhost':
        return host
    addr = ipaddress.ip_address(host)
    allowed = addr.is_loopback or any(addr in ipaddress.ip_network(net) for net in
              ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '100.64.0.0/10') if addr.version == 4)
    if not allowed:
        raise ValueError('Укажите localhost, loopback или конкретный частный IPv4-адрес. Публичный адрес и 0.0.0.0 запрещены.')
    return host


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default='127.0.0.1', type=private_host)
    parser.add_argument('--port', default=5443, type=int)
    parser.add_argument('--tls-dir', type=Path, default=Path(__file__).resolve().parents[1]/'.runtime/private-tls')
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error('port must be between 1024 and 65535')
    ca, cert, key = certificates(args.tls_dir, args.host)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    os.environ['KSM_HTTPS'] = '1'
    from app import create_app
    from kaspibot.services.automatic_sync import start, stop
    from werkzeug.serving import make_server, WSGIRequestHandler
    class QuietHandler(WSGIRequestHandler):
        def log_request(self, code='-', size='-'):
            pass  # no search terms, customer IDs or query strings in console logs
    app = create_app()
    with make_server(args.host, args.port, app, threaded=True, ssl_context=context, request_handler=QuietHandler) as server:
        handle = start(app)
        print(f'https://{args.host}:{args.port}/management/login', flush=True)
        print(f'Trust only the public CA certificate on your own device: {ca}', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            if handle:
                stop(app)


if __name__ == '__main__':
    main()
