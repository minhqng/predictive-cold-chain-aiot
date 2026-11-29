import pathlib
import subprocess
import tempfile
import unittest

from test_cg_tec_state_machine import find_gcc, find_vcvars

TESTS = pathlib.Path(__file__).resolve().parent
MAIN = TESTS.parent.parent / "main"
STUBS = TESTS / "uart-stubs"


class UartDiagnosticTests(unittest.TestCase):
    def _compile_and_run(self, harness, sources, define=False):
        with tempfile.TemporaryDirectory(prefix="cg-uart-") as td:
            work = pathlib.Path(td)
            exe = work / "harness.exe"
            vcvars = find_vcvars()
            if vcvars:
                flag = "/DDIAGNOSTIC" if define else ""
                batch = work / "compile.bat"
                batch.write_text("\n".join([
                    "@echo off", f'call "{vcvars}" >nul', f'cd /d "{work}"',
                    f'cl /nologo /std:c11 /W4 /WX {flag} /I"{STUBS}" /I"{MAIN}" '
                    + " ".join(f'"{path}"' for path in [harness, *sources])
                    + f' /Fe:"{exe}"',
                    "exit /b %ERRORLEVEL%",
                ]), encoding="utf-8")
                command = ["cmd", "/c", str(batch)]
            else:
                compiler = find_gcc()
                self.assertIsNotNone(compiler, "Host C compiler required")
                command = [compiler, "-std=c11", "-Wall", "-Wextra", "-Werror",
                           "-I", str(STUBS), "-I", str(MAIN)]
                if define:
                    command.append("-DDIAGNOSTIC")
                command += [str(path) for path in [harness, *sources]]
                command += ["-o", str(exe)]
            built = subprocess.run(command, capture_output=True, text=True, timeout=120)
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
            result = subprocess.run([str(exe)], capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return result.stdout

    def test_power_transaction_diagnostics_preserve_parser_outcomes(self):
        output = self._compile_and_run(
            TESTS / "power-transaction-harness.c",
            [MAIN / "cg_pzem.c", MAIN / "cg_crc16.c"], define=True)
        self.assertIn("PASS: 11 transaction cases", output)

    def test_uart_event_queue_and_single_driver_error_count(self):
        output = self._compile_and_run(TESTS / "uart-event-harness.c", [])
        self.assertIn("single driver-error count", output)


if __name__ == "__main__":
    unittest.main()
