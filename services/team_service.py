"""
Servicio para seguimiento del rendimiento colectivo de un equipo.
"""

import json
import os
import threading
import time
from collections import Counter, defaultdict

from config.settings import (
    GITHUB_REPO,
    GITHUB_TOKEN,
    QUEUE_NAMES,
)
from services.cache_service import page_data_cache
from services.github_service import read_file_from_github, write_binary_file_to_github, write_file_to_github
from services.match_service import get_player_match_history
from services.player_service import get_all_puuids


TEAM_CONFIG_PATH = "team_tracker.json"
TEAM_MATCHES_CACHE_PATH = "team_matches.json"
TEAM_LOGO_UPLOAD_DIR = os.path.join("static", "uploads")
TEAM_LOGO_FILENAME = "team_logo.png"
TEAM_LOGO_STATIC_PATH = "uploads/team_logo.png"
TEAM_LOGO_GITHUB_PATH = f"static/{TEAM_LOGO_STATIC_PATH}"
TEAM_DASHBOARD_CACHE_KEY = "team_dashboard:render_data"
_team_refresh_lock = threading.Lock()
ROLE_ORDER = {
    "TOP": 0,
    "JUNGLE": 1,
    "JUNGLER": 1,
    "MIDDLE": 2,
    "MID": 2,
    "BOTTOM": 3,
    "ADC": 3,
    "UTILITY": 4,
    "SUPPORT": 4,
    "SUP": 4,
}


def get_team_config():
    """Lee la configuracion del equipo desde GitHub/local o genera un fallback."""
    config = _read_team_config_data()
    if isinstance(config, dict):
        return _normalize_team_config(config)

    puuids = _get_known_puuids()
    players = []
    for riot_id, puuid in list(puuids.items())[:5]:
        players.append({
            "riot_id": riot_id,
            "display_name": _get_display_name(riot_id),
            "puuid": puuid,
            "role": "",
            "is_substitute": False,
        })

    return {
        "name": "Equipo Principal",
        "players": players,
        "starters": players,
        "substitutes": [],
        "logo_path": "",
        "config_path": TEAM_CONFIG_PATH,
        "is_fallback": True,
    }


def save_team_logo(uploaded_file):
    """Guarda el logo del equipo si es un PNG valido y actualiza la configuracion."""
    if not uploaded_file or not uploaded_file.filename:
        return False, "Selecciona un archivo PNG."

    if not uploaded_file.filename.lower().endswith(".png"):
        return False, "El logo debe ser un archivo .png."

    try:
        signature = uploaded_file.stream.read(8)
        uploaded_file.stream.seek(0)
    except Exception:
        return False, "No se pudo leer el archivo."

    if signature != b"\x89PNG\r\n\x1a\n":
        return False, "El archivo no parece ser un PNG valido."

    content = uploaded_file.read()
    uploaded_file.stream.seek(0)

    if _prefer_github_storage():
        ok = write_binary_file_to_github(
            TEAM_LOGO_GITHUB_PATH,
            content,
            message="Actualizar logo del equipo",
        )
        if ok:
            raw_url = f"https://raw.githubusercontent.com/{GITHUB_REPO}/main/{TEAM_LOGO_GITHUB_PATH}"
            _update_team_config({"logo_path": raw_url})
            return True, "Logo del equipo actualizado en GitHub."
        return False, "No se pudo guardar el logo en GitHub."

    os.makedirs(TEAM_LOGO_UPLOAD_DIR, exist_ok=True)
    destination = os.path.join(TEAM_LOGO_UPLOAD_DIR, TEAM_LOGO_FILENAME)
    uploaded_file.save(destination)
    _update_team_config({"logo_path": TEAM_LOGO_STATIC_PATH})
    return True, "Logo del equipo actualizado."


class TeamRefreshInProgress(RuntimeError):
    """Se lanza si ya hay una actualización de datos del equipo en curso."""


def build_team_dashboard(force_refresh=False):
    """Devuelve el dashboard cacheado y recalcula sus partidas solo bajo demanda."""
    if force_refresh:
        if not _team_refresh_lock.acquire(blocking=False):
            raise TeamRefreshInProgress("Ya hay una actualización del equipo en curso.")
        try:
            return _build_team_dashboard_data(force_refresh=True)
        finally:
            _team_refresh_lock.release()

    cached_dashboard = page_data_cache.get(TEAM_DASHBOARD_CACHE_KEY)
    if cached_dashboard is not None:
        return cached_dashboard

    return _build_team_dashboard_data(force_refresh=False)


def is_team_refreshing():
    return _team_refresh_lock.locked()


