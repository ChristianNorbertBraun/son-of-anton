"""anton run | enqueue | ask | queue | cancel | serve | conduct | flow | dashboard | poll | patch | update | access | version | jobs | selftest"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import sys
import threading
from pathlib import Path

from . import access, bridge, config, conductor, poller, runner, updater
from .events import Dispatcher
from .flowdb import FlowDb
from .github import GitHub
from .pool import Pool
from .queue import InputError, LimitError, Queue
from .runner import safe
from .service import Service
from .telegram import TelegramNotifier
from .version import __version__

STATE_DIR = Path.home() / ".local/state/son-of-anton"
DB_PATH = STATE_DIR / "queue.db"
LOCK_PATH = STATE_DIR / "serve.lock"
FLOW_DB_PATH = STATE_DIR / "flows.db"
CONDUCT_LOCK_PATH = STATE_DIR / "conduct.lock"


def open_queue(settings: config.Settings) -> Queue:
    return Queue(DB_PATH, daily_limit=settings.daemon.daily_limit, max_queued=settings.daemon.max_queued)


# chat clients: name -> token file. Each gets its own quota, so one cannot use up the other's budget.
CLIENTS = {"merlin": "bridge-token", "anton": "bridge-token-anton"}


def bridge_tokens() -> dict[str, str]:
    tokens = {}
    for name, filename in CLIENTS.items():
        try:
            token = (runner.CONF_DIR / filename).read_text().strip()
        except OSError:
            continue
        if len(token) >= 32:
            tokens[name] = token
    return tokens


def bridge_token_files() -> dict[str, Path]:
    """{client name: its token file} for exactly the clients bridge_tokens() serves, for the access report."""
    return {name: runner.CONF_DIR / CLIENTS[name] for name in bridge_tokens()}


def bridge_service(q: Queue | None, settings: config.Settings) -> Service:
    """The Service behind the chat bridge, with the smaller limits of each chat client."""
    return Service(q, settings.repos, requester_limits={name: settings.daemon.bridge_daily_limit for name in CLIENTS},
                   write_limit=settings.daemon.bridge_write_limit, ask_limit=settings.daemon.bridge_ask_limit)


def _report(b: bridge.Bridge, svc: Service) -> dict:
    import datetime as dt

    return access.report("anton", __version__, b, bridge_token_files(), access.credentials(runner.CONF_DIR),
                         dt.datetime.now(dt.timezone.utc), extra=access.limits(svc))


def _publish_access(settings: config.Settings, b: bridge.Bridge, svc: Service) -> None:
    """Write the access report when [access] asks for it. A failure is said, it never stops the service."""
    cfg = settings.access
    if cfg is None:
        return
    try:
        access.write(_report(b, svc), cfg.dir, cfg.name)
    except Exception as e:  # whatever goes wrong here, the service must still start
        print(f"access report not written: {type(e).__name__}", file=sys.stderr, flush=True)


def cmd_access(_: argparse.Namespace) -> int:
    """Print the access report: which chat client may use which tool. Reads the config, starts nothing."""
    settings = config.load_settings()
    svc = bridge_service(None, settings)
    print(json.dumps(_report(bridge.Bridge(settings, svc, None), svc), ensure_ascii=False, indent=1, sort_keys=True))
    return 0


def github_factory(settings: config.Settings):
    """One GitHub client per repo, so the installation token is reused instead of minted per call."""
    clients: dict[str, GitHub] = {}

    def gh_for(repo: config.RepoConfig) -> GitHub:
        if repo.slug not in clients:
            clients[repo.slug] = GitHub(settings.github.app_id, runner.KEY_PATH, repo)
        return clients[repo.slug]

    return gh_for


def cmd_run(a: argparse.Namespace) -> int:
    """Run one job right now. Bypasses the queue, the daily limit and the parallelism cap."""
    settings = config.load_settings()
    repo = config.get_repo(settings.repos, a.repo)
    job = runner.new_job(repo, a.task, a.issue)
    job.log(f"job {job.id} repo={repo.slug} (direct run: no queue, no limits)")
    out = runner.run_job(job, settings, dry_run=a.dry_run)
    print(f"{out.status}: {out.pr or out.reason or ''}")
    if out.status == "proposed":
        print(out.answer)
    return 0 if out.status in ("pr-open", "no-changes", "proposed") else 1


def cmd_enqueue(a: argparse.Namespace) -> int:
    settings = config.load_settings()
    svc = Service(open_queue(settings), settings.repos)
    try:
        row, created = svc.submit(a.repo, a.task, a.issue, requested_by="cli", pr_number=a.pr)
    except (LimitError, InputError) as e:
        print(f"rejected: {e}", file=sys.stderr)
        return 1
    print(f"{'queued' if created else 'already active'}: {row.id} ({row.status})")
    return 0


def cmd_ask(a: argparse.Namespace) -> int:
    """Ask a read-only question about a repo and print the answer (needs `anton serve` to be running)."""
    import time
    from .queue import FINAL
    settings = config.load_settings()
    q = open_queue(settings)
    try:
        row = Service(q, settings.repos).submit_ask(a.repo, a.question, requested_by="cli")
    except (LimitError, InputError) as e:
        print(f"rejected: {e}", file=sys.stderr)
        return 1
    print(f"asked: {row.id}", file=sys.stderr)
    deadline = time.monotonic() + a.wait
    while time.monotonic() < deadline:
        cur = q.get(row.id)
        if cur.status in FINAL:
            if cur.status == "answered":
                print(cur.answer)
                return 0
            print(f"no answer: {cur.status} {safe(cur.reason or '')}", file=sys.stderr)
            return 1
        time.sleep(2)
    print(f"still running, fetch later: anton queue (job {row.id})", file=sys.stderr)
    return 1


def cmd_queue(a: argparse.Namespace) -> int:
    q = open_queue(config.load_settings())
    for r in reversed(q.list(limit=a.limit, active_only=a.active)):
        print(f"{r.id}  {r.status:<10} {r.repo}  {safe(r.task, 48)!r}  {safe(r.pr or r.reason or '', 120)}")
    print(f"-- {q.used_today()}/{q.daily_limit} jobs in the last 24h")
    return 0


def cmd_cancel(a: argparse.Namespace) -> int:
    print(open_queue(config.load_settings()).cancel(a.id))
    return 0


def job_runner(settings: config.Settings, q: Queue, dry: bool):
    return lambda row, sc: runner.run_queued(row, settings, sc, dry_run=dry, queue=q)


def cmd_serve(a: argparse.Namespace) -> int:
    settings = config.load_settings()
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = os.open(LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o600)
    try:  # a second daemon would fail the first one's running jobs in recover()
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("another `anton serve` is already running", file=sys.stderr)
        return 3
    q = open_queue(settings)
    dry = os.environ.get("ANTON_DRY_RUN") == "1"
    failed = q.recover()
    removed = runner.gc_jobs(lambda job_id: (r := q.get(job_id)) is not None and r.status == "running")
    print(f"anton serve: max_parallel={settings.daemon.max_parallel} daily_limit={settings.daemon.daily_limit} "
          f"dry_run={dry} recovered_failed={failed} gc_removed={removed}", flush=True)
    gh_for = github_factory(settings)
    clients = bridge_tokens()
    svc = bridge_service(q, settings)

    def log_event(ev, row):
        print(f"{ev}: {row.id} {row.repo} -> {row.status}", flush=True)

    updater.mark_running()
    dispatcher = Dispatcher([log_event, poller.IssueReporter(settings, gh_for), TelegramNotifier()])
    pool = Pool(q, job_runner(settings, q, dry), settings.daemon.max_parallel,
                on_event=dispatcher.emit, paused=updater.paused)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    polling = [r.slug for r in settings.repos.values() if r.allowed_authors]
    if polling:
        print(f"anton serve: polling labels on {', '.join(polling)} every {settings.daemon.poll_seconds}s", flush=True)
        threading.Thread(target=poller.poll_forever, args=(settings, svc, gh_for, stop), name="poller",
                         daemon=True).start()
    server = None
    if clients:  # the chat bridge is opt-in: no token file, no endpoint
        chat = bridge.Bridge(settings, svc, gh_for)
        server = bridge.serve(chat, clients, settings.daemon.bridge_port)
        _publish_access(settings, chat, svc)
        print(f"anton serve: chat bridge on 127.0.0.1:{settings.daemon.bridge_port} for {', '.join(clients)}",
              flush=True)
    pool.run_forever(stop)
    if server:
        server.shutdown()
    print("anton serve: stopping, waiting for running jobs", flush=True)
    left = pool.drain(timeout=60)
    dispatcher.stop()
    if left:
        print(f"anton serve: {left} job(s) still running, they will be marked failed on next start", flush=True)
    return 0


def cmd_conduct(a: argparse.Namespace) -> int:
    settings = config.load_settings()
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = os.open(CONDUCT_LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o600)
    try:  # two conductors would each run every action of the outbox
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("another `anton conduct` is already running", file=sys.stderr)
        return 3
    q = open_queue(settings)
    gh_for = github_factory(settings)
    c = conductor.Conductor(FlowDb(FLOW_DB_PATH), q, Service(q, settings.repos), settings,
                            conductor.github_ports(gh_for, settings.github.bot_name), conductor.policy_for(settings, tuple(CLIENTS)),
                            notify=TelegramNotifier().message)
    repos = [r.slug for r in settings.repos.values() if r.tracker]
    print(f"anton conduct: every {settings.daemon.poll_seconds}s on {', '.join(repos) or 'no repo'}", flush=True)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    c.run_forever(stop, settings.daemon.poll_seconds)
    return 0


def _flow(db: FlowDb, flow_id: str):
    flow = db.get(flow_id)
    if flow is None:
        print(f"no flow {safe(flow_id, 40)}", file=sys.stderr)
    return flow


def cmd_flow_list(a: argparse.Namespace) -> int:
    for f in FlowDb(FLOW_DB_PATH).recent(a.limit):
        print(f"{f.id}  {f.state:<24} {f.repo}#{f.key}  {f.workflow}  {safe(f.reason, 80)}")
    return 0


def cmd_flow_show(a: argparse.Namespace) -> int:
    db = FlowDb(FLOW_DB_PATH)
    flow = _flow(db, a.id)
    if flow is None:
        return 1
    print(f"{flow.id}  {flow.state}  {flow.repo}#{flow.key}  {flow.workflow}  branch {flow.branch}  pr {flow.pr}")
    if flow.reason:
        print(f"reason: {safe(flow.reason, 300)}")
    for run in db.runs(flow.id):
        print(f"  {run.stage:<10} job {run.job}  {run.result:<14} ${run.usage.get('cost_usd', 0):.2f}  {run.job_id}")
    return 0


def cmd_flow_command(a: argparse.Namespace) -> int:
    db = FlowDb(FLOW_DB_PATH)
    if _flow(db, a.id) is None:
        return 1
    db.add_command(a.id, a.kind)  # the conductor is the only writer of flow state
    print(f"{a.kind} requested")
    return 0


def cmd_dashboard(a: argparse.Namespace) -> int:
    from . import dashboard
    settings = config.load_settings()
    d = settings.daemon
    token = dashboard.load_token(runner.CONF_DIR / dashboard.TOKEN_FILE)
    print(f"anton dashboard: on {d.dashboard_bind}:{d.dashboard_port}, under the path in "
          f"{runner.CONF_DIR / dashboard.TOKEN_FILE}", flush=True)  # never the token itself: this goes to the journal
    dashboard.serve(FlowDb(FLOW_DB_PATH), d.dashboard_bind, d.dashboard_port, token)
    return 0


def cmd_poll(a: argparse.Namespace) -> int:
    """Check GitHub for labelled issues once and queue what qualifies (the daemon does this on a timer)."""
    settings = config.load_settings()
    svc = Service(open_queue(settings), settings.repos)
    gh_for = github_factory(settings)
    for repo in settings.repos.values():
        if not repo.allowed_authors:
            continue
        gh = gh_for(repo)
        gh.ensure_labels(repo.trigger_label)
        res = poller.poll_once(repo, gh, svc, trusted_extra=(settings.github.bot_name,))
        print(f"{repo.slug}: queued={res.queued} limited={res.limited}")
        for n, why in res.ignored:
            print(f"  ignored #{n}: {why}")
    return 0


def cmd_patch(a: argparse.Namespace) -> int:
    """Print the patch of a proposed change: `anton patch <job-id> > anton.patch`, then `git apply anton.patch`."""
    row = open_queue(config.load_settings()).get(a.id)
    if row is None or row.status != "proposed" or not row.answer:
        print("no proposed patch for that job", file=sys.stderr)
        return 1
    print(row.answer)
    return 0


def cmd_version(_: argparse.Namespace) -> int:
    print(__version__)
    return 0


def cmd_config_check(_: argparse.Namespace) -> int:
    """Load the real config with this code. The updater runs it with the NEW code before switching to it."""
    s = config.load_settings()
    print(f"ok: version {__version__}, {len(s.repos)} repos, access report {'on' if s.access else 'off'}")
    return 0


def cmd_update(a: argparse.Namespace) -> int:
    """Install the newest release published by you on GitHub (see [update] in the config), together with the
    newest agent-tool-selfupdate that selfupdate.toml allows."""
    from . import telegram
    settings = config.load_settings()
    cfg = settings.update
    if cfg is None:
        print("update is off: add an [update] section (repo, publisher) to the config", file=sys.stderr)
        return 2
    try:
        p = updater.plan(cfg, to=a.to)
    except updater.UpdateRefused as e:
        print(f"no update: {e}", file=sys.stderr)
        return 1
    print(p.summary())
    if a.check:
        print(safe(p.notes(), 500) if p.newer else "up to date")
        return 0
    if not (p.newer or a.force):
        print("nothing to do")
        return 0
    if not a.yes and input(f"install {p.target}? [y/N] ").strip().lower() != "y":
        return 1
    q = open_queue(settings)
    status = updater.update(cfg, running_jobs=lambda: sum(1 for r in q.list(active_only=True) if r.status == "running"),
                            notify=telegram.notify, to=a.to, force=a.force, wait_seconds=a.wait * 60)
    return 0 if status in ("updated", "current") else 1


def cmd_jobs(_: argparse.Namespace) -> int:
    for p in sorted(runner.JOBS_DIR.glob("*/job.json")):
        d = json.loads(p.read_text())
        print(f"{d['id']}  {d['status']:<12} {d['repo']}  {safe(d['task'], 50)}  {safe(d.get('pr', ''))}")
    return 0


def cmd_selftest(_: argparse.Namespace) -> int:
    from . import selftest
    return selftest.run()


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)  # task texts, logs and the database are private
    ap = argparse.ArgumentParser(prog="anton")
    sub = ap.add_subparsers(required=True)
    r = sub.add_parser("run", help="run one job now, no queue")
    r.add_argument("--repo", required=True)
    r.add_argument("--task", required=True)
    r.add_argument("--issue", type=int)
    r.add_argument("--dry-run", action="store_true")
    r.set_defaults(fn=cmd_run)
    e = sub.add_parser("enqueue", help="add a job to the queue")
    e.add_argument("--repo", required=True)
    e.add_argument("--task", required=True)
    e.add_argument("--issue", type=int)
    e.add_argument("--pr", type=int, help="extend this existing pull request (add a commit to its branch)")
    e.set_defaults(fn=cmd_enqueue)
    k = sub.add_parser("ask", help="ask a read-only question about a repo")
    k.add_argument("--repo", required=True)
    k.add_argument("--question", required=True)
    k.add_argument("--wait", type=int, default=180, help="seconds to wait for the answer")
    k.set_defaults(fn=cmd_ask)
    q = sub.add_parser("queue", help="show the queue")
    q.add_argument("--active", action="store_true")
    q.add_argument("--limit", type=int, default=20)
    q.set_defaults(fn=cmd_queue)
    c = sub.add_parser("cancel")
    c.add_argument("id")
    c.set_defaults(fn=cmd_cancel)
    s = sub.add_parser("serve", help="run the worker pool (daemon)")
    s.set_defaults(fn=cmd_serve)
    sub.add_parser("conduct", help="run the flows (daemon)").set_defaults(fn=cmd_conduct)
    fl = sub.add_parser("flow", help="look at or steer flows").add_subparsers(required=True)
    fll = fl.add_parser("list")
    fll.add_argument("--limit", type=int, default=20)
    fll.set_defaults(fn=cmd_flow_list)
    fls = fl.add_parser("show")
    fls.add_argument("id")
    fls.set_defaults(fn=cmd_flow_show)
    for kind, text in (("retry", "run a blocked flow's step again, adopting the branch head"),
                       ("cancel", "end a flow, wait for its job and close its pull request")):
        flc = fl.add_parser(kind, help=text)
        flc.add_argument("id")
        flc.set_defaults(fn=cmd_flow_command, kind=kind)
    sub.add_parser("dashboard", help="show the flows on a read-only web page").set_defaults(fn=cmd_dashboard)
    po = sub.add_parser("poll", help="check GitHub for labelled issues once")
    po.add_argument("--once", action="store_true", required=True)
    po.set_defaults(fn=cmd_poll)
    pa = sub.add_parser("patch", help="print the patch of a proposed change")
    pa.add_argument("id")
    pa.set_defaults(fn=cmd_patch)
    sub.add_parser("access", help="print the access report: which chat client may use which tool").set_defaults(fn=cmd_access)
    sub.add_parser("version", help="print the version").set_defaults(fn=cmd_version)
    sub.add_parser("config-check", help="load the config and exit").set_defaults(fn=cmd_config_check)
    up = sub.add_parser("update", help="install the newest release")
    up.add_argument("--check", action="store_true", help="only show what is available")
    up.add_argument("--to", help="install this tag instead of the newest release (only releases with a selfupdate.toml)")
    up.add_argument("--force", action="store_true", help="also install an older version (never the installed one)")
    up.add_argument("--yes", action="store_true", help="do not ask")
    up.add_argument("--wait", type=int, default=30, help="minutes to wait for running jobs")
    up.set_defaults(fn=cmd_update)
    j = sub.add_parser("jobs", help="list job directories")
    j.set_defaults(fn=cmd_jobs)
    st = sub.add_parser("selftest", help="try to escape the sandbox (must pass before untrusted input)")
    st.set_defaults(fn=cmd_selftest)
    a = ap.parse_args(argv)
    try:
        return a.fn(a)
    except config.ConfigError as ex:
        print(f"config error: {safe(ex)}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
