"""Local background jobs: cron-style commands and long-running workers, run by launchd.

Each job is one LaunchAgent, dev.macdev.job.<name>.plist, and that file is the only record of it.
Values launchd has no key for (the cron expression, the PHP version) are kept in the job's environment.
"""

import contextlib
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

import click
from rich.markup import escape

from .config import BREW, NGINX_SERVERS_DIR
from .schedule import parse_cron
from .services import run_checked
from .site_files import stat_log, tail
from .transactions import atomic_write, revision
from .utils import collapse_home, console, err_console

LAUNCH_AGENTS = Path.home() / "Library/LaunchAgents"
LOG_DIR = Path.home() / ".macdev/logs/jobs"
LABEL_PREFIX = "dev.macdev.job."
JOB_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")

CRON_KEY = "MACDEV_JOB_CRON"
PHP_KEY = "MACDEV_JOB_PHP"
# "site" follows the project's site through `macdev php switch`; "fixed" stays as chosen.
PHP_MODE_KEY = "MACDEV_JOB_PHP_MODE"

SYSTEM_PATH = ("/usr/bin", "/bin", "/usr/sbin", "/sbin")
# How long launchd lets a job finish after SIGTERM before killing it.
EXIT_TIMEOUT = 10
MAX_LOG_BYTES = 10 * 1024 * 1024

# Words a shell would act on; launchd would hand them to the program as plain text.
SHELL_OPERATORS = {"|", "||", "&", "&&", ";", "<", ">", ">>", "2>", "2>&1"}
JOB_ACTIONS = ("run", "restart", "stop", "start", "remove")

FAILURES = (OSError, ValueError, RuntimeError, subprocess.SubprocessError)


@dataclass(frozen=True)
class Job:
    name: str
    definition: dict

    @property
    def path(self) -> Path:
        return plist_path(self.name)

    @property
    def environment(self) -> dict[str, str]:
        return self.definition.get("EnvironmentVariables", {})

    @property
    def cron(self) -> str | None:
        return self.environment.get(CRON_KEY)

    @property
    def is_worker(self) -> bool:
        return self.cron is None

    @property
    def php(self) -> str | None:
        return self.environment.get(PHP_KEY)

    @property
    def follows_site(self) -> bool:
        return self.environment.get(PHP_MODE_KEY) == "site"

    @property
    def directory(self) -> Path:
        return Path(self.definition["WorkingDirectory"])

    @property
    def log(self) -> Path:
        return Path(self.definition["StandardOutPath"])

    @property
    def stopped(self) -> bool:
        return bool(self.definition.get("Disabled"))

    @property
    def command(self) -> str:
        program, *arguments = self.definition["ProgramArguments"]
        return shlex.join([Path(program).name, *arguments])

    @property
    def editable_command(self) -> str:
        """The command as someone would type it; saving it again gives the same job."""
        program, *arguments = self.definition["ProgramArguments"]
        managed_php = program.startswith(str(BREW / "opt/php")) and program.endswith("/bin/php")
        return shlex.join(["php" if managed_php else program, *arguments])


@dataclass(frozen=True)
class JobState:
    loaded: bool
    pid: int | None = None
    last_exit: str | None = None


# ---------------------------------------------------------------------------
# launchd
# ---------------------------------------------------------------------------


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _target(name: str) -> str:
    return f"{_domain()}/{LABEL_PREFIX}{name}"


def _launchctl(*arguments: str, check: bool = True) -> subprocess.CompletedProcess:
    return run_checked(["launchctl", *arguments], timeout=30, check=check)


def read_state(name: str) -> JobState:
    result = _launchctl("print", _target(name), check=False)
    if result.returncode:
        return JobState(loaded=False)
    pid = re.search(r"^\tpid = (\d+)", result.stdout, re.MULTILINE)
    signal = re.search(r"^\tlast terminating signal = (.+)", result.stdout, re.MULTILINE)
    code = re.search(r"^\tlast exit code = (\d+)", result.stdout, re.MULTILINE)
    last_exit = signal.group(1) if signal else code.group(1) if code else None
    return JobState(loaded=True, pid=int(pid.group(1)) if pid else None, last_exit=last_exit)