def _build_team_dashboard_data(force_refresh):
    """Construye los datos de presentación desde la caché persistida o al actualizar."""
    config = get_team_config()
    players = config.get("players", [])
    valid_starter_puuids = {
        player["puuid"]
        for player in config.get("starters", [])
        if player.get("puuid")
    }
    complete_roster = [p for p in players if p.get("puuid")]

    if len(valid_starter_puuids) < 5:
        dashboard = {
            "config": config,
            "summary": _empty_summary(),
            "aggregate_summary": _empty_summary(),
            "team_matches": [],
            "queue_stats": [],
            "recent_form": [],
            "champion_compositions": [],
            "valid_roster_count": len(valid_starter_puuids),
            "missing_roster": True,
            "has_snapshot": False,
            "last_updated": None,
        }
        page_data_cache.set(TEAM_DASHBOARD_CACHE_KEY, dashboard)
        return dashboard

    cached_data = None if force_refresh else _load_team_matches_cache(config, complete_roster)
    if cached_data:
        team_matches = _normalize_team_matches(cached_data.get("team_matches", []))
        print(f"[team_service] Usando caché de {len(team_matches)} partidas del equipo")
    elif force_refresh:
        print("[team_service] Calculando partidas del equipo desde historiales...")
        team_matches = _compute_team_matches(complete_roster)
        if not _save_team_matches_cache(config, complete_roster, team_matches):
            raise RuntimeError("No se pudo guardar la caché actualizada de partidas del equipo.")
        cached_data = {"last_updated": time.time()}
    else:
        team_matches = []

    dashboard = {
        "config": config,
        "summary": _build_summary(team_matches),
        "aggregate_summary": _empty_summary(),
        "team_matches": team_matches,
        "queue_stats": _build_queue_stats(team_matches),
        "recent_form": team_matches[:10],
        "champion_compositions": _build_champion_compositions(team_matches),
        "player_stats": _build_player_stats(team_matches),
        "duration_buckets": _build_duration_buckets(team_matches),
        "objective_profile": _build_objective_profile(team_matches),
        "recent_trends": _build_recent_trends(team_matches),
        "insights": _build_team_insights(team_matches),
        "valid_roster_count": len(valid_starter_puuids),
        "missing_roster": False,
        "has_snapshot": cached_data is not None,
        "last_updated": cached_data.get("last_updated") if cached_data else None,
    }
    page_data_cache.set(TEAM_DASHBOARD_CACHE_KEY, dashboard)
    return dashboard


def _normalize_team_config(config):
    puuids = _get_known_puuids()
    puuids_by_lower_riot_id = {riot_id.lower(): puuid for riot_id, puuid in puuids.items()}
    players = []

    raw_players = list(config.get("players", []))
    for sub in config.get("substitutes", []):
        sub_copy = dict(sub)
        sub_copy["is_substitute"] = True
        raw_players.append(sub_copy)

    for player in raw_players:
        riot_id = player.get("riot_id", "").strip()
        puuid = player.get("puuid") or puuids.get(riot_id) or puuids_by_lower_riot_id.get(riot_id.lower())
        is_sub = bool(
            player.get("is_substitute")
            or player.get("substitute")
            or str(player.get("role", "")).upper() in ("SUB", "SUPLENTE")
        )
        players.append({
            "riot_id": riot_id,
            "display_name": player.get("display_name") or _get_display_name(riot_id),
            "puuid": puuid,
            "role": player.get("role", ""),
            "is_substitute": is_sub,
        })

    starters = [p for p in players if not p["is_substitute"]]
    substitutes = [p for p in players if p["is_substitute"]]

    return {
        "name": config.get("name", "Equipo Principal"),
        "players": players,
        "starters": starters,
        "substitutes": substitutes,
        "logo_path": config.get("logo_path", ""),
        "config_path": TEAM_CONFIG_PATH,
        "is_fallback": False,
    }


def _update_team_config(updates):
    config, sha = _read_team_config_with_sha()
    if not isinstance(config, dict):
        current = get_team_config()
        config = {
            "name": current.get("name", "Equipo Principal"),
            "players": [
                {
                    "riot_id": p.get("riot_id", ""),
                    "role": p.get("role", ""),
                    "is_substitute": p.get("is_substitute", False),
                }
                for p in current.get("players", [])
            ],
        }

    config.update(updates)
    if _prefer_github_storage():
        ok = write_file_to_github(
            TEAM_CONFIG_PATH,
            config,
            message="Actualizar configuracion del equipo",
            sha=sha,
        )
        if not ok:
            print(f"[team_service] No se pudo persistir {TEAM_CONFIG_PATH} en GitHub")

    with open(TEAM_CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)
        f.write("\n")
    page_data_cache.invalidate(TEAM_DASHBOARD_CACHE_KEY)


def _read_team_config_data():
    config, _sha = _read_team_config_with_sha()
    return config


def _read_team_config_with_sha():
    if _prefer_github_storage():
        remote_config, sha = read_file_from_github(TEAM_CONFIG_PATH, use_raw=False)
        if isinstance(remote_config, dict):
            return remote_config, sha

    local_config = _read_json_file(TEAM_CONFIG_PATH)
    if isinstance(local_config, dict):
        return local_config, None

    if not _prefer_github_storage():
        remote_config, sha = read_file_from_github(TEAM_CONFIG_PATH, use_raw=False)
        if isinstance(remote_config, dict):
            return remote_config, sha

    return None, None


def _prefer_github_storage():
    render_env_vars = (
        "RENDER",
        "RENDER_SERVICE_ID",
        "RENDER_EXTERNAL_URL",
        "RENDER_EXTERNAL_HOSTNAME",
    )
    return bool(GITHUB_TOKEN or any(os.environ.get(k) for k in render_env_vars))


def _get_known_puuids():
    puuids = get_all_puuids()
    if puuids:
        return puuids

    local_puuids = _read_json_file("puuids.json")
    return local_puuids if isinstance(local_puuids, dict) else {}


