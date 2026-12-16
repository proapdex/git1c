import sys

import pytest

from git1c import proc


def test_secret_is_masked_in_output_and_error():
    with pytest.raises(proc.CommandError) as e:
        proc.run(
            [sys.executable, "-c", "import sys; print(sys.argv[1]); sys.exit(3)", "s3cret"],
            secrets=["s3cret"],
        )
    assert "s3cret" not in str(e.value)
    assert "***" in str(e.value)
    assert "s3cret" not in e.value.result.output


def test_timeout_kills_process():
    with pytest.raises(proc.CommandError, match="тайм-аут"):
        proc.run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=1)


def test_input_and_env():
    res = proc.run(
        [sys.executable, "-c", "import os, sys; print(os.environ['X_TEST'] + sys.stdin.read())"],
        env={"X_TEST": "a"},
        input_text="b",
    )
    assert res.stdout.strip() == "ab"


def test_read_text_auto(tmp_path):
    p = tmp_path / "f.txt"
    p.write_bytes("﻿привет".encode())
    assert proc.read_text_auto(p) == "привет"
    p.write_bytes("привет".encode("cp1251"))
    assert proc.read_text_auto(p) == "привет"


linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="память читается из /proc")


@linux_only
def test_stalled_process_is_stopped_early():
    """Не пишет файлы и не меняет память (как конфигуратор в окне пароля) — остановка до тайм-аута."""
    stall = proc.Stall(1, poll=0.1)
    with pytest.raises(proc.StalledError, match="нет признаков работы") as e:
        proc.run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=20, stall=stall)
    assert e.value.result is not None and e.value.result.returncode == -1


@linux_only
def test_writing_log_is_not_stalled(tmp_path):
    """Память не меняется, но пишется лог — работает."""
    log = tmp_path / "out.log"
    script = (
        "import sys, time\nfor i in range(12):\n    open(sys.argv[1], 'a').write('x'); time.sleep(0.25)\n"
    )
    res = proc.run(
        [sys.executable, "-c", script, str(log)], timeout=20, stall=proc.Stall(1, files=[log], poll=0.1)
    )
    assert res.returncode == 0 and log.read_text() == "x" * 12


@linux_only
def test_changing_memory_is_not_stalled():
    """Лог не пишется, но меняется память (программа молча считает) — работает."""
    script = (
        "import time\n"
        "chunks = []\n"
        "for i in range(12):\n"
        "    chunks.append(b'x' * (2 << 20)); time.sleep(0.25)\n"
    )
    res = proc.run([sys.executable, "-c", script], timeout=20, stall=proc.Stall(1, poll=0.1))
    assert res.returncode == 0


def test_stalled_kind():
    from git1c import failures

    error = proc.StalledError("нет признаков работы 600 с (не меняются ни лог, ни память): 1cv8 DESIGNER")
    kind = failures.classify(error)
    assert kind.key == "stalled" and kind.retryable


def test_abort_stops_running_program_and_blocks_new():
    flag = {"abort": False}
    with proc.abort_when(lambda: flag["abort"]):
        assert proc.run([sys.executable, "-c", "print(1)"]).stdout.strip() == "1"
        import threading

        threading.Timer(0.5, lambda: flag.update(abort=True)).start()
        with pytest.raises(proc.Interrupted):
            proc.run([sys.executable, "-c", "import time; time.sleep(60)"])
        with pytest.raises(proc.Interrupted):
            proc.run([sys.executable, "-c", "print(1)"])
    # Вне блока прерывание не действует.
    assert proc.run([sys.executable, "-c", "print(2)"]).stdout.strip() == "2"
