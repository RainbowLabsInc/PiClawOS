"""
PiClaw OS – Sub-Agent Management Tools
Tools the mainagent can call to create, manage and monitor dynamic sub-agents.

Example interactions:
  "Erstelle einen Agenten der jeden Morgen um 7 Uhr die Systemtemperatur prüft"
  "Starte den HomeMonitor-Agenten"
  "Zeig mir alle laufenden Sub-Agenten"
  "Stoppe den DailyBriefing-Agenten"
  "Lösche den Test-Agenten"
"""

from piclaw.llm.base import ToolDefinition
from piclaw.agents.sa_registry import SubAgentDef, SubAgentRegistry
from piclaw.agents.runner import SubAgentRunner

TOOL_DEFS = [
    ToolDefinition(
        name="agent_list",
        description="List all defined sub-agents with their status, schedule and last run.",
        parameters={"type": "object", "properties": {}},
    ),
    ToolDefinition(
        name="agent_create",
        description=(
            "Create a new dynamic sub-agent. The agent will run autonomously with its own "
            "mission, tool set and schedule. After creation it can be started immediately.\n\n"
            "Schedule formats:\n"
            "  once             – run once when started\n"
            "  interval:3600    – run every 3600 seconds\n"
            "  cron:0 7 * * *   – run daily at 7:00 (cron syntax)\n"
            "  continuous        – run in a continuous loop\n\n"
            "Tool names: shell_exec, wifi_scan, wifi_connect, ha_turn_on, ha_turn_off, "
            "service_status, service_start, service_stop, memory_search, memory_write, "
            "memory_log, http_get, http_post, schedule_task, llm_list"
        ),
        parameters={
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Short unique name, e.g. 'TempMonitor', 'DailyBriefing'",
                },
                "description": {
                    "type": "string",
                    "description": "One-sentence description of what this agent does",
                },
                "mission": {
                    "type": "string",
                    "description": (
                        "Detailed system prompt / task description for the agent. "
                        "Be specific: what to check, what to do, what to report."
                    ),
                },
                "tools": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Allowed tool names. Empty list = all tools available.",
                },
                "schedule": {
                    "type": "string",
                    "description": "When to run: once | interval:<sec> | cron:<expr> | continuous",
                    "default": "once",
                },
                "llm_tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Preferred LLM capability tags, e.g. ['coding'] or ['german']",
                    "default": [],
                },
                "notify": {
                    "type": "boolean",
                    "description": "Send result via messaging hub when done",
                    "default": True,
                },
                "max_steps": {
                    "type": "integer",
                    "description": "Maximum agentic loop steps (default 10)",
                    "default": 10,
                },
                "timeout": {
                    "type": "integer",
                    "description": "Maximum runtime in seconds (default 300)",
                    "default": 300,
                },
                "start_now": {
                    "type": "boolean",
                    "description": "Start the agent immediately after creation",
                    "default": False,
                },
            },
            "required": ["name", "description", "mission"],
        },
    ),
    ToolDefinition(
        name="agent_start",
        description="Start a defined sub-agent by name or ID.",
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Agent name or ID"}
            },
            "required": ["name"],
        },
    ),
    ToolDefinition(
        name="agent_stop",
        description="Stop a running sub-agent.",
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Agent name or ID"}
            },
            "required": ["name"],
        },
    ),
    ToolDefinition(
        name="agent_remove",
        description="Delete a sub-agent definition permanently.",
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Agent name or ID"}
            },
            "required": ["name"],
        },
    ),
    ToolDefinition(
        name="agent_update",
        description="Update a sub-agent's mission, schedule, tools or other properties.",
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "mission": {"type": "string"},
                "description": {"type": "string"},
                "schedule": {"type": "string"},
                "tools": {"type": "array", "items": {"type": "string"}},
                "enabled": {"type": "boolean"},
                "notify": {"type": "boolean"},
                "llm_tags": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["name"],
        },
    ),
    ToolDefinition(
        name="agent_run_now",
        description=(
            "Trigger an immediate one-off execution of a sub-agent, "
            "regardless of its schedule. Useful for testing."
        ),
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Agent name or ID"}
            },
            "required": ["name"],
        },
    ),
]


# ── Geschützte System-Agenten ─────────────────────────────────────────────────
# Diese Agenten sind Teil der Sicherheitsarchitektur und können nicht
# durch Dameon oder Nutzer-Befehle gestoppt/gelöscht werden.
_PROTECTED_AGENTS = {"Monitor_Netzwerk"}

# Felder, die agent_update setzen darf. privileged/trusted/owner_id fehlen
# absichtlich – sonst könnte sich das LLM selbst Shell-Rechte geben.
_UPDATABLE_FIELDS = frozenset({
    "name", "description", "mission", "tools", "schedule", "llm_tags",
    "enabled", "max_steps", "timeout", "notify",
})