def _get_display_name(riot_id):
    accounts = _read_local_accounts()
    return accounts.get(riot_id) or riot_id


def _read_local_accounts():
    if not os.path.exists("cuentas.txt"):
        return {}

    try:
        with open("cuentas.txt", "r", encoding="utf-8") as f:
            content = f.read()
    except Exception:
        return {}

    accounts = {}
    for raw_line in content.strip().split(";"):
        if not raw_line.strip() or "," not in raw_line:
            continue
        riot_id, display_name = raw_line.split(",", 1)
        accounts[riot_id.strip()] = display_name.strip()
    return accounts


def _get_match_history(puuid, riot_id):
    if _prefer_github_storage() and _allow_remote_reads():
        remote_history = get_player_match_history(
            puuid,
            riot_id=riot_id,
            limit=-1,
            force_refresh=True,
        )
        if remote_history and remote_history.get("matches"):
            return remote_history

    local_history = _read_local_match_history(puuid)
    if local_history is not None:
        return local_history
    if not _allow_remote_reads():
        return {"matches": [], "remakes": [], "last_updated": 0}
    return get_player_match_history(
        puuid,
        riot_id=riot_id,
        limit=-1,
        force_refresh=True,
    )


def _allow_remote_reads():
    explicit = os.environ.get("TEAM_TRACKER_ALLOW_REMOTE")
    if explicit is not None:
        return explicit == "1"

    render_env_vars = (
        "RENDER",
        "RENDER_SERVICE_ID",
        "RENDER_EXTERNAL_URL",
        "RENDER_EXTERNAL_HOSTNAME",
    )
    return bool(os.environ.get("GITHUB_TOKEN") or any(os.environ.get(k) for k in render_env_vars))


def _read_local_match_history(puuid):
    legacy_path = os.path.join("match_history", f"{puuid}.json")
    legacy_history = _read_json_file(legacy_path)
    if isinstance(legacy_history, dict):
        return legacy_history

    index_path = os.path.join("match_history", puuid, "index.json")
    index = _read_json_file(index_path)
    if not isinstance(index, dict):
        return None

    matches = []
    remakes = []
    for file_path in index.get("files", []):
        chunk_path = os.path.join("match_history", puuid, file_path)
        chunk = _read_json_file(chunk_path)
        if not isinstance(chunk, dict):
            continue
        matches.extend(chunk.get("matches", []))
        remakes.extend(chunk.get("remakes", []))

    seen = set()
    unique_matches = []
    for match in sorted(matches, key=lambda x: x.get("game_end_timestamp", 0), reverse=True):
        match_id = match.get("match_id")
        if match_id and match_id in seen:
            continue
        if match_id:
            seen.add(match_id)
        unique_matches.append(match)

    return {
        "matches": unique_matches,
        "remakes": remakes,
        "last_updated": index.get("last_updated", 0),
    }


def _read_json_file(path):
    if not os.path.exists(path):
        return None

    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[team_service] Error leyendo {path}: {e}")
        return None


def _match_contains_roster(match, team_puuids, min_roster_players=5):
    participants = match.get("all_participants") or []
    by_team = defaultdict(list)
    for p in participants:
        puuid = p.get("puuid")
        if puuid and puuid in team_puuids:
            by_team[p.get("team_id")].append(puuid)

    for team_id, members in by_team.items():
        if len(members) >= min_roster_players:
            return True
    return False


def _compute_team_matches(roster):
    """Calcula las partidas donde al menos 5 jugadores del roster aparecen en el mismo equipo."""
    matches_by_id = defaultdict(dict)
    candidate_matches = {}

    for player in roster:
        puuid = player["puuid"]
        riot_id = player.get("riot_id")
        history = _get_match_history(puuid, riot_id)
        matches = history.get("matches", []) if history else []
        timestamps = [m.get("game_end_timestamp", 0) for m in matches if m.get("game_end_timestamp")]
        if timestamps:
            print(
                f"[team_service] Historial {riot_id}: {len(matches)} partidas "
                f"({min(timestamps)} -> {max(timestamps)})"
            )
        else:
            print(f"[team_service] Historial {riot_id}: {len(matches)} partidas")
        for match in matches:
            match_id = match.get("match_id")
            if not match_id:
                continue
            matches_by_id[match_id][puuid] = match
            candidate_matches.setdefault(match_id, match)

    team_puuids = {p["puuid"] for p in roster}
    team_matches = []
    print(f"[team_service] Partidas candidatas del roster: {len(candidate_matches)}")
    rejected_missing_roster = 0
    for match_id, representative in candidate_matches.items():
        player_matches = matches_by_id.get(match_id, {})
        has_min_roster = len(player_matches) >= 5 or _match_contains_roster(representative, team_puuids)
        if not has_min_roster:
            rejected_missing_roster += 1
            continue
        team_match = _build_team_match(match_id, representative, player_matches, roster)
        if team_match:
            team_matches.append(team_match)

    print(f"[team_service] Candidatas descartadas por faltar roster: {rejected_missing_roster}")
    print(f"[team_service] Partidas de equipo detectadas: {len(team_matches)}")
    return _normalize_team_matches(team_matches)