def _unload(name: str) -> None:
    """Remove the job from launchd and wait until it is gone, so it can be loaded again."""
    if not read_state(name).loaded:
        return
    result = _launchctl("bootout", _target(name), check=False)
    deadline = time.monotonic() + EXIT_TIMEOUT + 5
    while read_state(name).loaded:
        if time.monotonic() >= deadline:
            detail = result.stderr.strip() or "it is still loaded"
            raise RuntimeError(f"launchd did not stop job {name}: {detail}")
        time.sleep(0.2)


def _load(job: Job) -> None:
    job.log.parent.mkdir(parents=True, exist_ok=True)
    # Only safe while nothing has the log open, which is the case before loading.
    if job.log.is_file() and job.log.stat().st_size > MAX_LOG_BYTES:
        job.log.replace(job.log.with_name(f"{job.log.name}.1"))
    _launchctl("bootstrap", _domain(), str(job.path))


def _install(job: Job) -> None:
    """Write JOB and load it unless it is stopped; put the previous definition back on failure."""
    previous = job.path.read_bytes() if job.path.exists() else None
    was_loaded = read_state(job.name).loaded
    _unload(job.name)
    try:
        atomic_write(job.path, plistlib.dumps(job.definition))
        if not job.stopped:
            _load(job)
    except Exception:
        with contextlib.suppress(*FAILURES):
            _unload(job.name)
        if previous is None:
            job.path.unlink(missing_ok=True)
        else:
            atomic_write(job.path, previous)
            if was_loaded:
                with contextlib.suppress(*FAILURES):
                    _load(read_job(job.name))
        raise


# ---------------------------------------------------------------------------
# Definitions
# ---------------------------------------------------------------------------


def plist_path(name: str) -> Path:
    if not JOB_NAME.fullmatch(name):
        raise ValueError("Use a job name of lowercase letters, digits, '-' and '_', such as trip-reminders.")
    return LAUNCH_AGENTS / f"{LABEL_PREFIX}{name}.plist"


def read_job(name: str) -> Job:
    path = plist_path(name)
    if not path.is_file():
        raise ValueError(f"There is no job named {name}. See: macdev job list")
    try:
        definition = plistlib.loads(path.read_bytes())
    except (plistlib.InvalidFileException, ValueError) as exc:
        raise ValueError(f"Could not read {path}: {exc}") from exc
    if not isinstance(definition, dict) or not {"ProgramArguments", "WorkingDirectory", "StandardOutPath"} <= set(
        definition
    ):
        raise ValueError(f"{path} is not a MacDev job.")
    return Job(name, definition)


def job_names() -> list[str]:
    names = (path.stem.removeprefix(LABEL_PREFIX) for path in LAUNCH_AGENTS.glob(f"{LABEL_PREFIX}*.plist"))
    return sorted(name for name in names if JOB_NAME.fullmatch(name))


def find_site(directory: Path) -> tuple[Path, str | None] | None:
    """The project folder and PHP version of the site whose project contains DIRECTORY."""
    from .php import get_fpm_socket, get_installed_versions
    from .projects import project_folder
    from .sites import directive

    directory = directory.resolve()
    found: tuple[Path, str | None] | None = None
    for conf in sorted(NGINX_SERVERS_DIR.glob("*.conf")):
        text = conf.read_text()
        root = directive(text, "root")
        if not root:
            continue
        project = project_folder(Path(root)).resolve()
        if directory.is_relative_to(project) and (found is None or len(project.parts) > len(found[0].parts)):
            found = project, directive(text, "fastcgi_pass")
    if found is None or found[1] is None:
        return found
    address = found[1].removeprefix("unix:")
    version = next((v for v in get_installed_versions() if get_fpm_socket(v) == address), None)
    return found[0], version


