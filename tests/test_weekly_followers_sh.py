"""Tests for scripts/weekly_followers.sh, the launchd entry point.

The interpreter and mail-report are stubs in tmp_path that record what they
were given, so nothing reaches the X API or a mailbox, and the log goes to
tmp_path too. Runs under /bin/bash, the macOS 3.2 the job really gets.
"""

import os
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "weekly_followers.sh"


def stub(path: Path, body: str) -> Path:
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.fixture
def env(tmp_path):
    rec = tmp_path / "rec"
    rec.mkdir()
    py = stub(
        tmp_path / "python",
        f'echo "$@" > {rec}/py_args\npwd -P > {rec}/py_cwd\n'
        'echo "Followers: 3 (+1 / -0)"\necho "warn line" >&2\n'
        'exit "${STUB_PY_RC:-0}"\n',
    )
    mail = stub(
        tmp_path / "mail-report",
        f'echo "$@" > {rec}/mail_args\ncat > {rec}/mail_body\n'
        'exit "${STUB_MAIL_RC:-0}"\n',
    )
    e = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "FOLLOWER_WATCH_PYTHON": str(py),
        "MAIL_REPORT_BIN": str(mail),
        "FOLLOWER_WATCH_LOG": str(tmp_path / "logs" / "fw.log"),
    }
    return e, rec, tmp_path


def run(e, *args, **extra):
    return subprocess.run(
        ["/bin/bash", str(SCRIPT), *args],
        env={**e, **extra},
        capture_output=True,
        text=True,
        check=False,
    )


def test_success_mails_report_and_logs(env):
    e, rec, tmp = env
    r = run(e)
    assert r.returncode == 0, r.stderr
    assert (rec / "py_args").read_text().strip() == "-m src.follower_watch weekly"
    assert (rec / "py_cwd").read_text().strip() == str(REPO_ROOT)
    assert (rec / "mail_args").read_text().startswith("--subject X followers: week of ")
    body = (rec / "mail_body").read_text()
    assert "Followers: 3 (+1 / -0)" in body and "warn line" in body  # stderr included
    log = (tmp / "logs" / "fw.log").read_text()
    assert log.startswith("=== ") and "exit 0" in log and "Followers: 3" in log
    assert "Followers: 3" in r.stdout


@pytest.mark.parametrize(
    "rc, subject",
    [
        ("4", "X followers: week of {d} (incomplete snapshot)"),
        ("3", "X followers: no API credentials ({d})"),
        ("1", "X followers: FAILED, exit 1 ({d})"),
    ],
)
def test_exit_code_passes_through_and_sets_subject(env, rc, subject):
    e, rec, _ = env
    r = run(e, STUB_PY_RC=rc)
    assert r.returncode == int(rc)
    d = subprocess.run(
        ["date", "+%Y-%m-%d"], capture_output=True, text=True
    ).stdout.strip()
    assert (rec / "mail_args").read_text().strip() == "--subject " + subject.format(d=d)


@pytest.mark.parametrize("mail_rc", ["1", "3"])
def test_mail_failure_is_only_a_warning(env, mail_rc):
    e, _, tmp = env
    r = run(e, STUB_MAIL_RC=mail_rc)
    assert r.returncode == 0
    assert f"report not mailed (mail-report exit {mail_rc})" in r.stderr
    assert "report not mailed" in (tmp / "logs" / "fw.log").read_text()


def test_missing_mail_report_is_only_a_warning(env):
    e, rec, tmp = env
    r = run({**e, "MAIL_REPORT_BIN": str(tmp / "nope")})
    assert r.returncode == 0
    assert "not found" in r.stderr and not (rec / "mail_args").exists()


def test_no_mail_flag_skips_mail(env):
    e, rec, _ = env
    r = run(e, "--no-mail")
    assert r.returncode == 0 and not (rec / "mail_args").exists()


def test_missing_python_fails_before_running(env):
    e, rec, tmp = env
    r = run({**e, "FOLLOWER_WATCH_PYTHON": str(tmp / "no-python")})
    assert r.returncode == 1 and "init.sh" in r.stderr
    assert not (rec / "mail_args").exists()


def test_usage(env):
    e, _, _ = env
    r = run(e, "--help")
    assert r.returncode == 0 and "Usage:" in r.stdout and "launchd" in r.stdout
    assert run(e, "--bogus").returncode == 2


def test_script_is_executable_and_bash32_clean():
    assert os.access(SCRIPT, os.X_OK)
    assert SCRIPT.read_text().startswith("#!/usr/bin/env bash\n")
    assert subprocess.run(["/bin/bash", "-n", str(SCRIPT)], check=False).returncode == 0