def _normalize_team_matches(team_matches):
    normalized = []
    seen = set()
    for match in sorted(team_matches or [], key=lambda m: m.get("game_end_timestamp", 0), reverse=True):
        match_id = match.get("match_id")
        if match_id and match_id in seen:
            continue
        if match_id:
            seen.add(match_id)
        match.setdefault("queue_name", QUEUE_NAMES.get(match.get("queue_id"), "Desconocida"))
        match.setdefault("duration_label", _format_duration(match.get("game_duration", 0)))
        match.setdefault("result_label", "Victoria" if match.get("win") else "Derrota")
        match.setdefault("players", match.get("participants", []))
        if not match.get("composition"):
            match["composition"] = [
                p.get("champion_name", "Desconocido")
                for p in match.get("players", [])
                if p.get("champion_name")
            ]
        match.setdefault("team_damage", sum(_num(p.get("damage")) for p in match.get("players", [])))
        match.setdefault("team_vision", sum(_num(p.get("vision")) for p in match.get("players", [])))
        match.setdefault("team_gold", sum(_num(p.get("gold")) for p in match.get("players", [])))
        match.setdefault("team_cs", sum(_num(p.get("cs")) for p in match.get("players", [])))
        match.setdefault("turret_kills", match.get("tower_kills", 0))
        match.setdefault("inhibitor_kills", 0)
        match.setdefault("dragon_kills", 0)
        match.setdefault("baron_kills", 0)
        match.setdefault("objectives_stolen", 0)
        normalized.append(match)
    return normalized


def _build_team_match(match_id, representative, player_matches, roster):
    participants = []
    for match in [representative, *player_matches.values()]:
        participants.extend(match.get("all_participants") or [])

    participant_by_puuid = {p.get("puuid"): p for p in participants if p.get("puuid")}
    roster_by_puuid = {p["puuid"]: p for p in roster}
    team_puuids = set(roster_by_puuid.keys())

    # Agrupar participantes del roster por team_id
    by_team_id = defaultdict(list)
    for puuid in team_puuids:
        if puuid in participant_by_puuid:
            p_data = participant_by_puuid[puuid]
            t_id = p_data.get("team_id")
            by_team_id[t_id].append((roster_by_puuid[puuid], p_data))

    selected_team_id = None
    active_roster_pairs = []

    # Buscar el team_id que tenga al menos 5 integrantes del roster
    for t_id, pairs in by_team_id.items():
        if len(pairs) >= 5:
            selected_team_id = t_id
            active_roster_pairs = pairs
            break

    # Si all_participants no tiene team_id suficiente pero hay >=5 player_matches con mismo resultado
    if not active_roster_pairs and len(player_matches) >= 5:
        wins_groups = defaultdict(list)
        for puuid, p_match in player_matches.items():
            if puuid in roster_by_puuid:
                wins_groups[bool(p_match.get("win"))].append((roster_by_puuid[puuid], p_match))
        for win_val, pairs in wins_groups.items():
            if len(pairs) >= 5:
                active_roster_pairs = pairs
                break

    if len(active_roster_pairs) < 5:
        return None

    # Tomar los 5 participantes del equipo que jugaron esta partida
    active_roster_pairs = active_roster_pairs[:5]

    player_rows = []
    for roster_player, p_or_m in active_roster_pairs:
        puuid = roster_player["puuid"]
        match = player_matches.get(puuid) or {}
        participant = participant_by_puuid.get(puuid) or {}
        position = match.get("individual_position") or participant.get("individual_position") or roster_player.get("role") or ""
        player_rows.append({
            "display_name": roster_player.get("display_name") or roster_player.get("riot_id"),
            "riot_id": roster_player.get("riot_id"),
            "puuid": puuid,
            "role": roster_player.get("role", ""),
            "position": position,
            "is_substitute": roster_player.get("is_substitute", False),
            "champion_name": match.get("champion_name") or participant.get("champion_name") or "Desconocido",
            "kills": _num(match.get("kills", participant.get("kills"))),
            "deaths": _num(match.get("deaths", participant.get("deaths"))),
            "assists": _num(match.get("assists", participant.get("assists"))),
            "damage": _num(match.get("total_damage_dealt_to_champions", participant.get("total_damage_dealt_to_champions"))),
            "vision": _num(match.get("vision_score", participant.get("vision_score"))),
            "gold": _num(match.get("gold_earned", participant.get("gold_earned"))),
            "cs": (
                _num(match.get("total_minions_killed", participant.get("total_minions_killed")))
                + _num(match.get("neutral_minions_killed", participant.get("neutral_minions_killed")))
            ),
            "team_id": participant.get("team_id", selected_team_id),
        })

    player_rows.sort(key=lambda p: ROLE_ORDER.get((p.get("position") or p.get("role") or "").upper(), 99))

    kills = sum(p["kills"] for p in player_rows)
    deaths = sum(p["deaths"] for p in player_rows)
    assists = sum(p["assists"] for p in player_rows)

    first_puuid = active_roster_pairs[0][0]["puuid"]
    win = bool(
        participant_by_puuid.get(first_puuid, {}).get("win")
        if first_puuid in participant_by_puuid
        else player_matches.get(first_puuid, {}).get("win", representative.get("win"))
    )
    lp_change = sum(_num(player_matches[r[0]["puuid"]].get("lp_change_this_game")) for r in active_roster_pairs if r[0]["puuid"] in player_matches)

    return {
        "match_id": match_id,
        "game_end_timestamp": representative.get("game_end_timestamp", 0),
        "queue_id": representative.get("queue_id"),
        "queue_name": QUEUE_NAMES.get(representative.get("queue_id"), "Desconocida"),
        "game_duration": representative.get("game_duration", 0),
        "duration_label": _format_duration(representative.get("game_duration", 0)),
        "win": win,
        "result_label": "Victoria" if win else "Derrota",
        "team_id": selected_team_id,
        "players": player_rows,
        "composition": [p["champion_name"] for p in player_rows],
        "team_kills": kills,
        "team_deaths": deaths,
        "team_assists": assists,
        "team_kda": (kills + assists) / max(1, deaths),
        "team_damage": sum(p["damage"] for p in player_rows),
        "team_vision": sum(p["vision"] for p in player_rows),
        "team_gold": sum(p["gold"] for p in player_rows),
        "team_cs": sum(p["cs"] for p in player_rows),
        "turret_kills": sum(_num(player_matches[r[0]["puuid"]].get("turret_kills")) for r in active_roster_pairs if r[0]["puuid"] in player_matches),
        "inhibitor_kills": sum(_num(player_matches[r[0]["puuid"]].get("inhibitor_kills")) for r in active_roster_pairs if r[0]["puuid"] in player_matches),
        "dragon_kills": sum(_num(player_matches[r[0]["puuid"]].get("dragon_kills")) for r in active_roster_pairs if r[0]["puuid"] in player_matches),
        "baron_kills": sum(_num(player_matches[r[0]["puuid"]].get("baron_kills")) for r in active_roster_pairs if r[0]["puuid"] in player_matches),
        "objectives_stolen": sum(_num(player_matches[r[0]["puuid"]].get("objectives_stolen")) for r in active_roster_pairs if r[0]["puuid"] in player_matches),
        "lp_change": lp_change,
    }


