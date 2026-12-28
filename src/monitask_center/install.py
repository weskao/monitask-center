"""First-time setup: runtime, PyObjC, Telegram, launchd.

Port of the old setup.sh. Idempotent: a repeat run only repairs what is broken, so the
MonitaskCenter.app identity survives. Never controls Monitask.

The launchd runtime (run.sh, MonitaskCenter.app, pylibs, src) is built in config.data_dir(), never in a
checkout: the CLI may be a `uv tool install --from git+...@vX.Y.Z` copy with no clone at all.
"""

from __future__ import annotations

import contextlib
import fcntl
import getpass
import io
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

from . import config, launchd, telegram
from .i18n import t

BREW_FALLBACKS = ("/opt/homebrew/bin/brew", "/usr/local/bin/brew")
FORMULA = "python@3.13"
# telegram-kit rides along with PyObjC so launchd's bare python finds it on PYTHONPATH:
# run.sh puts pylibs ahead of the installed package, never the uv venv's own site-packages deps.
PIP_PACKAGES = ("pyobjc-framework-Cocoa", "pyobjc-framework-ApplicationServices",
                "pyobjc-framework-Quartz", "telegram-kit>=0.2.0,<0.3")
IMPORT_PROBE = "import AppKit, ApplicationServices, Foundation, Quartz, telegram_kit"
TOKEN_RE = telegram.TOKEN_RE
CHAT_RE = telegram.CHAT_RE
ENV_KEYS = telegram.ENV_KEYS
#: The running monitask_center package: the checkout's src/ for an editable install, the tool venv's
#: site-packages otherwise. launchd never imports it in place: macOS privacy protection stops a launchd job
#: reading a checkout under Documents/Desktop/Downloads, so sync_package copies it into the runtime.
PACKAGE = Path(__file__).resolve().parent
#: activity/ code the activity job's copy runs, kept current on upgrade (the wheel ships it as PACKAGE/_activity).
#: config.json may be edited by hand, so only activity/install.sh copies it.
# shortcut: package.json is left out, since node_modules cannot follow it here; ship an `npm install` step when
# a release changes the job's dependencies.
ACTIVITY_FILES = ("run.sh", "fetch.js", "lib.js", "login.js")
# Bundle id = the TCC identity the Accessibility grant belongs to; never change it.
BUNDLE_ID = "com.dannylin.monitask-center"
TCC_DB = "/Library/Application Support/com.apple.TCC/TCC.db"
AX_PANE = "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
# Shows nothing when already trusted; the short sleep lets macOS register the request first.
AX_PROMPT = ("import ApplicationServices as AX, time; "
             "AX.AXIsProcessTrustedWithOptions({AX.kAXTrustedCheckOptionPrompt: True}); time.sleep(10)")
INFO_PLIST = plistlib.dumps({
    "CFBundleIdentifier": BUNDLE_ID,
    "CFBundleName": "MonitaskCenter",
    "CFBundleExecutable": "python-runner",
    "CFBundlePackageType": "APPL",
    "LSUIElement": True,
})


class InstallError(Exception):
    """The message is already user-facing text."""


def _is_macos() -> bool:
    return sys.platform == "darwin"


def _say(step: str) -> None:
    print(f"\n==> {t(step)}")


def _default_confirm(question: str, input_fn=input) -> bool:
    while True:
        answer = input_fn(f"{question} [Y/n] ").strip().lower() or "y"
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        print(t("install.confirm.retry"))


def _run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, text=True, check=False, **kw)
    except OSError as exc:
        return subprocess.CompletedProcess(cmd, 127, "", str(exc))


def _check_run(cmd: list[str], **kw) -> None:
    if _run(cmd, **kw).returncode != 0:
        raise InstallError(t("install.err.command_failed", command=" ".join(cmd[:3])))


class Paths:
    def __init__(self) -> None:
        self.root = config.RUNNER.parent
        self.runner_sh = config.RUNNER
        self.app = self.root / "MonitaskCenter.app"
        self.info_plist = self.app / "Contents/Info.plist"
        self.python_runner = self.app / "Contents/MacOS/python-runner"
        self.pylibs = self.root / "pylibs"
        self.src = self.root / "src"  # holds the copy of PACKAGE run.sh puts on PYTHONPATH
        self.pyfix = Path(__file__).resolve().parent / "_pyfix"
        self.env = config.home_dir() / ".env"