def _is_php_script(path: Path) -> bool:
    if path.suffix == ".php":
        return True
    with path.open("rb") as script:
        first_line = script.readline(200)
    return first_line.startswith(b"#!") and b"php" in first_line


def _resolve_program(program: str, directory: Path) -> Path:
    """An absolute path for PROGRAM: launchd does not search PATH or start in the project."""
    if "/" in program:
        path = directory / Path(program).expanduser()
        if not path.is_file():
            raise ValueError(f"{program} does not exist in {collapse_home(directory)}.")
        return path
    found = shutil.which(program)
    if not found:
        raise ValueError(f"Command not found: {program}")
    return Path(found).absolute()


def _php_program(version: str) -> Path:
    from .php import _php_binary

    binary = _php_binary(version)
    if binary is None:
        raise ValueError(f"PHP {version} is not installed.")
    return binary


def _search_path(*first: Path) -> str:
    folders = [*map(str, first), str(BREW / "bin"), str(BREW / "sbin"), *SYSTEM_PATH]
    return ":".join(dict.fromkeys(folders))


def build_job(name: str, command: Sequence[str], directory: Path, *, cron: str | None, php: str | None = None) -> Job:
    """Describe a job without installing it. CRON None makes a worker that is kept running."""
    path = plist_path(name)
    if not command:
        raise ValueError("Give the command to run after --, such as: -- bin/console app:sync")
    directory = directory.expanduser().resolve()
    if not directory.is_dir():
        raise ValueError(f"Folder not found: {directory}")
    site = find_site(directory)
    if site:
        directory = site[0]
    mode = "fixed" if php else "site"
    version = php or (site[1] if site else None)

    program, *arguments = command
    environment: dict[str, str] = {}
    script = None if program == "php" else _resolve_program(program, directory)
    if script is None or _is_php_script(script):
        if version is None:
            raise ValueError("This folder does not belong to a PHP site. Choose a version with --php.")
        binary = _php_program(version)
        argv = [
            str(binary),
            *([] if script is None else [str(Path(program).expanduser()) if "/" in program else str(script)]),
            *arguments,
        ]
        search = _search_path(binary.parent)
    else:
        # A shell command may still call php, so a known version goes on PATH here too.
        folders = [_php_program(version).parent] if version else []
        argv = [str(script), *arguments]
        search = _search_path(*folders, script.parent)
    if version:
        environment |= {PHP_KEY: version, PHP_MODE_KEY: mode}
    environment["PATH"] = search

    log = str(LOG_DIR / f"{name}.log")
    definition: dict = {
        "Label": path.stem,
        "ProgramArguments": argv,
        "WorkingDirectory": str(directory),
        "EnvironmentVariables": environment,
        "StandardOutPath": log,
        "StandardErrorPath": log,
        "ExitTimeOut": EXIT_TIMEOUT,
    }
    if cron is None:
        definition |= {"KeepAlive": True, "RunAtLoad": True}
    else:
        schedule = parse_cron(cron)
        environment[CRON_KEY] = schedule.expression
        definition["StartCalendarInterval"] = schedule.calendar_intervals()
    return Job(name, definition)


def add_job(job: Job) -> None:
    if job.path.exists():
        raise ValueError(f"A job named {job.name} already exists. Remove it first or choose another name.")
    _install(job)


def update_job(job: Job, expected_revision: str) -> None:
    """Replace a job's definition, keeping it stopped if it was."""
    current = read_job(job.name)
    if revision(current.path.read_bytes()) != expected_revision:
        raise ValueError("The job changed since it was opened. Refresh and try again.")
    _install(Job(job.name, {**job.definition, "Disabled": True}) if current.stopped else job)


