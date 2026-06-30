"""CareerPilot entry point.

Startup sequence (P004): load+validate config -> logging -> database+migrations
-> Telegram -> browser portals -> AI -> scheduler -> dashboard. Config
validation fails fast before anything else starts.

Usage:
    python -m careerpilot.main run        # start scheduler + dashboard
    python -m careerpilot.main scan        # run a single scan and exit
    python -m careerpilot.main dashboard   # dashboard only
    python -m careerpilot.main check        # validate config + init DB, exit
"""

from __future__ import annotations

import signal
import sys
import threading
import os
from pathlib import Path

from .ai.engine import AIEngine
from .apply.auto_apply import AutoApplyEngine
from .browser.linkedin_portal import LinkedInPortal
from .browser.naukri_portal import NaukriPortal
from .browser.session import BrowserManager, BrowserSession
from .browser.visual_debug import VisualDebugger
from .browser.humanize import Humanizer
from .browser.job_detail import JobDetailExtractor
from .diagnostics import DiagnosticsToolkit
from .core.job_cache import JobCache
from .collectors.manager import CollectorManager
from .core.human_interaction import HumanInteractionEngine
from .core.config import AppConfig, ConfigError, load_config
from .core.document_manager import DocumentManager
from .core.doctor import run_doctor
from .core.enums import NotificationType, Portal
from .core.logging_setup import get_logger, setup_logging
from .core.pipeline import ScanPipeline
from .core.scheduler import Scheduler
from .dashboard.app import create_dashboard
from .db.database import Database
from .db.services import (AIHistoryService, ApplicationService, FailedJobService,
                          JobService, NotificationService, ScanService)
from .notify.telegram_service import TelegramService
from .reports.csv_reporter import CSVReporter
from .rules.rule_engine import RuleEngine