def _build_summary(team_matches):
    if not team_matches:
        return _empty_summary()

    wins = sum(1 for m in team_matches if m.get("win"))
    losses = len(team_matches) - wins
    recent = team_matches[:10]

    return {
        "total_matches": len(team_matches),
        "wins": wins,
        "losses": losses,
        "win_rate": wins / len(team_matches) * 100,
        "current_streak": _calculate_streak(team_matches),
        "recent_wins": sum(1 for m in recent if m.get("win")),
        "recent_losses": sum(1 for m in recent if not m.get("win")),
        "recent_win_rate": (sum(1 for m in recent if m.get("win")) / len(recent) * 100) if recent else 0,
        "lp_change": sum(m.get("lp_change", 0) for m in team_matches),
        "avg_duration": _format_duration(sum(m.get("game_duration", 0) for m in team_matches) / len(team_matches)),
        "avg_kda": sum(m.get("team_kda", 0) for m in team_matches) / len(team_matches),
        "avg_damage": sum(m.get("team_damage", 0) for m in team_matches) / len(team_matches),
        "avg_vision": sum(m.get("team_vision", 0) for m in team_matches) / len(team_matches),
        "avg_dragons": sum(m.get("dragon_kills", 0) for m in team_matches) / len(team_matches),
        "avg_barons": sum(m.get("baron_kills", 0) for m in team_matches) / len(team_matches),
        "avg_turrets": sum(m.get("turret_kills", 0) for m in team_matches) / len(team_matches),
        "avg_deaths": sum(m.get("team_deaths", 0) for m in team_matches) / len(team_matches),
        "avg_kills": sum(m.get("team_kills", 0) for m in team_matches) / len(team_matches),
        "avg_cs": sum(m.get("team_cs", 0) for m in team_matches) / len(team_matches),
        "last_match": team_matches[0],
    }


def _build_queue_stats(team_matches):
    grouped = defaultdict(list)
    for match in team_matches:
        grouped[match.get("queue_id")].append(match)

    stats = []
    for queue_id, matches in grouped.items():
        wins = sum(1 for m in matches if m.get("win"))
        stats.append({
            "queue_id": queue_id,
            "queue_name": QUEUE_NAMES.get(queue_id, "Desconocida"),
            "matches": len(matches),
            "wins": wins,
            "losses": len(matches) - wins,
            "win_rate": wins / len(matches) * 100 if matches else 0,
            "avg_kda": sum(m.get("team_kda", 0) for m in matches) / len(matches) if matches else 0,
            "avg_dragons": sum(m.get("dragon_kills", 0) for m in matches) / len(matches) if matches else 0,
            "avg_barons": sum(m.get("baron_kills", 0) for m in matches) / len(matches) if matches else 0,
            "avg_vision": sum(m.get("team_vision", 0) for m in matches) / len(matches) if matches else 0,
        })

    return sorted(stats, key=lambda s: s["matches"], reverse=True)


