import os
import sys
import time

import pytest

from claude_codex_failover import Failover, ProviderError


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")
def test_timeout_stops_wrapper_descendant(tmp_path):
    marker = tmp_path / "survived"
    child = f"import time; from pathlib import Path; time.sleep(1.2); Path({str(marker)!r}).touch()"
    wrapper = (
        "import subprocess,sys,time;"
        f"subprocess.Popen([sys.executable, '-c', {child!r}], stdout=subprocess.DEVNULL,"
        " stderr=subprocess.DEVNULL);time.sleep(30)"
    )
    client = Failover((sys.executable, "-c", wrapper), [], tmp_path, timeout=0.7)
    with pytest.raises(ProviderError, match="codex: timeout"):
        client.answer("", {})
    time.sleep(1.3)
    assert not marker.exists(), "child outlived its timed-out wrapper"
