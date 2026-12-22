"""Run each Claude invocation with a private filesystem and process namespace."""
import json
import os
import select
import shutil
import stat
import subprocess
import time
from contextlib import ExitStack
from pathlib import Path

import cli_usage
from cli_proxy import gateway


def open_login_file(stack):
    # Do not follow links to other user data, even inside the Claude directory.
    try:
        directory = os.open(Path.home() / ".claude", os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open(".credentials.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                         dir_fd=directory)
        finally:
            os.close(directory)
    except OSError as exc:
        raise ValueError("Claude Codeの認証ファイルを開けません。ログイン状態を確認してください。") from exc
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Claude Codeの認証ファイルは本人だけが読み書きできる通常ファイルにしてください。")
    # Only the regular Claude login belongs in the sandbox. The same file
    # can contain credentials for unrelated integrations.
    try:
        with os.fdopen(fd, "rb", closefd=False) as source:
            login = json.load(source)["claudeAiOauth"]
        token = login.get("accessToken") if isinstance(login, dict) else None
        if not isinstance(token, str) or not token.strip():
            raise ValueError
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError("Claude Codeで通常ログインしてからやり直してください。") from exc
    copy = stack.enter_context(os.fdopen(os.memfd_create("claude-login"), "w+"))
    json.dump({"claudeAiOauth": login}, copy)
    copy.seek(0)
    return copy.fileno()


def run_claude(args, prompt, *, before_send, research, search_term=None, search_domains=None):
    executable = shutil.which("claude")
    if not executable:
        raise ValueError("Claude Codeが見つかりません。インストール先とPATHを確認してください。")
    if not os.access("/usr/bin/bwrap", os.X_OK):
        raise ValueError("Claude Codeの隔離にはBubblewrapが必要です。")

    # No host home, working directory, temporary files, process tree or network.
    command = [
        "/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--new-session",
        "--proc", "/proc", "--dev", "/dev",
        "--ro-bind", "/usr/bin", "/usr/bin", "--symlink", "usr/bin", "/bin",
        "--ro-bind", "/usr/lib", "/usr/lib", "--symlink", "usr/lib", "/lib",
        "--ro-bind-try", "/usr/lib64", "/usr/lib64", "--symlink", "usr/lib64", "/lib64",
        "--ro-bind", os.path.realpath(executable), "/cli/claude",
        "--dir", "/work", "--chdir", "/work", "--dir", "/tmp",
        "--perms", "0700", "--dir", "/home/cli",
    ]
    certificates = "/etc/ssl/certs/ca-certificates.crt"
    command.extend(["--ro-bind", certificates, certificates])
    env = {"HOME": "/home/cli", "PATH": "/cli:/usr/bin", "LANG": "C.UTF-8", "TMPDIR": "/tmp"}
    if search_term:
        env["DIGEST_SEARCH_TERM"] = search_term
        if search_domains:
            env["DIGEST_SEARCH_DOMAINS"] = json.dumps(search_domains)
        guard = Path(__file__).with_name("search_guard.py")
        command.extend(["--ro-bind", str(guard), "/cli/search_guard.py"])
        hook = {"type": "command", "command": "/usr/bin/python3 -I /cli/search_guard.py"}
        settings = {"hooks": {"PreToolUse": [{"matcher": "WebSearch", "hooks": [hook]}]}}
        args = [*args, "--permission-mode", "dontAsk", "--settings", json.dumps(settings)]
    with ExitStack() as stack:
        # --file copies into tmpfs. Token refreshes never modify the original.
        fd = open_login_file(stack)
        command.extend(["--perms", "0600", "--file", str(fd), "/home/cli/.claude/.credentials.json"])
        command.extend(stack.enter_context(gateway()))
        command.extend(["--", "/usr/bin/python3", "-I", "/cli/proxy.py", "--inside"])
        if before_send:
            before_send()
        timeout = min(90, research.remaining()) if research else 90
        deadline = time.monotonic() + timeout
        with subprocess.Popen([*command, *args], env=env, pass_fds=(fd,), text=True,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                # Only the inner launcher writes the NUL marker. Discard diagnostics.
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not select.select([proc.stderr], [], [], remaining)[0]:
                        raise subprocess.TimeoutExpired(proc.args, timeout)
                    chunk = os.read(proc.stderr.fileno(), 4096)
                    if not chunk:
                        raise ValueError("隔離環境でClaude Codeを起動できませんでした。")
                    if b"\0" in chunk:
                        break
                cli_usage.started()
                stdout, _ = proc.communicate(prompt, timeout=deadline - time.monotonic())
                return subprocess.CompletedProcess(proc.args, proc.returncode, stdout)
            except BaseException:
                proc.kill()
                raise