def build_handlers(registry: SubAgentRegistry, runner: SubAgentRunner) -> dict:

    from piclaw.agent_context import get_current_user_id

    def _not_found(name: str) -> str:
        """Fehlermeldung, aus der das LLM sich selbst korrigieren kann.

        Ein nacktes "nicht gefunden" ließ dem Modell nur Raten übrig – es
        wählte daraufhin auch schon mal ein völlig anderes Tool
        (`sensor_remove` statt `agent_remove`, 24.07.2026). Mit der Liste
        der tatsächlichen Namen korrigiert es sich im nächsten Loop-Schritt.
        """
        candidates = [
            a for a in registry.find_candidates(name)
            if a.visible_to(get_current_user_id())
        ]
        if candidates:
            names = ", ".join(f"'{a.name}' (ID {a.id})" for a in candidates[:8])
            return (
                f"Sub-Agent '{name}' ist nicht eindeutig. Gemeint sein könnte: "
                f"{names}. Bitte mit exaktem Namen oder ID erneut aufrufen."
            )
        available = registry.list_all(get_current_user_id())
        if not available:
            return f"Sub-Agent '{name}' nicht gefunden – es sind keine Sub-Agenten definiert."
        names = ", ".join(f"'{a.name}' (ID {a.id})" for a in available[:15])
        return (
            f"Sub-Agent '{name}' nicht gefunden. Vorhanden sind: {names}. "
            f"Bitte mit exaktem Namen oder ID erneut aufrufen."
        )

    def _lookup(name: str, *, write: bool = False):
        """Löst einen Agent auf und prüft die Rechte des Aufrufers.

        Returns (agent, None) oder (None, Fehlermeldung). Fremde Agents
        verhalten sich wie nicht vorhandene. System-Agents darf im
        Nutzerkontext nur ein Admin ändern (write=True).
        """
        agent = registry.get(name)
        user_id = get_current_user_id()
        if agent is None:
            return None, _not_found(name)
        if user_id is None or agent.owner_id == user_id:
            return agent, None
        from piclaw import users as users_mod

        user = users_mod.find_by_id(user_id)
        if user is not None and user.is_admin:
            return agent, None
        if agent.owner_id is not None:
            return None, f"Sub-Agent '{name}' nicht gefunden."
        if write:
            return None, (
                f"⛔ '{agent.name}' ist ein System-Agent – nur ein Admin darf ihn ändern."
            )
        return agent, None

    async def agent_list(**_) -> str:
        user_id = get_current_user_id()
        status = runner.status_dict()
        agents = status.get("sub_agents", [])
        if user_id is not None:
            # Filter: nur Sub-Agents die diesem User gehören oder System sind
            visible_ids = {a.id for a in registry.list_all(user_id)}
            agents = [a for a in agents if a.get("id") in visible_ids]
        if not agents:
            return "Keine Sub-Agenten definiert. Mit agent_create einen neuen erstellen."
        lines = [f"Sub-Agents ({len(agents)}):\n"]
        for a in agents:
            running_icon = "⚙️ RUNNING" if a["running"] else ""
            status_icon = {
                "ok": "✅",
                "error": "❌",
                "timeout": "⏱️",
                "running": "⚙️",
                None: "⬜",
            }.get(a["last_status"], "⬜")
            enabled = "" if a["enabled"] else " [disabled]"
            lines.append(
                f"  {status_icon} [{a['id']}] {a['name']}{enabled} {running_icon}\n"
                f"       {a['description']}\n"
                f"       schedule: {a['schedule']}\n"
                f"       last run: {a['last_run'] or 'never'}  "
                f"status: {a['last_status'] or 'never run'}"
            )
        return "\n\n".join(lines)

    async def agent_create(
        name: str,
        description: str,
        mission: str,
        tools: list | None = None,
        schedule: str = "once",
        llm_tags: list | None = None,
        notify: bool = True,
        max_steps: int = 10,
        timeout: int = 300,
        start_now: bool = False,
        **_,
    ) -> str:
        # Check for name collision
        if registry.get(name):
            return f"Ein Sub-Agent namens '{name}' existiert bereits. Mit agent_update ändern."

        owner_id = get_current_user_id()
        agent = SubAgentDef(
            name=name,
            description=description,
            mission=mission,
            tools=tools or [],
            schedule=schedule,
            llm_tags=llm_tags or [],
            notify=notify,
            max_steps=max_steps,
            timeout=timeout,
            created_by="mainagent",
            owner_id=owner_id,  # Multi-User: User der den Sub-Agent erstellt hat
        )
        agent_id = registry.add(agent)
        result = (
            f"Sub-Agent '{name}' erstellt (ID: {agent_id})\n"
            f"  Zeitplan: {schedule}\n"
            f"  Tools: {', '.join(tools) if tools else 'alle'}\n"
            f"  Benachrichtigung: {'ja' if notify else 'nein'}"
        )
        if start_now:
            start_result = await runner.start_agent(agent_id)
            result += f"\n{start_result}"
        elif schedule != "once":
            # Wiederkehrende Agents müssen dem Scheduler bekannt werden, sonst
            # laufen sie erst nach dem nächsten Daemon-Neustart. interval: führt
            # dabei wie beim Boot sofort einen ersten Lauf aus.
            await runner.start_agent(agent_id)
        return result

    async def agent_start(name: str, **_) -> str:
        agent, err = _lookup(name, write=True)
        if err:
            return err
        return await runner.start_agent(agent.id)  # Rückmeldung kommt aus runner.start_agent()

    def _protected(name: str) -> str | None:
        """Prüft den Schutzstatus auf dem AUFGELÖSTEN Namen.

        Der frühere Vergleich lief gegen die rohe Eingabe. Seit
        registry.get() normalisiert und Substrings auflöst, wäre das eine
        Umgehung: "stoppe netzwerk" löst zu Monitor_Netzwerk auf, hätte aber
        nie in _PROTECTED_AGENTS gematcht. Erst auflösen, dann prüfen.
        """
        if name in _PROTECTED_AGENTS:
            return name
        agent = registry.get(name)
        if agent and agent.name in _PROTECTED_AGENTS:
            return agent.name
        return None

    async def agent_stop(name: str, **_) -> str:
        if (_p := _protected(name)):
            return (
                f"⛔ '{_p}' ist ein geschützter Sicherheits-Agent und kann nicht "
                f"gestoppt werden. Er überwacht das Netzwerk auf neue Geräte."
            )
        agent, err = _lookup(name, write=True)
        if err:
            return err
        return await runner.stop_agent(agent.id)

    async def agent_remove(name: str, **_) -> str:
        if (_p := _protected(name)):
            return (
                f"⛔ '{_p}' ist ein geschützter Sicherheits-Agent und kann nicht "
                f"gelöscht werden. Er ist Teil der Netzwerk-Sicherheitsarchitektur."
            )
        # Stop first if running
        agent, err = _lookup(name, write=True)
        if err:
            return err
        agent_id = agent.id
        if agent_id in runner._tasks and not runner._tasks[agent_id].done():
            await runner.stop_agent(agent_id)
        # Über die aufgelöste ID löschen, nicht über die Nutzer-Eingabe: der
        # Name kann eine Normalform/ein Substring gewesen sein.
        success = registry.remove(agent_id)
        # Notify the other piclaw process (api ↔ daemon split): the schedule-
        # loop for this agent might run there, and its in-memory registry
        # would otherwise resurrect the entry on its next mark_run save.
        if success:
            try:
                from piclaw import ipc
                ipc.write_remove(agent_id)
            except Exception:
                pass
        return (
            f"Sub-Agent '{agent.name}' gelöscht."
            if success
            else _not_found(name)
        )

    async def agent_update(name: str, **kwargs) -> str:
        # Remove None values
        updates = {k: v for k, v in kwargs.items() if v is not None}
        if not updates:
            return "Keine Änderungen angegeben."
        if (_p := _protected(name)):
            return f"⛔ '{_p}' ist ein geschützter Sicherheits-Agent und kann nicht geändert werden."
        agent, err = _lookup(name, write=True)
        if err:
            return err
        # Rechte, Herkunft und Identität sind per Tool nicht änderbar.
        locked = sorted(set(updates) - _UPDATABLE_FIELDS)
        if locked:
            return f"Nicht änderbar: {', '.join(locked)}. Erlaubt: {', '.join(sorted(_UPDATABLE_FIELDS))}."
        if not registry.update(agent.id, **updates):
            return _not_found(name)
        # Laufenden Schedule-Loop anpassen (im API-Prozess via Daemon-IPC)
        await runner.apply_update(agent)
        return f"Sub-Agent '{agent.name}' aktualisiert: {list(updates.keys())}"

    async def agent_run_now(name: str, **_) -> str:
        agent, err = _lookup(name)
        if err:
            return err
        # Sofortige Ausführung, ohne den regulären Schedule zu berühren
        runner.run_now(agent)
        return f"Sub-agent '{name}' wird sofort ausgeführt."

    return {
        "agent_list": lambda **kw: agent_list(**kw),
        "agent_create": lambda **kw: agent_create(**kw),
        "agent_start": lambda **kw: agent_start(**kw),
        "agent_stop": lambda **kw: agent_stop(**kw),
        "agent_remove": lambda **kw: agent_remove(**kw),
        "agent_update": lambda **kw: agent_update(**kw),
        "agent_run_now": lambda **kw: agent_run_now(**kw),
    }
