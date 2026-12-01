"""Build a portable source distribution without database, credentials or dev files."""
import hashlib
import json
import re
import subprocess
import zipfile
from pathlib import Path


def build():
    root = Path(__file__).resolve().parents[1]
    output = root / "dist"
    output.mkdir(exist_ok=True)
    sha = None
    if (root / '.git').exists():
        try:
            sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True,
                                          stderr=subprocess.DEVNULL).strip()
        except (OSError, subprocess.CalledProcessError):
            pass
    elif (root / 'manifest.json').is_file():
        previous = json.loads((root / 'manifest.json').read_text(encoding='utf-8'))
        candidate = previous.get('commit')
        if isinstance(candidate, str) and re.fullmatch('[0-9a-f]{40}', candidate):
            sha = candidate
    files = [root / name for name in ("app.py", "migrations.py", "requirements.txt", "requirements.lock", "README.md",
                                      "SECURITY.md", "Dockerfile", "tools/build_release.py", "docs/kaspi-integration.md")]
    if (root / 'LICENSE').is_file():
        files.append(root / 'LICENSE')
    files += sorted((root / "templates").glob("*.html"))
    files += sorted((root / "static").glob("*.css"))
    manifest = {"commit": sha, "files": {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in files
    }}
    content_id = hashlib.sha256(json.dumps(manifest['files'], sort_keys=True).encode()).hexdigest()
    manifest['content_id'] = content_id
    archive = output / f"kaspi-store-manager-{content_id[:12]}.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
        for p in files:
            bundle.write(p, p.relative_to(root).as_posix())
        bundle.writestr("manifest.json", json.dumps(manifest, indent=2))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.with_suffix(".zip.sha256").write_text(f"{digest}  {archive.name}\n", encoding="utf-8")
    print(archive)


if __name__ == "__main__":
    build()
