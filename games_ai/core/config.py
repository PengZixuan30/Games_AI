def parse_peer_access(raw, *, logger=None, prefix: str = "") -> dict:
    """Normalize ``websocket.peer_access`` into a per-app capability dict.

    Kept here (rather than in the entry module) so the entry only calls one helper and the
    defaults live next to :class:`SyncPluginConfig`. Invalid entries are dropped with one
    warning. An existing entry defaults to ``ai: false`` / ``permission: 0``; a missing entry
    keeps the 9.2b session defaults (all transcript, raw off) and lets AI resolve through the
    requested player's hub permission (the minimum of the declared and hub levels).
    """
    peer_access: dict[str, dict] = {}
    if not isinstance(raw, dict):
        if raw and logger is not None:
            logger.warning(f"{prefix} websocket.peer_access must be an object, ignoring {raw!r}")
        return peer_access
    for app_id, entry in raw.items():
        if not isinstance(app_id, str) or not app_id.strip() or not isinstance(entry, dict):
            if logger is not None:
                logger.warning(f"{prefix} Ignoring an invalid websocket.peer_access entry: {app_id!r}")
            continue
        sessions = str(entry.get("sessions", "all")).strip().lower()
        if sessions not in ("all", "none"):
            if logger is not None:
                logger.warning(
                    f"{prefix} websocket.peer_access.{app_id}.sessions must be 'all' or "
                    f"'none'; using 'all'"
                )
            sessions = "all"
        try:
            permission = int(entry.get("permission", 0))
        except (TypeError, ValueError):
            permission = 0
        try:
            max_streams = int(entry.get("max_concurrent_streams", 1))
        except (TypeError, ValueError):
            max_streams = 1
        peer_access[app_id.strip()] = {
            "ai": bool(entry.get("ai", False)),
            "permission": max(0, min(permission, 4)),
            "sessions": sessions,
            "raw": bool(entry.get("raw", False)),
            "max_concurrent_streams": max(1, min(max_streams, 8)),
        }
    return peer_access


class SyncPluginConfig:
    prefix: str = "[GamesAI]"
    allow_permission: int = 3

    data_path: str = "config/games_ai/database/public_database.db"
    tools_path: str = "config/games_ai/tools/tools.py"
    skills_path: str = "config/games_ai/skills/skills.json"
    builtin_skills_dir: str = ""
    skills_description: dict[str, str] = {}

    mineflayer_init_js_path: str = "config/games_ai/mineflayer/init.js"
    bot_username: str = "Bot"

    all_ai: dict = {}
    default_ai: str = ""

    # Cross-server link, owned by cross_server.py. ``cross_server_mode`` is written by the
    # background decision on load: "server" (this instance listens), "client" (this instance
    # dials another one) or "local" (no cross-server, everything runs here).
    websocket_uri: str = "ws://127.0.0.1:8080"
    websocket_force_server: bool = False
    # Peer name override; empty means "derive it from the instance directory" (see
    # ``_default_instance_name``: directory name + a short hash of its path).
    websocket_name: str = ""
    # Extra handshake ids admitted by this hub on top of ``games_ai_mcdr`` / ``mineflayer_bot``.
    websocket_allow_app_id: list[str] = []
    # Extra capabilities/limits for an admitted external app: ai, permission, sessions,
    # raw, max_concurrent_streams. Defaults are conservative for AI and open for sessions
    # (allow_app_id is already a trusted boundary; see docs/cross-server.md).
    websocket_peer_access: dict = {}
    # Hub side: how long a token the hub issues stays valid, in hours; -1 = unlimited. The
    # value is copied into the node entry when the token is issued, so changing it affects the
    # next issuance only.
    websocket_token_ttl_hours: int = -1
    # Node side: ask the hub to record an enrolment request when this instance has no identity.
    websocket_auto_enroll: bool = True
    # Node side: override for the identity file path; empty means
    # "<plugin data folder>/cross_server/identity.json".
    websocket_identity_file: str = ""
    cross_server_mode: str = "local"
    # This instance's name on the link; set by _apply_config from ``websocket_name`` or derived.
    cross_server_name: str = ""

    debug_mode: bool = False

plugin_config = SyncPluginConfig()