def set_stopped(name: str, stopped: bool) -> bool:
    """Stop a job until it is started again, including across logins. Return whether anything changed."""
    job = read_job(name)
    if job.stopped == stopped and read_state(name).loaded != stopped:
        return False
    definition = {key: value for key, value in job.definition.items() if key != "Disabled"}
    if stopped:
        definition["Disabled"] = True
    _install(Job(name, definition))
    return True


def kick(name: str, *, restart: bool) -> None:
    """Start a loaded job now; RESTART also ends a run in progress."""
    read_job(name)
    state = read_state(name)
    if not state.loaded:
        raise ValueError(f"Job {name} is stopped. Start it first: macdev job start {name}")
    if state.pid and not restart:
        raise ValueError(f"Job {name} is already running. To start it over: macdev job restart {name}")
    _launchctl("kickstart", *(["-k"] if restart else []), _target(name))


def remove_job(name: str) -> None:
    path = plist_path(name)
    if not path.is_file():
        raise ValueError(f"There is no job named {name}. See: macdev job list")
    _unload(name)
    path.unlink()


def parse_command(text: str) -> list[str]:
    """Split a typed command line, refusing shell syntax that would silently not work."""
    try:
        words = shlex.split(text)
    except ValueError as exc:
        raise ValueError(f"Check the quotes in the command: {exc}.") from exc
    operators = sorted(SHELL_OPERATORS.intersection(words))
    if operators:
        raise ValueError(f"'{operators[0]}' needs a shell. Use: sh -c '…' with the whole command inside the quotes.")
    return words


def state_name(job: Job, state: JobState) -> str:
    if job.stopped:
        return "stopped"
    if not state.loaded:
        return "not-loaded"
    if state.pid:
        return "running"
    return "restarting" if job.is_worker else "scheduled"


def describe_job(name: str) -> dict:
    """One job for the desktop app; a damaged definition is described by its error."""
    try:
        job = read_job(name)
        state = read_state(name)
        upcoming = None
        if job.cron and not job.stopped:
            upcoming = parse_cron(job.cron).next_run(datetime.now().astimezone())
        return {
            "name": name,
            "state": state_name(job, state),
            "cron": job.cron,
            "next_run": f"{upcoming.astimezone(timezone.utc):%Y-%m-%dT%H:%M:%SZ}" if upcoming else None,
            "pid": state.pid,
            "last_exit": state.last_exit,
            "php_version": job.php,
            "follows_site": job.follows_site,
            "directory": str(job.directory),
            "command": job.editable_command,
            "log": asdict(stat_log("output", str(job.log))),
            "config_path": str(job.path),
            "revision": revision(job.path.read_bytes()),
            "error": None,
        }
    except FAILURES as exc:
        return {"name": name, "state": "unreadable", "config_path": str(plist_path(name)), "error": str(exc)}


def list_jobs() -> dict:
    return {"jobs": [describe_job(name) for name in job_names()]}


def save_job(
    name: str, command: str, directory: str, *, cron: str | None, php: str | None, expected_revision: str | None
) -> dict:
    """Create a job, or replace the one whose revision is given."""
    job = build_job(name, parse_command(command), Path(directory), cron=cron or None, php=php or None)
    if expected_revision:
        update_job(job, expected_revision)
    else:
        add_job(job)
    return list_jobs()


def job_action(name: str, action: str) -> dict:
    if action in {"run", "restart"}:
        kick(name, restart=action == "restart")
    elif action in {"stop", "start"}:
        set_stopped(name, action == "stop")
    elif action == "remove":
        remove_job(name)
    else:
        raise ValueError("Unsupported job action.")
    return list_jobs()


def job_log(name: str, lines: int) -> dict:
    log = read_job(name).log
    if not log.is_file():
        return {"path": str(log), "lines": [], "exists": False}
    return {"path": str(log), "lines": tail(log, lines), "exists": True}


