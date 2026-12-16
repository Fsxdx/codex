"""Exercise an open pipe that stops carrying traffic, then reconnect."""

import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


class Recovery(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "Linux relay")
    def test_silent_pipe_recovery(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "link.py"
            p.write_text(
                Path(__file__)
                .with_name("link.py")
                .read_text()
                .replace("STALE_SECONDS = 75", "STALE_SECONDS = 1")
            )
            addr = p.parent / "routing.sock"

            def launch():
                return subprocess.Popen(
                    [sys.executable, "-I", "-B", p], stdin=subprocess.PIPE
                )

            with launch() as first:
                for i in range(6):
                    first.stdin.write(b'["keepalive",null]\n')
                    first.stdin.flush()
                    time.sleep(0.28)
                assert addr.exists()
                assert first.wait(timeout=3) == 0 and not addr.exists()
            with launch() as second:
                time.sleep(0.4)
                assert addr.exists()
                second.stdin.close()
                assert second.wait(timeout=3) == 0
            print("PASS silent pipe releases lock and reconnects")


if __name__ == "__main__":
    unittest.main()
