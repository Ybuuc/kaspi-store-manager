"""Refresh hashes from PyPI for already pinned, reviewed dependency versions."""
import gzip
import json
import urllib.request
from pathlib import Path


def refresh(path):
    lines = []
    for raw in path.read_text(encoding='utf-8').splitlines():
        if not raw or raw.startswith('#'):
            continue
        requirement = raw.split(' \\')[0].strip()
        if requirement.startswith('--hash'):
            continue
        pin = requirement.split(';')[0].strip()
        name, version = pin.split('==')
        request = urllib.request.Request(f'https://pypi.org/pypi/{name}/{version}/json', headers={'Accept-Encoding': 'gzip'})
        with urllib.request.urlopen(request, timeout=120) as response:
            data = response.read()
            if response.headers.get('Content-Encoding') == 'gzip':
                data = gzip.decompress(data)
            metadata = json.loads(data)
        hashes = sorted({file['digests']['sha256'] for file in metadata['urls'] if not file['yanked']})
        if not hashes:
            raise ValueError(f'No distributions for {pin}')
        lines.append(requirement + ' \\\n' + ' \\\n'.join('    --hash=sha256:' + digest for digest in hashes))
        print(pin, metadata['info']['requires_python'], len(hashes), flush=True)
    path.write_text('# Pinned versions with published PyPI SHA-256 hashes.\n'+'\n'.join(lines)+'\n',encoding='utf-8')


if __name__ == '__main__':
    root = Path(__file__).resolve().parents[1]
    for name in ('requirements.lock','requirements-ci.lock'):
        refresh(root/name)
