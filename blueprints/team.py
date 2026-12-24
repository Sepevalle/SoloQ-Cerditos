import time
from datetime import datetime, timezone

from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for

import config.settings as settings
from services.team_service import (
    TeamRefreshInProgress,
    build_team_dashboard,
    is_team_refreshing,
    save_team_logo,
)


team_bp = Blueprint("team", __name__)


@team_bp.route("/")
def equipo():
    """Pestana de seguimiento del rendimiento colectivo del equipo."""
    dashboard = dict(build_team_dashboard())
    last_updated = dashboard.get("last_updated")
    can_refresh, _seconds_remaining, time_remaining = _team_refresh_status(last_updated)
    refreshing = is_team_refreshing()
    if last_updated:
        last_updated_text = _format_team_update(last_updated)
    elif dashboard.get("has_snapshot"):
        last_updated_text = "Fecha no disponible"
    else:
        last_updated_text = "Sin cálculo previo"
    dashboard.update(
        can_refresh=can_refresh and not dashboard.get("missing_roster") and not refreshing,
        refreshing=refreshing,
        time_remaining=time_remaining,
        last_updated_text=last_updated_text,
        is_stale=bool(
            dashboard.get("has_snapshot") and (not last_updated or not can_refresh)
        ),
    )
    return render_template(
        "equipo.html",
        dashboard=dashboard,
        ddragon_version=settings.DDRAGON_VERSION,
        has_player_data=True,
    )


@team_bp.route("/actualizar", methods=["POST"])
def actualizar():
    """Recalcula y persiste bajo demanda las partidas del equipo."""
    if is_team_refreshing():
        flash("Ya hay una actualización de los datos del equipo en curso.", "warning")
        return redirect(url_for("team.equipo"))

    dashboard = build_team_dashboard()
    if dashboard.get("missing_roster"):
        flash("Se necesitan cinco cuentas titulares válidas para actualizar los datos del equipo.", "warning")
        return redirect(url_for("team.equipo"))

    can_refresh, _seconds_remaining, time_remaining = _team_refresh_status(
        dashboard.get("last_updated")
    )
    if not can_refresh:
        flash(
            f"Los datos del equipo se actualizaron recientemente. Espera {time_remaining} antes de volver a solicitarlos.",
            "warning",
        )
        return redirect(url_for("team.equipo"))

    try:
        build_team_dashboard(force_refresh=True)
    except TeamRefreshInProgress:
        flash("Ya hay una actualización de los datos del equipo en curso.", "warning")
    except Exception:
        current_app.logger.exception("Error actualizando los datos del equipo")
        flash("No se pudieron actualizar los datos del equipo. Inténtalo de nuevo más tarde.", "danger")
    else:
        flash("Los datos del equipo se han actualizado correctamente.", "success")

    return redirect(url_for("team.equipo"))


@team_bp.route("/logo", methods=["POST"])
def subir_logo():
    """Sube el PNG del logo del equipo."""
    ok, message = save_team_logo(request.files.get("team_logo"))
    flash(message, "success" if ok else "danger")
    return redirect(url_for("team.equipo"))


def _team_refresh_status(last_updated):
    if not last_updated:
        return True, 0, "0s"

    remaining = max(
        0,
        int(settings.GLOBAL_STATS_UPDATE_INTERVAL - (time.time() - float(last_updated))),
    )
    if remaining == 0:
        return True, 0, "0s"

    hours, remainder = divmod(remaining, 3600)
    minutes, seconds = divmod(remainder, 60)
    parts = []
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if seconds or not parts:
        parts.append(f"{seconds}s")
    return False, remaining, " ".join(parts)


def _format_team_update(timestamp):
    if not timestamp:
        return "Sin cálculo previo"
    return datetime.fromtimestamp(
        float(timestamp), tz=timezone.utc
    ).astimezone(settings.TARGET_TIMEZONE).strftime("%d/%m/%Y %H:%M")
