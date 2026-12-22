"""
PiClaw OS – Agent Daemon
Entrypoint for the `piclaw-agent` systemd service.
Runs the agentic background loop (scheduler, heartbeat, memory indexing).
The web API (piclaw-api) runs separately via piclaw/api.py.

This daemon handles:
  - Scheduled/recurring tasks from the Scheduler
  - Heartbeat file writes for Watchdog monitoring
  - Periodic memory re-indexing (qmd update)
  - Background crawl job pickup (delegates to piclaw-crawler)
"""

import asyncio
import logging
import signal

from piclaw.config import load as load_cfg
from piclaw.agent import Agent

log = logging.getLogger("piclaw.daemon")


async def _daemon_main():
    cfg = load_cfg()

    # ── Messaging Hub (früh, damit Notify-Callbacks bereit sind) ──
    _hub = None
    try:
        from piclaw.messaging import build_hub

        _hub = build_hub(cfg)
    except Exception as e:
        log.warning("Messaging Hub Fehler: %s", e)

    async def _notify_all(msg: str):
        if _hub:
            try:
                await _hub.send_all(msg)
            except Exception as e:
                log.warning("Notify Fehler: %s", e)

    async def _ha_notify(_channel: str, msg: str):
        # HA ruft notify_callback(channel, message) auf. Mit _notify_all direkt
        # gab das einen TypeError – Rauch-/Wasser-/Alarmmeldungen gingen verloren.
        await _notify_all(msg)

    # ── Home Assistant Connector ───────────────────────────────────
    try:
        from piclaw.tools import homeassistant as ha_mod

        ha_client = await ha_mod.start(notify_callback=_ha_notify)
        if ha_client:
            ok, info = await ha_client.ping()
            if ok:
                log.info("Home Assistant verbunden: %s", info)
            else:
                log.warning("Home Assistant nicht erreichbar: %s", info)
        else:
            log.info("Home Assistant nicht konfiguriert – HA-Tools deaktiviert")
    except Exception as e:
        log.warning("HA Connector Fehler: %s", e)

    # Früh importieren – create_background_task wird in der Lambda SOFORT
    # gebraucht. Python behandelt das als lokale Variable, wenn es irgendwo
    # in _daemon_main() importiert wird → UnboundLocalError falls Lambda
    # vor dem Import aufgerufen wird (z.B. durch Sub-Agenten in boot()).
    from piclaw.taskutils import create_background_task

    agent = Agent(cfg)
    # Messaging Hub in Agent einhängen – damit Sub-Agenten (auch per Bash/CLI
    # erstellt) Ergebnisse via Telegram/Discord senden können.
    # Gleiche Late-Binding-Logik wie in api.py.
    agent._telegram_send = lambda text: create_background_task(_notify_all(text), name="telegram-notify")
    # Multi-User: Sub-Agents mit owner_id → DM an Owner statt broadcast.
    # Fallback (User weg / kein chat_id) liegt in hub.send_to_user.
    def _send_to_owner(text: str, user_id: str):
        if _hub is None:
            return
        return create_background_task(
            _hub.send_to_user(user_id, text), name="telegram-notify-owner",
        )
    agent._telegram_send_to_user = _send_to_owner

    # agent.boot() kann das lokale Gemma-Modell laden; llama-cpp-python
    # ruft intern suppress_stdout_stderr() → dup2(devnull, 1/2) → JEDE
    # Log-Zeile nach dem Model-Load landet im /dev/null wenn der Handler
    # auf sys.stdout oder sys.stderr schreibt (das sind jetzt devnull-FDs).
    # Ohne diesen Wrapper war jede boot()-Exception komplett unsichtbar
    # und der Daemon hing im Shutdown (asyncio._cancel_all_tasks) während
    # systemd "active (running)" anzeigte. Fängt Fehler, schreibt sie auf
    # einen dedizierten Crash-Pfad und re-raised, damit systemd restart.
    try:
        await agent.boot()
    except BaseException:
        import traceback
        crash_path = "/var/log/piclaw/daemon-boot-crash.log"
        try:
            from piclaw.config import CRASH_DIR
            CRASH_DIR.mkdir(parents=True, exist_ok=True)
            crash_path = str(CRASH_DIR / "daemon-boot-crash.log")
        except Exception:
            pass
        try:
            with open(crash_path, "a") as f:
                f.write(f"\n=== {__import__('datetime').datetime.now().isoformat()} ===\n")
                traceback.print_exc(file=f)
        except Exception:
            pass
        # Auch auf Journal senden (über systemd stdout/stderr kann noch
        # schon tot sein, daher ist die Datei die primäre Quelle).
        log.exception("FATAL: agent.boot() failed – see %s", crash_path)
        raise

    log.info("piclaw-agent daemon running.")

    stop = asyncio.Event()

    # ── LLM Health Monitor ─────────────────────────────────────────
    try:
        from piclaw.llm.health_monitor import start_monitor
        _monitor = start_monitor(
            registry=agent.llm.registry if hasattr(agent.llm, "registry") else None,
            multirouter=agent.llm,
            notify=_notify_all,
        )
        # FIX: Registry ist beim Start noch leer (bootstrap_from_config läuft in boot()).
        # Monitor immer starten wenn Registry-Objekt vorhanden – es befüllt sich danach.
        if _monitor.registry is not None:
            create_background_task(_monitor.start(stop), name="llm-health-monitor")
            log.info("LLM Health Monitor gestartet.")
        else:
            log.info("LLM Health Monitor: kein Registry-Objekt – übersprungen.")
    except Exception as _e:
        log.warning("LLM Health Monitor konnte nicht starten: %s", _e)

    # IPC: Trigger-Polling starten (run_now via API)
    from piclaw.ipc import poll_triggers
    create_background_task(poll_triggers(agent.sa_runner), name="ipc-poll")

    # ── Proaktiver Agent ───────────────────────────────────────────
    try:
        from piclaw import proactive as proactive_mod

        proactive_runner = await proactive_mod.start(
            cfg=cfg,
            hub=_hub,
            llm=agent.llm,
            agent=agent,
        )
        # Runner der Routinen-Tools bekannt machen
        agent._proactive = proactive_runner
        log.info(
            "Proaktiver Agent gestartet (%d Routinen aktiv)",
            len(proactive_runner.registry.enabled()),
        )
    except Exception as e:
        log.warning("Proaktiver Agent konnte nicht starten: %s", e)

    # ── Reminder Runner ────────────────────────────────────────────
    try:
        from piclaw.tools.reminders import ReminderRunner

        if _hub:
            _reminder_runner = ReminderRunner(agent.reminders, _hub)
            create_background_task(
                _reminder_runner.start(stop), name="reminder-runner"
            )
            log.info(
                "Reminder runner gestartet (%d offene Reminder)",
                len(agent.reminders.all()),
            )
        else:
            log.info("Reminder runner übersprungen – kein Messaging Hub.")
    except Exception as e:
        log.warning("Reminder runner konnte nicht starten: %s", e)

    # ── Metrics Engine ─────────────────────────────────────────────
    try:
        from piclaw.metrics import start_collector

        await start_collector()
        log.info("Metrics collector started.")
    except Exception as e:
        log.warning("Metrics collector could not start: %s", e)

    # ── Thermal Monitor ────────────────────────────────────────────
    try:
        from piclaw.hardware.thermal import run_thermal_monitor

        async def _mem_log(txt: str):
            if hasattr(agent, "_memory") and agent._memory:
                try:
                    await agent._memory.after_turn(None, txt, None)
                except Exception as _e:
                    log.debug("mem_log after_turn: %s", _e)

        fan_enabled = bool(cfg.hardware.fan_enabled)
        create_background_task(
            run_thermal_monitor(
                notify_fn=_notify_all,
                memory_fn=_mem_log,
                fan_enabled=fan_enabled,
                fan_pin=cfg.hardware.fan_pin,
                fan_start_c=cfg.hardware.fan_start_c,
                fan_full_c=cfg.hardware.fan_full_c,
                stop_event=stop,
            ),
            name="thermal-monitor",
        )
        log.info("Thermal monitor started.")
    except Exception as e:
        log.warning("Thermal monitor could not start: %s", e)

    def _sig(*_):
        log.info("Shutdown signal received.")
        stop.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _sig)

    await stop.wait()
    # ── Graceful shutdown ──────────────────────────────────────────
    if hasattr(agent, "sa_runner") and agent.sa_runner:
        n = await agent.sa_runner.stop_all()
        if n:
            log.info("Stopped %s sub-agent(s).", n)
    try:
        from piclaw.tools import homeassistant as ha_mod

        await ha_mod.stop()
    except Exception as _e:
        log.debug("HA stop: %s", _e)
    try:
        from piclaw import proactive as proactive_mod

        await proactive_mod.stop()
    except Exception as _e:
        log.debug("proactive stop: %s", _e)
    # Messaging-Adapter schliessen. Der Daemon startet den Telegram-
    # Poll-Loop nicht (das macht die API), sendet aber ueber den Hub -
    # und `send()` legt die ClientSession lazy an. Ohne diesen Aufruf
    # meldete asyncio bei JEDEM Shutdown "Unclosed client session".
    if _hub:
        try:
            await _hub.stop()
        except Exception as _e:
            log.debug("hub stop: %s", _e)
    log.info("piclaw-agent stopped.")


def run():
    # configure_logging() installiert ContextFilter (request_id) und wählt
    # JSON-Format wenn PICLAW_LOG_FORMAT=json gesetzt ist, sonst Text mit
    # [rid=xxxxxxxx]-Suffix sobald ein Request-Scope aktiv ist.
    # systemd captures stdout via StandardOutput=append:/var/log/piclaw/agent.log;
    # ein zweiter FileHandler hatte früher einen Deadlock mit llama.cpp's
    # threaded model-load verursacht – daher single-handler-Strategie.
    from piclaw.logging_setup import configure_logging
    configure_logging(level=logging.INFO)
    asyncio.run(_daemon_main())


if __name__ == "__main__":
    run()