def _find_brew() -> str:
    found = shutil.which("brew")
    for candidate in (found, *BREW_FALLBACKS):
        if candidate and os.access(candidate, os.X_OK):
            return candidate
    raise InstallError(t("install.err.no_brew"))


def _brew_python(brew: str) -> Path:
    r = _run([brew, "--prefix", FORMULA], capture_output=True)
    prefix = (r.stdout or "").strip()
    if r.returncode != 0 or not prefix:
        raise InstallError(t("install.err.brew_prefix"))
    return Path(prefix) / "bin/python3.13"


def _version(binary: Path) -> str | None:
    """`binary --version`, or None when it is missing or cannot run (a dead runner is not a match)."""
    r = _run([str(binary), "--version"], capture_output=True)
    out = ((r.stdout or "") + (r.stderr or "")).strip()
    return out if r.returncode == 0 and out else None


def _probe_imports(p: Paths) -> bool:
    env = {**os.environ, "PYTHONPATH": str(p.pylibs)}
    return _run([str(p.python_runner), "-c", IMPORT_PROBE], env=env,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def prepare_runtime(p: Paths) -> None:
    brew = _find_brew()
    python = _brew_python(brew)
    if not os.access(python, os.X_OK):
        _check_run([brew, "install", FORMULA])
        python = _brew_python(brew)
        if not os.access(python, os.X_OK):
            raise InstallError(t("install.err.python_missing", path=python))
    # Keep an unchanged bundle identity so repeat installs retain Accessibility approval.
    new_bundle = not p.info_plist.is_file()
    if new_bundle:
        p.info_plist.parent.mkdir(parents=True, exist_ok=True)
        p.info_plist.write_bytes(INFO_PLIST)
    # A copied-in bundle can carry a quarantine flag; clear only its download flag before any
    # runner probe, leaving Gatekeeper enabled system-wide.
    _check_run(["/usr/bin/xattr", "-dr", "com.apple.quarantine", str(p.app)])
    wanted = _version(python)
    if new_bundle or wanted is None or _version(p.python_runner) != wanted:
        p.python_runner.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(python, p.python_runner)
        _check_run(["codesign", "--force", "--sign", "-", str(p.app)])
        print(t("install.runtime.rebuilt"))
    if not _probe_imports(p):
        _check_run([str(python), "-m", "pip", "install", "--upgrade", "--target", str(p.pylibs),
                    "--only-binary=:all:", *PIP_PACKAGES], env={**os.environ, "PYTHONPATH": str(p.pyfix)})
    if not _probe_imports(p):
        raise InstallError(t("install.err.imports"))
    sync_package(p)
    write_runner(p)
    print(t("install.runtime.ok"))


def accessibility_granted(p: Paths) -> bool | None:
    """Whether the Accessibility grant is on and matches the current runner; None if unknowable.

    Asking AX from here would answer for the terminal, not the launchd job, so read TCC.db (needs
    Full Disk Access). An ad-hoc re-sign changes the cdhash, which silently voids an old grant."""
    r = _run(["/usr/bin/sqlite3", "-readonly", TCC_DB,
              f"select auth_value || '|' || hex(csreq) from access where client = '{BUNDLE_ID}' "
              "and service = 'kTCCServiceAccessibility'"], capture_output=True)
    sig = _run(["codesign", "-d", "-r-", str(p.app)], capture_output=True)
    cdhash = re.search(r'cdhash H"([0-9a-f]+)"', (sig.stdout or "") + (sig.stderr or ""))
    if r.returncode != 0 or not cdhash:
        return None
    auth, _, csreq = (r.stdout or "").strip().partition("|")
    return auth == "2" and cdhash.group(1).upper() in csreq


def request_accessibility(p: Paths, stale: bool) -> None:
    """Clear a stale grant, then start the runner as its own app so macOS lists this build and asks
    (run from the terminal, the request would be filed under the terminal). Never waits."""
    if stale:
        _run(["/usr/bin/tccutil", "reset", "Accessibility", BUNDLE_ID], capture_output=True)
    _run(["/usr/bin/open", "-n", str(p.app), "--env", f"PYTHONPATH={p.pylibs}", "--args", "-c", AX_PROMPT],
         capture_output=True)
    if stale:
        _run(["/usr/bin/open", AX_PANE], capture_output=True)


def render_runner(p: Paths) -> str:
    """run.sh: launchd's entry point. It must go through this shell wrapper (not launchd exec'ing the
    bundle binary directly): otherwise LaunchServices starts it as an app and the engine never runs;
    the AX identity still belongs to the bundle, so the Accessibility grant applies."""
    q = shlex.quote
    return ("#!/bin/bash\n"
            "# Written by monitask-center (install / upgrade); edits are overwritten.\n"
            f"export PYTHONPATH={q(f'{p.pylibs}:{p.src}')}\n"
            "# Telegram fallback (TG_BOT_TOKEN / TG_CHAT_ID) when there is no credential store\n"
            f"[ -f {q(str(p.env))} ] && set -a && . {q(str(p.env))} && set +a\n"
            f'exec {q(str(p.python_runner))} -m monitask_center.engine "$@"\n')


def _manifest(root: Path) -> dict[str, tuple[int, int]]:
    try:
        return {str(f.relative_to(root)): (st.st_size, st.st_mtime_ns) for f in root.rglob("*")
                if "__pycache__" not in f.parts and f.is_file() and (st := f.stat())}
    except OSError:
        return {}


def sync_package(p: Paths) -> bool:
    """Copy PACKAGE into p.src when any file differs in size or mtime -> whether it changed.

    A few dozen stats when current. Serialize writers, stage the complete copy, and restore
    the previous package if publishing fails. A subsequent invocation repairs an interrupted swap."""
    return _sync_package_into(p.src)


def _sync_package_into(src: Path) -> bool:
    target = src / PACKAGE.name
    if target == PACKAGE:
        return False
    src.mkdir(parents=True, exist_ok=True)
    # Keep a stable lock inode across updates, outside the package being renamed.
    with (src.parent / f".{src.name}.{PACKAGE.name}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _sync_package_locked(src, target)


def _sync_package_locked(src: Path, target: Path) -> bool:
    staging, old = src / f".{PACKAGE.name}.new", src / f".{PACKAGE.name}.old"
    # A previous process may have stopped between the two renames. Recover the old
    # complete package BEFORE cleaning staging or attempting another copy.
    recovered = old.exists() and not target.exists()
    if recovered:
        old.rename(target)
    if _manifest(PACKAGE) == _manifest(target):
        for leftover in (staging, old):
            shutil.rmtree(leftover, ignore_errors=True)
        return recovered
    for leftover in (staging, old):
        shutil.rmtree(leftover, ignore_errors=True)
    shutil.copytree(PACKAGE, staging, ignore=shutil.ignore_patterns("__pycache__"))
    if target.exists():
        target.rename(old)
    try:
        staging.rename(target)
    except BaseException:
        # If rollback itself fails, retain .old for recovery on the next invocation.
        if old.exists() and not target.exists():
            old.rename(target)
        raise
    shutil.rmtree(old, ignore_errors=True)
    return True


def write_runner(p: Paths) -> bool:
    """(Re)write run.sh when it differs from render_runner -> whether it changed."""
    text = render_runner(p)
    try:
        if p.runner_sh.read_text(encoding="utf-8") == text:
            return False
    except OSError:
        pass
    p.runner_sh.parent.mkdir(parents=True, exist_ok=True)
    p.runner_sh.write_text(text, encoding="utf-8")
    p.runner_sh.chmod(0o755)
    return True


def _store_token(p: Paths, value: str) -> bool:
    """Persist the bot token in the credential store, falling back to *.env* without one.

    The store is the mechanism ``--config`` uses too; *.env* is only reached when the
    machine has no store to write to, so a token is never silently left in plaintext on a
    machine that could have kept it out of the config file.
    """
    if telegram.set_token(value):
        return True
    lines = telegram.env_lines(p.env)
    body = f"{telegram.ENV_KEYS[0]}={value}\n"
    chat = telegram.env_value(lines, telegram.ENV_KEYS[1]).strip()
    if chat:
        body += f"{telegram.ENV_KEYS[1]}={chat}\n"
    telegram.write_env(p.env, telegram.strip_env_keys(lines), body)
    print(t("install.tg.saved_env", backend=telegram.backend_label()))
    return True


def configure_telegram(p: Paths, settings: config.Settings, *, getpass_fn, input_fn, confirm) -> None:
    if not settings.telegram:
        return print(t("install.tg.disabled"))
    # A token already sitting in .env moves into the credential store, so the next run has
    # one mechanism rather than two. A store that already holds one wins and .env is left be.
    if telegram.migrate_env_token(p.env):
        print(t("install.tg.migrated"))
    token, chat = telegram.resolve(settings.telegram_chat_id)
    if TOKEN_RE.match(token) and CHAT_RE.match(chat):
        print(t("install.tg.valid", backend=telegram.backend_label()))
        return _send_test(settings)
    if not confirm(t("install.tg.ask")):
        return print(t("install.tg.declined"))
    if TOKEN_RE.match(token):
        print(t("install.tg.token_kept"))
    else:
        print(t("install.tg.need_token"))
        token = getpass_fn(t("install.tg.prompt_token")).strip()
        if not TOKEN_RE.match(token):
            raise InstallError(t("install.err.token_format"))
        _store_token(p, token)
    if CHAT_RE.match(chat):
        print(t("install.tg.chat_kept"))
    else:
        chat = input_fn(t("install.tg.prompt_chat")).strip()
        if not CHAT_RE.match(chat):
            raise InstallError(t("install.err.chat_format"))
    if settings.telegram_chat_id != chat:  # the chat id is not a secret: it lives in config.json
        config.save(config.validate(replace(settings, telegram_chat_id=chat)))
    print(t("install.tg.saved"))
    _send_test(replace(settings, telegram_chat_id=chat))


def _send_test(settings: config.Settings) -> None:
    """Fire one test message; delivery is not checked, the user confirms it on Telegram."""
    telegram.send(t("install.tg.test_message"), settings.telegram_chat_id)
    print(t("install.tg.test_sent"))


def run_install(settings: config.Settings, *, input_fn=input, getpass_fn=getpass.getpass,
                confirm=None) -> int:
    """0 on success; non-zero (message on stderr) on any failure, before launchd when it is a prerequisite."""
    confirm = confirm or (lambda q: _default_confirm(q, input_fn))
    try:
        if not _is_macos():
            raise InstallError(t("install.err.macos_only"))
        p = Paths()
        _say("install.step.runtime")
        prepare_runtime(p)
        _say("install.step.telegram")
        configure_telegram(p, settings, getpass_fn=getpass_fn, input_fn=input_fn, confirm=confirm)
        _say("install.step.launchd")
        try:
            launchd.install(settings)
        except (subprocess.CalledProcessError, OSError) as exc:
            raise InstallError(t("install.err.launchd", error=launchd.describe_error(exc))) from exc
        _say("install.step.verify")
        installed, count, total = launchd.is_installed(), len(launchd.loaded()), len(launchd.JOBS)
        print(t("install.verify.installed", mark="✅" if installed else "❌",
                state=t("install.verify.yes" if installed else "install.verify.no")))
        print(t("install.verify.loaded", mark="✅" if count == total else "❌", count=count, total=total))
        if not installed or count != total:
            raise InstallError(t("install.err.verify"))
        if settings.auto_play_pause or settings.overtime_prompt:  # never waits or fails the install
            _say("install.step.accessibility")
            granted = accessibility_granted(p)
            if granted is not True:
                request_accessibility(p, stale=granted is False)
            print(t({True: "install.ax.ok", False: "install.ax.missing", None: "install.ax.unknown"}[granted],
                    path=p.app))
    except InstallError as exc:
        print(t("install.error", message=exc), file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        print("\n" + t("install.error", message=t("install.err.aborted")), file=sys.stderr)
        return 1
    print("\n" + t("install.done"))
    print(t("install.done.hint"))
    return 0


def uninstall() -> int:
    removed = launchd.uninstall()
    print(t("install.uninstall.done", jobs=", ".join(removed)) if removed else t("install.uninstall.none"))
    return 0



def _legacy_root(p: Paths) -> Path | None:
    """The checkout an installed check job still runs from (1.5.0 and older), else None."""
    try:
        args = plistlib.loads(launchd.plist_path("check").read_bytes())["ProgramArguments"]
        root = Path(args[1]).parent
    except (OSError, ValueError, KeyError, IndexError, TypeError, plistlib.InvalidFileException):
        return None
    return None if root == p.root else root


def ensure_runtime(p: Paths | None = None) -> bool:
    """Build the launchd runtime in data_dir() when it is missing, else only refresh the package copy and run.sh.

    From a 1.5.0-and-older checkout layout, carry over what is still there (the signed bundle, so
    the Accessibility grant is kept; pylibs, so nothing is downloaded; .env), then let
    prepare_runtime rebuild the rest. -> whether anything changed. Raises InstallError/OSError."""
    p = p or Paths()
    if p.python_runner.is_file() and p.pylibs.is_dir():
        return sync_package(p) | write_runner(p)  # both, not short-circuited
    if legacy := _legacy_root(p):
        for name, target in (("MonitaskCenter.app", p.app), ("pylibs", p.pylibs)):
            if (legacy / name).is_dir() and not target.exists():
                shutil.copytree(legacy / name, target, symlinks=True)
        if (legacy / ".env").is_file() and not p.env.exists():
            p.env.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(legacy / ".env", p.env)
            p.env.chmod(0o600)
    with contextlib.redirect_stdout(io.StringIO()):  # its progress lines are for `install` only
        prepare_runtime(p)
    return True


def migrate(settings: config.Settings, *, strict: bool = False) -> str | None:
    """Upgrade migrations (any CLI command, and "Update now", which reaches new code only through here):
    the runtime below, then launchd.migrate_activity and the activity copy's code. -> lines to print when
    something was done, else None. Strict updates propagate runtime-copy errors; ordinary calls retain the
    best-effort warning contract."""
    notes = (_migrate_runtime(settings, strict=strict), launchd.migrate_activity(),
             _migrate_activity_code(strict=strict))
    return "\n".join(note for note in notes if note) or None


def _stamp(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_size, st.st_mtime_ns


def _migrate_activity_code(*, strict: bool = False) -> str | None:
    """Bring the activity job's copy (made by activity/install.sh) to this release's ACTIVITY_FILES and package:
    1.9.5 and older left it at whatever checkout last installed it, without `run.sh record`. A few stats when
    current; best effort unless strict. -> a line to print when it did something, else None."""
    act = launchd.activity_runner().parent
    if launchd.runner("activity") != str(launchd.activity_runner()) or not act.is_dir():
        return None  # not installed, or still on its checkout (launchd.migrate_activity moves it first)
    bundled = PACKAGE / "_activity"
    source = bundled if bundled.is_dir() else PACKAGE.parents[1] / "activity"  # editable: the checkout's
    try:
        changed = [name for name in ACTIVITY_FILES
                   if (stamp := _stamp(source / name)) and stamp != _stamp(act / name)]
        for name in changed:  # renamed into place: a tick never runs a half-written script
            shutil.copy2(source / name, act / f".{name}.new")
            (act / f".{name}.new").replace(act / name)
        package = _sync_package_into(act / "src")
    except OSError as exc:
        if strict:
            raise
        return t("install.err.activity_code", error=launchd.describe_error(exc))
    return t("install.activity.synced", path=act) if changed or package else None


def _migrate_runtime(settings: config.Settings, *, strict: bool = False) -> str | None:
    """launchd jobs run data_dir()/run.sh.

    1.5.0 and older ran them from the checkout. Costs a few stats and two plist reads when there is
    nothing to do; best effort unless strict. -> a line to print when it did something, else None."""
    if not launchd.is_installed():
        return None
    try:
        moved = ensure_runtime()
        jobs = launchd.foreign_jobs()
        if jobs:
            launchd.install(settings, jobs)
    except (InstallError, subprocess.SubprocessError, OSError) as exc:
        if strict:
            raise
        return t("install.err.migrate", error=launchd.describe_error(exc))
    return t("install.migrated", path=config.RUNNER.parent) if moved or jobs else None