def _build_champion_compositions(team_matches):
    counter = Counter()
    wins = Counter()
    last_seen = {}

    for match in team_matches:
        composition = tuple(match.get("composition") or [])
        if not composition:
            continue
        counter[composition] += 1
        if match.get("win"):
            wins[composition] += 1
        last_seen.setdefault(composition, match.get("game_end_timestamp", 0))

    rows = []
    for composition, count in counter.most_common(8):
        rows.append({
            "composition": list(composition),
            "matches": count,
            "wins": wins[composition],
            "losses": count - wins[composition],
            "win_rate": wins[composition] / count * 100,
            "last_seen": last_seen.get(composition, 0),
        })
    return rows


def _build_player_stats(team_matches):
    grouped = {}
    for match in team_matches:
        team_kills = max(1, _num(match.get("team_kills")))
        for player in match.get("players", []):
            puuid = player.get("puuid") or player.get("riot_id")
            if not puuid:
                continue
            row = grouped.setdefault(puuid, {
                "display_name": player.get("display_name") or player.get("riot_id"),
                "riot_id": player.get("riot_id"),
                "role": player.get("role") or player.get("position") or "",
                "is_substitute": player.get("is_substitute", False),
                "matches": 0,
                "wins": 0,
                "kills": 0,
                "deaths": 0,
                "assists": 0,
                "damage": 0,
                "vision": 0,
                "gold": 0,
                "cs": 0,
                "kill_participation_sum": 0,
                "champions": Counter(),
                "champion_wins": Counter(),
            })
            champion = player.get("champion_name") or "Desconocido"
            kills = _num(player.get("kills"))
            assists = _num(player.get("assists"))

            row["matches"] += 1
            row["wins"] += 1 if match.get("win") else 0
            row["kills"] += kills
            row["deaths"] += _num(player.get("deaths"))
            row["assists"] += assists
            row["damage"] += _num(player.get("damage"))
            row["vision"] += _num(player.get("vision"))
            row["gold"] += _num(player.get("gold"))
            row["cs"] += _num(player.get("cs"))
            row["kill_participation_sum"] += (kills + assists) / team_kills * 100
            row["champions"][champion] += 1
            if match.get("win"):
                row["champion_wins"][champion] += 1

    players = []
    for row in grouped.values():
        matches = max(1, row["matches"])
        deaths = max(1, row["deaths"])
        top_champion, top_count = row["champions"].most_common(1)[0] if row["champions"] else ("Desconocido", 0)
        champion_pool = []
        for champion, count in row["champions"].most_common(5):
            wins = row["champion_wins"][champion]
            champion_pool.append({
                "champion": champion,
                "matches": count,
                "wins": wins,
                "win_rate": wins / count * 100 if count else 0,
            })
        players.append({
            "display_name": row["display_name"],
            "riot_id": row["riot_id"],
            "role": row["role"],
            "is_substitute": row.get("is_substitute", False),
            "matches": row["matches"],
            "wins": row["wins"],
            "losses": row["matches"] - row["wins"],
            "win_rate": row["wins"] / matches * 100,
            "avg_kills": row["kills"] / matches,
            "avg_deaths": row["deaths"] / matches,
            "avg_assists": row["assists"] / matches,
            "avg_kda": (row["kills"] + row["assists"]) / deaths,
            "avg_damage": row["damage"] / matches,
            "avg_vision": row["vision"] / matches,
            "avg_gold": row["gold"] / matches,
            "avg_cs": row["cs"] / matches,
            "avg_kill_participation": row["kill_participation_sum"] / matches,
            "top_champion": top_champion,
            "top_champion_matches": top_count,
            "champion_pool": champion_pool,
        })

    return sorted(players, key=lambda p: (1 if p.get("is_substitute") else 0, ROLE_ORDER.get((p.get("role") or "").upper(), 99)))


def _build_duration_buckets(team_matches):
    buckets = [
        {"key": "early", "label": "<25 min", "min": 0, "max": 25 * 60},
        {"key": "mid", "label": "25-35 min", "min": 25 * 60, "max": 35 * 60},
        {"key": "late", "label": "35+ min", "min": 35 * 60, "max": None},
    ]
    rows = []
    for bucket in buckets:
        matches = [
            m for m in team_matches
            if m.get("game_duration", 0) >= bucket["min"]
            and (bucket["max"] is None or m.get("game_duration", 0) < bucket["max"])
        ]
        wins = sum(1 for m in matches if m.get("win"))
        rows.append({
            "key": bucket["key"],
            "label": bucket["label"],
            "matches": len(matches),
            "wins": wins,
            "losses": len(matches) - wins,
            "win_rate": wins / len(matches) * 100 if matches else 0,
            "avg_kda": sum(m.get("team_kda", 0) for m in matches) / len(matches) if matches else 0,
            "avg_deaths": sum(m.get("team_deaths", 0) for m in matches) / len(matches) if matches else 0,
        })
    return rows


def _build_objective_profile(team_matches):
    if not team_matches:
        return {}

    total = len(team_matches)
    return {
        "avg_dragons": sum(m.get("dragon_kills", 0) for m in team_matches) / total,
        "avg_barons": sum(m.get("baron_kills", 0) for m in team_matches) / total,
        "avg_turrets": sum(m.get("turret_kills", 0) for m in team_matches) / total,
        "avg_inhibitors": sum(m.get("inhibitor_kills", 0) for m in team_matches) / total,
        "avg_stolen": sum(m.get("objectives_stolen", 0) for m in team_matches) / total,
        "best_objective_game": max(
            team_matches,
            key=lambda m: (
                m.get("dragon_kills", 0)
                + m.get("baron_kills", 0) * 2
                + m.get("turret_kills", 0)
                + m.get("inhibitor_kills", 0) * 2
            ),
        ),
    }