def _with_php(job: Job, version: str) -> Job:
    """JOB using PHP VERSION in place of its current one."""
    old = str(BREW / "opt/php")
    binary = _php_program(version)
    program, *arguments = job.definition["ProgramArguments"]
    if program.startswith(old) and program.endswith("/bin/php"):
        program = str(binary)
    others = [Path(p) for p in job.environment.get("PATH", "").split(":") if p and not p.startswith(old)]
    environment = {**job.environment, PHP_KEY: version, "PATH": _search_path(binary.parent, *others)}
    return Job(
        job.name,
        {**job.definition, "ProgramArguments": [program, *arguments], "EnvironmentVariables": environment},
    )


def sync_php() -> tuple[list[str], str | None]:
    """Move jobs that follow a site to that site's current PHP.

    Returns the updated names and a warning. Never raises for a job: the site itself has already switched.
    """
    updated, problems = [], []
    for name in job_names():
        try:
            job = read_job(name)
            if not job.follows_site:
                continue
            site = find_site(job.directory)
            if site is None or site[1] is None or site[1] == job.php:
                continue
            _install(_with_php(job, site[1]))
            updated.append(name)
        except FAILURES as exc:
            problems.append(f"Job {name} could not follow the PHP change: {exc}")
    return updated, "\n".join(problems) or None


def with_job_sync(result: dict) -> dict:
    """RESULT of a site change, plus a warning if a job could not follow it."""
    _, warning = sync_php()
    return {**result, "warning": warning} if warning else result


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _reported():
    try:
        yield
    except FAILURES as exc:
        raise click.ClickException(str(exc)) from exc


def _next_run(job: Job) -> str:
    if job.cron is None or job.stopped:
        return "—"
    moment = parse_cron(job.cron).next_run(datetime.now().astimezone())
    return f"{moment:%a %d %b %H:%M}" if moment else "—"


def _state_text(job: Job, state: JobState) -> str:
    name = state_name(job, state)
    color = {"stopped": "dim", "not-loaded": "red", "restarting": "yellow"}.get(name, "green")
    return f"[{color}]{name.replace('-', ' ')}[/{color}]"


def _exit_text(state: JobState) -> str:
    if state.last_exit is None:
        return "—"
    return state.last_exit if state.last_exit == "0" else f"[red]{escape(state.last_exit)}[/red]"


@click.group("job")
def job_group():
    """Run commands on a schedule, or keep workers running."""


@job_group.command("add")
@click.argument("name")
@click.option("--cron", help="Run on a schedule, e.g. '*/15 * * * *' or @daily.")
@click.option("--worker", is_flag=True, help="Keep the command running; restart it whenever it exits.")
@click.option("--php", "php_version", help="Always use this PHP version instead of following the site's.")
@click.option(
    "--dir",
    "directory",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=".",
    help="Project folder (default: current directory).",
)
@click.argument("command", nargs=-1, required=True)
def job_add(name, cron, worker, php_version, directory, command):
    """Add job NAME that runs COMMAND in the project folder.

    Put -- before COMMAND. PHP scripts run with the PHP version of the folder's site.\n
    For pipes or &&, use: -- sh -c '...'

    Example:\n
      macdev job add cleanup --cron '0 3 * * *' -- bin/console app:cleanup\n
      macdev job add scheduler --worker -- bin/console messenger:consume scheduler_default
    """
    if bool(cron) == worker:
        raise click.UsageError("Choose either --cron EXPRESSION or --worker.")
    with _reported():
        job = build_job(name, command, directory, cron=cron, php=php_version)
        add_job(job)
    console.print(f"[green]Added[/green] {name}: {escape(job.command)}", soft_wrap=True)
    console.print(f"  folder  {escape(str(job.directory))}", soft_wrap=True)
    if job.php:
        console.print(f"  PHP     {job.php}{' (follows the site)' if job.follows_site else ''}")
    console.print(f"  next    {_next_run(job)}" if job.cron else "  worker  started; restarts whenever it exits")
    console.print(f"  log     {escape(str(job.log))}", soft_wrap=True)


