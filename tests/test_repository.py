import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


class RepositoryTests(unittest.TestCase):
    def test_d14_coverage_threshold_and_functional_tests_without_timing_gates(self):
        config=(ROOT/'pyproject.toml').read_text(encoding='utf-8')
        self.assertIn('[tool.coverage.report]',config)
        self.assertRegex(config,r'fail_under\s*=\s*70')
        tests=(ROOT/'tests/test_app.py').read_text(encoding='utf-8')
        self.assertNotRegex(tests,r'assertLess\(elapsed,')

    def test_d15_ci_has_one_test_matrix_one_trivy_and_pinned_actions(self):
        workflows=ROOT/'.github/workflows'
        self.assertFalse((workflows/'tests.yml').exists())
        ci=yaml.safe_load((workflows/'ci.yml').read_text(encoding='utf-8'))
        self.assertEqual(set(ci['jobs']['test']['strategy']['matrix']['python']),{'3.10','3.11','3.12','3.13'})
        trivy=0
        for path in workflows.glob('*.yml'):
            data=yaml.safe_load(path.read_text(encoding='utf-8'))
            self.assertNotIn('security-events',data.get('permissions',{}))
            for job in data['jobs'].values():
                self.assertIn('timeout-minutes',job)
                for step in job.get('steps',[]):
                    if 'uses' in step:
                        self.assertRegex(step['uses'],r'@[0-9a-f]{40}$')
                    trivy+=step.get('run','').count('aquasec/trivy:')
        self.assertEqual(trivy,1)
        self.assertTrue((ROOT/'.github/dependabot.yml').is_file())
        self.assertIn('--require-hashes',str(ci))
        for name in ('requirements.lock','requirements-ci.lock'):
            text=(ROOT/name).read_text(encoding='utf-8')
            self.assertRegex(text,r'--hash=sha256:[0-9a-f]{64}')
            self.assertNotIn('coverage==7.18.0',text)

    def test_d16_source_zip_can_rebuild_without_git_and_contains_no_database(self):
        with tempfile.TemporaryDirectory() as directory:
            target=Path(directory)
            for name in ('app.py','migrations.py','requirements.txt','requirements.lock','README.md','SECURITY.md','Dockerfile','tools','templates','static','docs'):
                source=ROOT/name
                if not source.exists():
                    continue
                if source.is_dir():
                    shutil.copytree(source,target/name)
                else:
                    shutil.copy(source,target/name)
            env=os.environ.copy()
            env['PATH']=''  # Deliberately no Git command available.
            result=subprocess.run([sys.executable,str(target/'tools/build_release.py')],env=env,capture_output=True,text=True,check=False)
            self.assertEqual(result.returncode,0,result.stderr)
            archive=next((target/'dist').glob('*.zip'))
            with zipfile.ZipFile(archive) as bundle:
                names=bundle.namelist()
                self.assertIn('migrations.py',names)
                self.assertIn('tools/build_release.py',names)
                self.assertFalse(any(re.search(r'(\.sqlite3|(^|/)\.env$)',name) for name in names))
                bundle.extractall(target/'unpacked')
            rebuilt=subprocess.run([sys.executable,str(target/'unpacked/tools/build_release.py')],env=env,capture_output=True,text=True,check=False)
            self.assertEqual(rebuilt.returncode,0,rebuilt.stderr)
