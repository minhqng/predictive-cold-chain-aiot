"""Exercise real BME transport lifecycle with offline IDF fault injection."""
import pathlib
import subprocess
import tempfile
import unittest
from test_cg_tec_state_machine import find_vcvars, find_gcc

TESTS = pathlib.Path(__file__).resolve().parent
MAIN = TESTS.parent.parent / 'main'
STUBS = TESTS / 'bme-recovery-stubs'


class BmeRecoveryTests(unittest.TestCase):
    def test_transport_failure_and_recovery(self):
        with tempfile.TemporaryDirectory(prefix='bme-recovery-') as td:
            work = pathlib.Path(td)
            exe = work / 'harness.exe'
            source = TESTS / 'cg_bme280_recovery_harness.c'
            vcvars = find_vcvars()
            if vcvars:
                batch = work / 'compile.bat'
                batch.write_text('\n'.join([
                    '@echo off', f'call "{vcvars}" >nul', f'cd /d "{work}"',
                    f'cl /nologo /std:c11 /W4 /WX /FI"{STUBS / "host-compat.h"}" '
                    f'/I"{STUBS}" /I"{MAIN}" "{source}" "{MAIN / "cg_bme280.c"}" /Fe:"{exe}"',
                    'exit /b %ERRORLEVEL%']), encoding='utf-8')
                cmd = ['cmd', '/c', str(batch)]
            else:
                cc = find_gcc()
                self.assertIsNotNone(cc, 'A host C compiler is required for this release gate')
                cmd = [cc, '-std=c11', '-Wall', '-Wextra', '-Werror', '-I', str(STUBS),
                       '-I', str(MAIN), str(source), str(MAIN / 'cg_bme280.c'), '-o', str(exe)]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            r = subprocess.run([str(exe)], capture_output=True, text=True, timeout=10)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn('BME RECOVERY: ALL SCENARIOS PASS', r.stdout)


if __name__ == '__main__': unittest.main()