def _build_recent_trends(team_matches):
    recent = team_matches[:5]
    previous = team_matches[5:10]

    def _slice_stats(matches):
        if not matches:
            return {
                "matches": 0,
                "win_rate": 0,
                "avg_kda": 0,
                "avg_deaths": 0,
                "avg_objectives": 0,
            }
        return {
            "matches": len(matches),
            "win_rate": sum(1 for m in matches if m.get("win")) / len(matches) * 100,
            "avg_kda": sum(m.get("team_kda", 0) for m in matches) / len(matches),
            "avg_deaths": sum(m.get("team_deaths", 0) for m in matches) / len(matches),
            "avg_objectives": sum(
                m.get("dragon_kills", 0) + m.get("baron_kills", 0) + m.get("turret_kills", 0)
                for m in matches
            ) / len(matches),
        }

    recent_stats = _slice_stats(recent)
    previous_stats = _slice_stats(previous)
    return {
        "recent": recent_stats,
        "previous": previous_stats,
        "win_rate_delta": recent_stats["win_rate"] - previous_stats["win_rate"],
        "kda_delta": recent_stats["avg_kda"] - previous_stats["avg_kda"],
        "deaths_delta": recent_stats["avg_deaths"] - previous_stats["avg_deaths"],
        "objectives_delta": recent_stats["avg_objectives"] - previous_stats["avg_objectives"],
    }


def _build_team_insights(team_matches):
    if not team_matches:
        return []

    summary = _build_summary(team_matches)
    buckets = _build_duration_buckets(team_matches)
    trends = _build_recent_trends(team_matches)
    insights = []

    if summary["win_rate"] >= 60:
        insights.append({"type": "strength", "title": "Winrate solido", "text": "El bloque funciona bien cuando juega como cinco."})
    elif summary["win_rate"] < 45:
        insights.append({"type": "risk", "title": "Resultados por debajo del objetivo", "text": "Conviene revisar draft, muertes y control de objetivos en derrotas."})

    if summary.get("avg_deaths", 0) > 28:
        insights.append({"type": "risk", "title": "Demasiadas muertes", "text": "El equipo esta concediendo muchas ventanas al rival."})
    elif summary.get("avg_deaths", 0) and summary.get("avg_deaths", 0) < 20:
        insights.append({"type": "strength", "title": "Buena disciplina", "text": "La media de muertes es baja para partidas de equipo."})

    if summary.get("avg_dragons", 0) >= 2.5:
        insights.append({"type": "strength", "title": "Buen control de dragones", "text": "El equipo convierte presencia de mapa en objetivos neutrales."})
    elif summary.get("avg_dragons", 0) < 1.5:
        insights.append({"type": "risk", "title": "Pocos dragones", "text": "Puede faltar prioridad previa o coordinacion de setup."})

    late_bucket = next((b for b in buckets if b["key"] == "late"), None)
    if late_bucket and late_bucket["matches"] >= 2 and late_bucket["win_rate"] < summary["win_rate"]:
        insights.append({"type": "risk", "title": "Late game vulnerable", "text": "El winrate cae en partidas largas; revisad cierres y vision avanzada."})

    if trends["recent"]["matches"] and trends["previous"]["matches"]:
        if trends["win_rate_delta"] >= 20:
            insights.append({"type": "strength", "title": "Forma reciente al alza", "text": "Las ultimas cinco partidas mejoran claramente el bloque anterior."})
        elif trends["win_rate_delta"] <= -20:
            insights.append({"type": "risk", "title": "Forma reciente a la baja", "text": "La tendencia reciente empeora; merece revision de patrones comunes."})

    return insights[:5]


def _calculate_streak(team_matches):
    if not team_matches:
        return {"type": "none", "count": 0, "label": "Sin racha"}

    current_result = bool(team_matches[0].get("win"))
    count = 0
    for match in team_matches:
        if bool(match.get("win")) == current_result:
            count += 1
        else:
            break

    label = f"{count} victorias" if current_result else f"{count} derrotas"
    return {"type": "win" if current_result else "loss", "count": count, "label": label}


def _empty_summary():
    return {
        "total_matches": 0,
        "wins": 0,
        "losses": 0,
        "win_rate": 0,
        "current_streak": {"type": "none", "count": 0, "label": "Sin racha"},
        "recent_wins": 0,
        "recent_losses": 0,
        "recent_win_rate": 0,
        "lp_change": 0,
        "avg_duration": "0:00",
        "avg_kda": 0,
        "avg_damage": 0,
        "avg_vision": 0,
        "avg_dragons": 0,
        "avg_barons": 0,
        "avg_turrets": 0,
        "avg_deaths": 0,
        "avg_kills": 0,
        "avg_cs": 0,
        "last_match": None,
    }


def _format_duration(seconds):
    try:
        seconds = int(seconds or 0)
    except (TypeError, ValueError):
        seconds = 0
    minutes = seconds // 60
    remaining_seconds = seconds % 60
    return f"{minutes}:{remaining_seconds:02d}"


