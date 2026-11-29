import pathlib,subprocess,tempfile,unittest
from test_cg_tec_state_machine import find_vcvars,find_gcc
TESTS=pathlib.Path(__file__).resolve().parent
MAIN=TESTS.parent.parent/'main'

class ProbeRetryTests(unittest.TestCase):
    def test_retry_limits_logs_and_failed_sample_quality(self):
        with tempfile.TemporaryDirectory(prefix='cg-ds-retry-') as td:
            work=pathlib.Path(td);exe=work/'test.exe'
            sources=[TESTS/'cg_ds18b20_retry_harness.c',MAIN/'cg_ds18b20.c',MAIN/'cg_rom_map.c']
            vcvars=find_vcvars()
            if vcvars:
                batch=work/'compile.bat'
                batch.write_text('\n'.join(['@echo off',f'call "{vcvars}" >nul',f'cd /d "{work}"',
                    'cl /nologo /std:c11 /W4 /WX '+f'/FI"{TESTS / "bme-recovery-stubs/host-compat.h"}" /I"{MAIN}" '+
                    ' '.join(f'"{p}"' for p in sources)+f' /Fe:"{exe}"','exit /b %ERRORLEVEL%']),encoding='utf-8')
                cmd=['cmd','/c',str(batch)]
            else:
                cc=find_gcc();self.assertIsNotNone(cc,'Host compiler required')
                cmd=[cc,'-std=c11','-Wall','-Wextra','-Werror','-I',str(MAIN),*map(str,sources),'-o',str(exe)]
            r=subprocess.run(cmd,capture_output=True,text=True,timeout=120)
            self.assertEqual(r.returncode,0,r.stdout+r.stderr)
            r=subprocess.run([str(exe)],capture_output=True,text=True,timeout=10)
            self.assertEqual(r.returncode,0,r.stdout+r.stderr)
            self.assertIn('15 SCENARIOS PASS',r.stdout)

if __name__=='__main__':unittest.main()