class CareerPilot:
    """Composition root -- builds and wires all components."""

    def __init__(self, config: AppConfig):
        self.cfg = config
        self.logger = get_logger("main")
        self._sessions: list[BrowserSession] = []
        self._shutting_down = False

        self.db = Database(config.database_path)
        self.db.initialize()

        self.job_service = JobService(self.db)
        self.app_service = ApplicationService(self.db)
        self.ai_history = AIHistoryService(self.db)
        self.notif_service = NotificationService(self.db)
        self.failed_service = FailedJobService(self.db)
        self.scan_service = ScanService(self.db)

        self.telegram = TelegramService(
            config.telegram_token, config.telegram_chat_id, self.notif_service)

        self.ai = AIEngine(
            config.ai, candidate_profile=self._candidate_profile(),
            profile_names=config.profile_engine.names(),
            default_profile=config.default_career_profile)

        self.portals = self._build_portals()
        # Route AI request logs into the Diagnostics recorder (read-only use of
        # the toolkit; the toolkit itself is unchanged).
        self.ai.diag_recorder = self.diagnostics.recorder
        # Search terms are the accepted leadership titles from config (profile-
        # driven domain matching happens later in the Rule Engine). No hardcoded
        # domain or profile names.
        self.human = HumanInteractionEngine(
            diagnostics_dir=config.screenshot_path,
            notify=lambda msg: self.telegram.send(
                NotificationType.APPROVAL_REQUEST, msg))
        self.collector = CollectorManager(
            list(self.portals.values()),
            keywords=config.rules.accepted_titles,
            locations=config.rules.preferred_locations,
            human=self.human)
        self.rules = RuleEngine(config.rules)
        self.reporter = CSVReporter(self.db, config.report_path)

        self.documents = DocumentManager(config.profile_engine)
        self.apply_engine = AutoApplyEngine(
            config, self.ai, self.portals, self.telegram,
            self.job_service, self.app_service, self.failed_service,
            profile_engine=config.profile_engine,
            document_manager=self.documents)

        self.pipeline = ScanPipeline(
            config, self.collector, self.rules, self.ai, self.apply_engine,
            self.job_service, self.scan_service, self.reporter,
            notifier=self.telegram)
        self.pipeline.status_sink = self.diagnostics.status
        self.pipeline.diagnostics = self.diagnostics

        self.scheduler = Scheduler(
            self.pipeline, config.scan_interval_hours, self.telegram,
            self.job_service, reporter=self.reporter,
            backup_path=config.backup_path,
            summary_hour=config.daily_summary_hour)

    def _candidate_profile(self) -> str:
        return self.cfg.candidate.summary()

    def _build_portals(self) -> dict:
        # ONE Playwright instance for the whole process (see BrowserManager).
        self.browser = BrowserManager(self.cfg.browser)
        self.debugger = VisualDebugger(self.cfg.debug)
        self.humanizer = Humanizer(self.cfg.human)
        self.job_cache = JobCache()
        self.logger.info("Job cache ready (%s cached jobs)", len(self.job_cache))
        self.diagnostics = DiagnosticsToolkit(
            enabled=self.cfg.debug.visual_mode,
            base_dir=self.cfg.debug.evidence_dir)
        if self.diagnostics.enabled:
            self.logger.info("Diagnostics Toolkit ON (recorder + evidence + "
                             "export under %s/)", self.cfg.debug.evidence_dir)
        self.humanizer.recorder = self.diagnostics.recorder
        self.debugger.live_status = self.diagnostics.status
        self.detail_extractor = JobDetailExtractor(
            debugger=self.debugger, humanizer=self.humanizer,
            job_cache=self.job_cache, detail_config=self.cfg.portals_parse,
            diagnostics=self.diagnostics)
        if self.debugger.enabled:
            self.logger.info("Visual Debug Mode is ON (overlays, panel, evidence "
                             "under %s/)", self.cfg.debug.evidence_dir)
        ln_session = BrowserSession(Portal.LINKEDIN.value, self.browser)
        nk_session = BrowserSession(Portal.NAUKRI.value, self.browser)
        self._sessions = [ln_session, nk_session]
        return {
            Portal.LINKEDIN.value: LinkedInPortal(
                ln_session, self.cfg.candidate, self.cfg.apply.easy_apply_only,
                debugger=self.debugger, humanizer=self.humanizer,
                detail_extractor=self.detail_extractor,
                parse_config=self.cfg.portals_parse.get("linkedin")),
            Portal.NAUKRI.value: NaukriPortal(
                nk_session, self.cfg.candidate, debugger=self.debugger,
                humanizer=self.humanizer, detail_extractor=self.detail_extractor,
                parse_config=self.cfg.portals_parse.get("naukri")),
        }

    def run(self) -> None:
        self._install_signal_handlers()
        self._write_pid_file()
        from . import __version__
        self.logger.info("Starting CareerPilot v%s (mode: %s)",
                         __version__, self.cfg.apply.mode)
        self.telegram.send(NotificationType.SYSTEM_STARTUP,
                           f"CareerPilot v{__version__} started "
                           f"(mode: {self.cfg.apply.mode})")
        # Validate/repair the AI model against the live API before scanning so a
        # stale Gemini model name is auto-corrected rather than 404-ing per job.
        self.ai.startup_validate()
        if not self.ai.any_available():
            self.logger.warning("No AI provider is configured/available; jobs "
                                 "that pass the Rule Engine will be QUEUED.")
        dashboard = create_dashboard(self.db, self.cfg.dashboard_refresh_seconds)
        threading.Thread(
            target=lambda: dashboard.run(
                host=self.cfg.dashboard_host, port=self.cfg.dashboard_port,
                debug=False, use_reloader=False),
            daemon=True).start()
        self.logger.info("Dashboard at http://%s:%s",
                         self.cfg.dashboard_host, self.cfg.dashboard_port)
        self.scheduler.start(run_immediately=True)
        try:
            threading.Event().wait()  # keep main thread alive
        except KeyboardInterrupt:
            self.shutdown()

    _PID_FILE = Path("careerpilot.pid")

    def _write_pid_file(self) -> None:
        try:
            self._PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
        except OSError as exc:
            self.logger.warning("Could not write PID file: %s", exc)

    def _remove_pid_file(self) -> None:
        try:
            if self._PID_FILE.exists():
                self._PID_FILE.unlink()
        except OSError as exc:
            self.logger.warning("Could not remove PID file: %s", exc)

    def _install_signal_handlers(self) -> None:
        def handler(signum, _frame):
            self.logger.info("Received signal %s; shutting down gracefully", signum)
            self.shutdown()
            sys.exit(0)
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass  # not on main thread / unsupported platform

    def _log_effective_config(self) -> None:
        c = self.cfg
        prov = getattr(c.ai, "active_provider", "") or "(none)"
        model = ""
        for p in getattr(self.ai, "providers", []):
            if p.name.lower() == prov.lower():
                model = getattr(p, "model", "") or "(discover)"
                break
        portals = ",".join(self.portals.keys()) if self.portals else "(none)"
        banner = (
            "\n========== EFFECTIVE CONFIG ==========\n"
            f"browser.open_jobs = {c.browser.open_jobs}\n"
            f"debug.visual_mode = {c.debug.visual_mode}\n"
            f"apply.mode        = {c.apply.mode}\n"
            f"portals           = {portals}\n"
            f"AI Provider       = {prov}\n"
            f"AI Model          = {model or '(resolved at first call)'}\n"
            f"config file       = {getattr(c, 'source_path', 'config/config.yaml')}\n"
            "======================================")
        self.logger.info(banner)

    def scan_once(self) -> dict[str, int]:
        self._log_effective_config()
        return self.pipeline.run_once()

    def run_dashboard(self) -> None:
        dashboard = create_dashboard(self.db, self.cfg.dashboard_refresh_seconds)
        dashboard.run(host=self.cfg.dashboard_host, port=self.cfg.dashboard_port)

    def shutdown(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        self.logger.info("Shutting down CareerPilot")
        try:
            self.scheduler.shutdown()
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("Scheduler shutdown error: %s", exc)
        for session in self._sessions:
            try:
                session.close()
            except Exception as exc:  # noqa: BLE001
                self.logger.warning("Session cleanup error: %s", exc)
        try:
            self.browser.close_all()  # stop the single Playwright instance
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("Browser manager cleanup error: %s", exc)
        try:
            self.telegram.send(NotificationType.SYSTEM_SHUTDOWN, "CareerPilot stopped")
        except Exception:  # noqa: BLE001
            pass
        self.db.close()
        self._remove_pid_file()


def _ai_engine_for_cli():
    """Build a standalone AI Engine from config for the AI dev commands."""
    from .ai.engine import AIEngine
    cfg = load_config()
    names = cfg.profile_engine.names()
    return cfg, AIEngine(cfg.ai, candidate_profile="(cli)", profile_names=names,
                         default_profile=cfg.default_career_profile)


def _cmd_models() -> int:
    import csv
    import json as _json
    from pathlib import Path
    try:
        cfg, engine = _ai_engine_for_cli()
    except Exception as exc:  # noqa: BLE001
        print(f"Could not load config: {exc}", file=sys.stderr)
        return 1
    discovered = engine.discover_models()
    Path("reports").mkdir(exist_ok=True)
    rows = []
    print(f"Active provider: {cfg.ai.active_provider}\n")
    for provider, info in discovered.items():
        if "error" in info:
            print(f"{provider}: ERROR -- {info['error']}")
            continue
        models = info.get("models", [])
        print(f"{provider} ({len(models)} models):")
        print(f"  {'MODEL':<34} {'CTX':>9}  CHAT VISN TOOL  DEPRECATED")
        for m in models:
            ctx = m.get("context_window")
            print(f"  {m['name']:<34} {str(ctx) if ctx else '-':>9}  "
                  f"{'yes' if m['supports_chat'] else 'no ':>4} "
                  f"{'yes' if m['supports_vision'] else 'no ':>4} "
                  f"{'yes' if m['supports_tools'] else 'no ':>4}  "
                  f"{'DEPRECATED' if m['deprecated'] else 'active'}")
            rows.append({"provider": provider, **m})
        print()
    Path("reports/models.json").write_text(_json.dumps(discovered, indent=2))
    with open("reports/models.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["provider", "name", "context_window",
                                           "supports_chat", "supports_vision",
                                           "supports_tools", "deprecated"])
        w.writeheader()
        w.writerows(rows)
    print("Exported -> reports/models.json, reports/models.csv")
    return 0