def _num(value):
    try:
        return value if isinstance(value, (int, float)) else int(value or 0)
    except (TypeError, ValueError):
        return 0


def _load_team_matches_cache(config, roster):
    """Carga las partidas del equipo desde el caché si es válido."""
    current_team_name = config.get("name")
    current_puuids = {p["puuid"] for p in roster}

    def _validate_cache(cached):
        if not isinstance(cached, dict):
            return False
        cached_team_name = cached.get("team_name")
        cached_players = cached.get("players", [])
        if (cached_team_name != current_team_name or
            len(cached_players) != len(roster) or
            {p["puuid"] for p in cached_players} != current_puuids):
            return False
        return True

    if not _prefer_github_storage() and os.path.exists(TEAM_MATCHES_CACHE_PATH):
        try:
            with open(TEAM_MATCHES_CACHE_PATH, "r", encoding="utf-8") as f:
                cached = json.load(f)

            if _validate_cache(cached):
                return cached
            else:
                print("[team_service] Caché local desactualizado")
        except Exception as e:
            print(f"[team_service] Error leyendo caché local: {e}")

    # Intentar recuperar el caché desde GitHub si no hay local válido
    remote_cached, _ = read_file_from_github(TEAM_MATCHES_CACHE_PATH, use_raw=True)
    if remote_cached and _validate_cache(remote_cached):
        try:
            with open(TEAM_MATCHES_CACHE_PATH, "w", encoding="utf-8") as f:
                json.dump(remote_cached, f, indent=2, ensure_ascii=False)
                f.write("\n")
            print("[team_service] Caché descargado desde GitHub")
        except Exception as e:
            print(f"[team_service] Error guardando caché local desde GitHub: {e}")
        return remote_cached

    return None


def _save_team_matches_cache(config, roster, team_matches):
    """Guarda las partidas del equipo en el caché local y en GitHub."""
    cache_data = {
        "team_name": config.get("name"),
        "players": roster,
        "total_team_matches": len(team_matches),
        "last_updated": time.time(),
        "team_matches": team_matches
    }

    local_saved = False
    try:
        with open(TEAM_MATCHES_CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(cache_data, f, indent=2, ensure_ascii=False)
            f.write("\n")
        local_saved = True
        print(f"[team_service] Caché local guardado con {len(team_matches)} partidas")
    except OSError as e:
        print(f"[team_service] Error guardando caché local: {e}")

    # Persistir el archivo en GitHub cuando sea posible
    if _prefer_github_storage():
        remote_saved = write_file_to_github(
            TEAM_MATCHES_CACHE_PATH,
            cache_data,
            message="Actualización automática de team_matches.json",
        )
        if remote_saved:
            print("[team_service] team_matches.json persistido en GitHub")
        else:
            print("[team_service] No se pudo persistir team_matches.json en GitHub")
        return remote_saved

    if local_saved:
        print("[team_service] Caché del equipo guardado localmente")
    return local_saved


def _build_aggregate_summary(roster):
    """Construye estadísticas agregadas del equipo desde los historiales individuales."""
    total_wins = 0
    total_losses = 0
    total_lp_change = 0
    recent_matches = []
    all_matches = []

    for player in roster:
        puuid = player["puuid"]
        riot_id = player.get("riot_id")
        historial = _get_match_history(puuid, riot_id)
        matches = historial.get("matches", []) if historial else []

        for match in matches:
            if match.get("win"):
                total_wins += 1
            else:
                total_losses += 1
            total_lp_change += _num(match.get("lp_change_this_game", match.get("lp_change", 0)))
            all_matches.append(match)

    # Ordenar todas las partidas por timestamp descendente
    all_matches.sort(key=lambda m: m.get("game_end_timestamp", 0), reverse=True)
    recent_matches = all_matches[:50]  # Últimas 50 para calcular forma reciente

    recent_wins = sum(1 for m in recent_matches if m.get("win"))
    recent_losses = len(recent_matches) - recent_wins

    total_matches = total_wins + total_losses
    win_rate = total_wins / total_matches * 100 if total_matches > 0 else 0

    # Calcular racha actual (simplificada)
    current_streak = {"type": "none", "count": 0, "label": "Sin racha"}
    if all_matches:
        streak_type = "win" if all_matches[0].get("win") else "loss"
        streak_count = 0
        for match in all_matches:
            if match.get("win") == (streak_type == "win"):
                streak_count += 1
            else:
                break
        current_streak = {
            "type": streak_type,
            "count": streak_count,
            "label": f"{streak_count}W" if streak_type == "win" else f"{streak_count}L"
        }

    return {
        "total_matches": total_matches,
        "wins": total_wins,
        "losses": total_losses,
        "win_rate": win_rate,
        "current_streak": current_streak,
        "recent_wins": recent_wins,
        "recent_losses": recent_losses,
        "recent_win_rate": recent_wins / (recent_wins + recent_losses) * 100 if (recent_wins + recent_losses) > 0 else 0,
        "lp_change": total_lp_change,
        "avg_duration": "N/A",  # No calculable fácilmente
        "avg_kda": 0,  # No calculable fácilmente
        "avg_damage": 0,
        "avg_vision": 0,
        "avg_dragons": 0,
        "avg_barons": 0,
        "last_match": all_matches[0] if all_matches else None,
    }