@job_group.command("list")
def job_list():
    """List jobs with their state, last exit code and next run."""
    names = job_names()
    if not names:
        console.print("[dim]No jobs. Add one with: macdev job add[/dim]")
        return
    console.print()
    for name in names:
        try:
            job = read_job(name)
            state = read_state(name)
            timing = f"cron {job.cron}, next {_next_run(job)}" if job.cron else "worker"
            details = [timing, f"last exit {_exit_text(state)}", *([f"PHP {job.php}"] if job.php else [])]
            lines = [
                f"  [bold]{name}[/bold]  {_state_text(job, state)}",
                f"    {'  ·  '.join(details)}",
                f"    [dim]{escape(collapse_home(job.directory))} $[/dim] {escape(job.command)}",
            ]
        except FAILURES as exc:
            lines = [f"  [bold]{name}[/bold]  [red]unreadable[/red]", f"    {escape(str(exc))}"]
        console.print("\n".join(lines), soft_wrap=True, highlight=False)
        console.print()


@job_group.command("run")
@click.argument("name")
def job_run(name: str):
    """Run job NAME now, without waiting for its schedule."""
    with _reported():
        kick(name, restart=False)
    console.print(f"[green]Started[/green] {name}. Output: macdev job logs {name}")


@job_group.command("restart")
@click.argument("name")
def job_restart(name: str):
    """Restart job NAME, e.g. so a worker picks up changed code."""
    with _reported():
        kick(name, restart=True)
    console.print(f"[green]Restarted[/green] {name}.")


@job_group.command("stop")
@click.argument("name")
def job_stop(name: str):
    """Stop job NAME and keep it stopped, also after the next login."""
    with _reported():
        changed = set_stopped(name, True)
    console.print(f"[green]Stopped[/green] {name}." if changed else f"[dim]{name} is already stopped.[/dim]")


@job_group.command("start")
@click.argument("name")
def job_start(name: str):
    """Start job NAME again after a stop."""
    with _reported():
        changed = set_stopped(name, False)
    console.print(f"[green]Started[/green] {name}." if changed else f"[dim]{name} is already active.[/dim]")


@job_group.command("logs")
@click.argument("name")
@click.option("-n", "--lines", type=click.IntRange(1, 10000), default=50, show_default=True)
@click.option("-f", "--follow", is_flag=True, help="Keep printing new output until Ctrl-C.")
def job_logs(name: str, lines: int, follow: bool):
    """Show the output of job NAME."""
    with _reported():
        log = read_job(name).log
    if not log.is_file():
        console.print(f"[dim]{name} has not written any output yet.[/dim]")
        return
    # -F keeps following when a restart moves an oversized log aside.
    command = ["tail", "-n", str(lines), *(["-F"] if follow else []), str(log)]
    with contextlib.suppress(KeyboardInterrupt):
        sys.exit(subprocess.run(command, check=False).returncode)


@job_group.command("remove")
@click.argument("name")
@click.option("--yes", is_flag=True, help="Skip confirmation prompt.")
def job_remove(name: str, yes: bool):
    """Stop and delete job NAME. Its log file is kept."""
    with _reported():
        # A damaged definition can still be removed, so only its presence is checked here.
        if not plist_path(name).is_file():
            raise ValueError(f"There is no job named {name}. See: macdev job list")
        if not yes:
            click.confirm(f"Remove job {name}?", abort=True)
        remove_job(name)
    console.print(f"[green]Removed[/green] {name}.")


def report_php_sync() -> None:
    """Move jobs to their site's PHP after a CLI switch and say what happened."""
    updated, warning = sync_php()
    for name in updated:
        console.print(f"[green]Updated[/green] job {name} to the site's PHP version.")
    if warning:
        err_console.print(f"[yellow]{escape(warning)}[/yellow]")