def _cmd_ai_health() -> int:
    try:
        _cfg, engine = _ai_engine_for_cli()
    except Exception as exc:  # noqa: BLE001
        print(f"Could not load config: {exc}", file=sys.stderr)
        return 1
    print(f"{'PROVIDER':<12} {'REACH':<6} {'AUTH':<6} {'LATENCY':<9} "
          f"{'MODELS':<7} {'MODEL':<26} RECOMMENDATION")
    for h in engine.health_all():
        lat = f"{h['latency_ms']}ms" if h.get("latency_ms") is not None else "-"
        print(f"{h['provider']:<12} "
              f"{'yes' if h['reachable'] else 'no':<6} "
              f"{'yes' if h['authenticated'] else 'no':<6} {lat:<9} "
              f"{h['models_available']:<7} {(h.get('current_model') or '-'):<26} "
              f"{h.get('recommendation') or h.get('error') or ''}")
    return 0


def _cmd_benchmark_ai() -> int:
    import json as _json
    from pathlib import Path
    from .core.models import Job
    try:
        _cfg, engine = _ai_engine_for_cli()
    except Exception as exc:  # noqa: BLE001
        print(f"Could not load config: {exc}", file=sys.stderr)
        return 1
    sample = Job(
        portal="benchmark", job_title="Director - Global IT Infrastructure",
        company="Acme Manufacturing", location="Chennai",
        job_url="https://example.com/benchmark",
        job_description=("Lead global infrastructure across data centres and "
                         "cloud for a manufacturing enterprise. 18+ years, large "
                         "team leadership, P&L ownership, vendor governance."))
    results = engine.benchmark(sample)
    print(f"{'PROVIDER':<12} {'TIME':<9} {'TOKENS':<8} {'RESUME':<18} "
          f"{'REC':<6} {'SCORE':<6} CONFID")
    for r in results:
        if "error" in r:
            print(f"{r['provider']:<12} ERROR -- {r['error']}")
            continue
        print(f"{r['provider']:<12} {str(r.get('response_time_ms','?'))+'ms':<9} "
              f"{str(r.get('tokens','?')):<8} "
              f"{str(r.get('resume_selection',''))[:18]:<18} "
              f"{r.get('recommendation',''):<6} "
              f"{str(r.get('match_score','')):<6} {r.get('confidence','')}")
    Path("reports").mkdir(exist_ok=True)
    Path("reports/benchmark.json").write_text(_json.dumps(results, indent=2))
    print("\nExported -> reports/benchmark.json")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    command = argv[0] if argv else "run"

    from .core.bootstrap import ensure_scaffold

    # 'setup' explicitly scaffolds a fresh clone, then points the user onward.
    if command == "setup":
        actions = ensure_scaffold()
        if actions:
            print("CareerPilot setup complete:")
            for a in actions:
                print(f"  - {a}")
        else:
            print("Nothing to do -- already set up.")
        print("\nNext steps:")
        print("  1. Edit config/config.yaml -> set your real candidate details "
              "(name, email, phone) and rules.")
        print("  2. Put your resume.pdf in each profiles/<Name>/ folder.")
        print("  3. Add API keys to .env")
        print("  4. python -m careerpilot.main doctor")
        return 0

    # Auto-bootstrap on first run so the project is clone-and-run even without
    # an explicit 'setup'. Never overwrites existing files.
    ensure_scaffold()

    # 'models' connects to every enabled provider, lists their models with
    # metadata, and exports reports/models.json + reports/models.csv.
    if command == "models":
        return _cmd_models()
    if command == "ai-health":
        return _cmd_ai_health()
    if command == "benchmark-ai":
        return _cmd_benchmark_ai()

    # The doctor must run even when config is broken -- that's its job.
    if command == "doctor":
        return 0 if run_doctor() else 3

    try:
        config = load_config()
    except ConfigError as exc:
        print(f"CONFIG ERROR: {exc}\nRun 'python -m careerpilot.main doctor' "
              f"for a full diagnostic.", file=sys.stderr)
        return 2

    import logging as _logging
    setup_logging(config.log_path,
                  level=getattr(_logging, config.log_level, _logging.INFO))
    logger = get_logger("main")

    if command == "check":
        db = Database(config.database_path)
        db.initialize()
        db.close()
        logger.info("Config valid and database initialized. All checks passed.")
        return 0

    pilot = CareerPilot(config)
    if command == "run":
        # Fail fast: a mandatory doctor failure must not reach live operation.
        if not run_doctor():
            print("Doctor reported mandatory failures. Aborting startup.",
                  file=sys.stderr)
            return 3
        pilot.run()
    elif command == "scan":
        pilot.scan_once()
    elif command == "validate":
        from .core.pipeline_validator import validate_pipeline, print_report
        ok, results = validate_pipeline(pilot)
        print_report(ok, results)
        return 0 if ok else 4
    elif command == "checklist":
        # Portal Completion Checklist -- the roadmap. Reads debug/ evidence to
        # promote items automatically and compute quantitative metrics.
        from .diagnostics import portal_checklist as pc
        evidence = argv[2] if (len(argv) > 2 and argv[1] == "--evidence") else "debug"
        checklists = pc.apply_evidence(pc.build_checklists(), evidence)
        metrics = pc.quantitative_metrics(checklists, evidence)
        print(pc.render_markdown(checklists, metrics))
        pc.generate(evidence, write_to="debug/portal_checklist.md")
        return 0
    elif command == "export":
        # One-shot DOM export of a URL using the (logged-in) portal profile.
        from .core.enums import Portal
        from .browser.base_portal import navigate, wait_for_ready
        url = argv[1] if len(argv) > 1 else None
        if not url:
            print("usage: export <url> [linkedin|naukri]", file=sys.stderr)
            return 1
        portal = argv[2] if len(argv) > 2 else Portal.NAUKRI.value
        pilot._build_portals()  # builds browser + diagnostics
        page = pilot.browser.page(portal)
        pilot.diagnostics.enabled = True
        pilot.diagnostics.attach(page)
        navigate(page, url, reason="manual export")
        wait_for_ready(page, networkidle_timeout_ms=pilot.cfg.browser.networkidle_timeout_ms,
                       render_settle_ms=pilot.cfg.browser.render_settle_ms,
                       reason="manual export")
        dest = pilot.diagnostics.export(page, "debug/exports/manual")
        pilot.browser.close_all()
        print(f"Exported current page to: {dest}")
        return 0
    elif command == "dashboard":
        pilot.run_dashboard()
    else:
        print(f"Unknown command: {command}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
