"""Prepare private PC01 credentials and commissioned settings; never open hardware."""
import argparse
import datetime
import ipaddress
import json
from pathlib import Path
import secrets
import socket
from cryptography import x509
from cryptography.hazmat.primitives import hashes,serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

def main():
    p=argparse.ArgumentParser();p.add_argument('--root',type=Path,required=True);p.add_argument('--ip',required=True)
    p.add_argument('--nomarski', required=True)
    p.add_argument('--mach-zehnder', required=True)
    a=p.parse_args()
    if a.nomarski == a.mach_zehnder:
        p.error('The commissioned camera roles must use different IDs.')
    root=a.root.resolve();private=root/'control-private';private.mkdir(exist_ok=True)
    profile=dict(monitor_config=str(root/'deploy_pc01/monitor_config.json'),
        channels_config=str(root/'validation/pc01_control/original_settings.json'),
        camera_roles=dict(nomarski=a.nomarski,mach_zehnder=a.mach_zehnder),
        operator_url=f'https://{a.ip}:8766')
    (private/'control.json').write_text(json.dumps(profile,indent=2),encoding='utf-8')
    keyfile=private/'operator.key'
    if not keyfile.exists():keyfile.write_text(secrets.token_urlsafe(40),encoding='utf-8')
    certfile=private/'server.pem';pemkey=private/'server-key.pem'
    if not certfile.exists() and not pemkey.exists():
        key=rsa.generate_private_key(public_exponent=65537,key_size=3072)
        name=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,'Mothership PC01 control')])
        now=datetime.datetime.now(datetime.timezone.utc)
        cert=(x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now-datetime.timedelta(minutes=5))
            .not_valid_after(now+datetime.timedelta(days=365))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(socket.gethostname()),x509.DNSName('localhost'),
                x509.IPAddress(ipaddress.ip_address(a.ip)),x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]),critical=False)
            .add_extension(x509.BasicConstraints(ca=False,path_length=None),critical=True)
            .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]),critical=False)
            .sign(key,hashes.SHA256()))
        pemkey.write_bytes(key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
        certfile.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        (private/'server.cer').write_bytes(cert.public_bytes(serialization.Encoding.DER))
    if not certfile.exists() or not pemkey.exists():raise RuntimeError('Incomplete certificate files')
    cert=x509.load_pem_x509_certificate(certfile.read_bytes())
    from epics_server.hardware import HardwareProfile
    profile=HardwareProfile(private/'control.json')
    print(json.dumps(dict(prepared=True,certificate_sha256=cert.fingerprint(hashes.SHA256()).hex(),
        outputs_started=False,limits=[dict(channel=c.index,flow_max=c.flow_max,trip=c.high_pressure_limit) for c in profile.configs[:2]])))

if __name__=='__main__':main()
