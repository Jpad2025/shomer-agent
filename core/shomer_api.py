"""
Cliente hacia las APIs de Shomer (:8000 / :8001).
GET: lectura de estado.
POST: acciones autorizadas (block, unblock, reload, scan).
"""
import os
import logging
import requests
import sqlite3 as _sq
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

log = logging.getLogger("shomer-api")

SHOMER_BASE = os.environ.get("SHOMER_URL", "http://127.0.0.1:8000")
SHOMER_USER = os.environ.get("SHOMER_USER", "admin")
SHOMER_PASS = os.environ.get("SHOMER_PASS", "")
INTEGRATION_KEY = os.environ.get("SHOMER_INTEGRATION_KEY", "")

_session_token: Optional[str] = None


def _login() -> Optional[str]:
    # 2 dic 2026 (auditoría de código): el fallback a /auth/token nunca se
    # alcanzaba -- /auth/login es la única ruta real del backend (prefijo
    # /auth en auth_api.py), siempre responde primero. Fallback muerto sin
    # impacto práctico, eliminado por claridad.
    global _session_token
    try:
        r = requests.post(f"{SHOMER_BASE}/auth/login",
                          json={"username": SHOMER_USER, "password": SHOMER_PASS},
                          timeout=5)
        if r.ok:
            data = r.json()
            _session_token = data.get("token") or data.get("access_token")
            if _session_token:
                return _session_token
    except Exception:
        pass
    return None


def _headers() -> dict:
    global _session_token
    if not _session_token:
        _login()
    h = {}
    if _session_token:
        h["Authorization"] = f"Bearer {_session_token}"
    if INTEGRATION_KEY:
        h["X-Shomer-Integration-Key"] = INTEGRATION_KEY
    return h


def _get(path: str) -> Optional[Dict[str, Any]]:
    global _session_token
    try:
        r = requests.get(f"{SHOMER_BASE}{path}", headers=_headers(), timeout=8)
        if r.status_code == 401:
            _login()
            r = requests.get(f"{SHOMER_BASE}{path}", headers=_headers(), timeout=8)
        if r.ok:
            return r.json()
    except Exception as e:
        log.debug("GET %s error: %s", path, e)
    return None


def _post(path: str, data: dict = None) -> tuple[bool, Any]:
    global _session_token
    try:
        r = requests.post(f"{SHOMER_BASE}{path}", json=data or {},
                          headers=_headers(), timeout=10)
        if r.status_code == 401:
            _login()
            r = requests.post(f"{SHOMER_BASE}{path}", json=data or {},
                              headers=_headers(), timeout=10)
        try:
            body = r.json()
        except Exception:
            body = r.text
        return r.ok, body
    except Exception as e:
        log.warning("POST %s error: %s", path, e)
        return False, str(e)


def _patch(path: str, data: dict = None) -> tuple[bool, Any]:
    global _session_token
    try:
        r = requests.patch(f"{SHOMER_BASE}{path}", json=data or {},
                           headers=_headers(), timeout=10)
        if r.status_code == 401:
            _login()
            r = requests.patch(f"{SHOMER_BASE}{path}", json=data or {},
                               headers=_headers(), timeout=10)
        try:
            body = r.json()
        except Exception:
            body = r.text
        return r.ok, body
    except Exception as e:
        log.warning("PATCH %s error: %s", path, e)
        return False, str(e)


# ── Lecturas ──────────────────────────────────────────────────────────────────

def get_guardian_nodes():
    data = _get("/nodes")
    if isinstance(data, dict):
        return data.get("nodes", [])
    return data if isinstance(data, list) else []

def get_server_metrics():
    return _get("/api/server-metrics")

def get_wan_status():
    return _get("/api/wan-status")

def get_wan_hotel_historial(horas: int = 24):
    """Resumen de las lecturas registradas del internet de los huéspedes.

    `lecturas: 0` significa que NADIE midió, no que todo estuviera bien:
    quien lo lea tiene que decirlo así en vez de dar por bueno el silencio.
    """
    return _get("/api/wan-hotel/historial?horas=%d" % int(horas))

def get_wan_hotel():
    """Internet REAL del hotel, medido desde el gateway (no desde el servidor).

    Que el servidor Shomer navegue no prueba que el hotel navegue: los huéspedes
    salen por otras VLAN y por el hotspot, y la regla de bloqueo de Hunter actúa
    sobre el tráfico que atraviesa el router, o sea el de ellos.
    """
    return _get("/api/wan-hotel") or {}

def get_hunter_alerts(limit: int = 10):
    """Combina stats + historial reciente de Hunter (no hay endpoint /alerts dedicado).

    16 sep 2026: "cuántos ataques ha detenido Shomer" no lo responde ni
    alerts_today (solo hoy) ni active_blocks (solo lo que sigue bloqueado
    ahora, excluye lo ya liberado solo) -- se agrega el total histórico real
    (total_blocks_historico), que sí cuenta cada bloqueo que hubo alguna vez.
    """
    stats = _get("/remedies/stats") or {}
    history = _get(f"/remedies/history?limit={limit}") or {}
    return {
        "alerts_today": stats.get("alerts_today", 0),
        "active_blocks": stats.get("active_blocks", 0),
        "total_blocks_historico": stats.get("total_blocks_historico", 0),
        "pipeline_ok": stats.get("pipeline_ok"),
        "recent_blocks": (history.get("history") or [])[:limit],
    }

def check_ip_hunter(ip: str) -> dict:
    """Estado real de UNA IP puntual contra Hunter -- si está bloqueada AHORA
    y su historial real de bloqueos/motivo, no la lista completa cruda.

    17 sep 2026: verificado en producción -- preguntar "el hunter bloqueó la
    8.8.8.8, es una amenaza real?" contestó "sí, amenaza real" con el mismo
    nivel de certeza que un bloqueo confirmado, cuando: (a) esa IP NO está
    bloqueada ahora mismo (se liberó sola hace días), y (b) el propio
    registro real la clasifica como riesgo 'medio' con acción 'confirmar en
    panel', no como amenaza confirmada. No existía ninguna tool para
    consultar el historial real de UNA ip -- el modelo respondió sin datos
    en vez de decir que no tenía forma de verificarlo."""
    # 2 dic 2026 (auditoría de código): llamaba a /remedies/check_blocked,
    # que nunca existió en el backend (404 -- _get() lo traga y devuelve
    # None) -- "bloqueada_ahora"/"es_ip_externa" siempre salían null,
    # exactamente en la tool creada para evitar repetir el incidente del
    # 17 sep (afirmar "amenaza real" sin verificar). La ruta real es
    # GET /remedies/is_blocked/{ip} -- los campos "blocked"/"external"
    # que ya leía esta función coinciden exacto con esa respuesta real.
    actual = _get(f"/remedies/is_blocked/{ip}") or {}
    historial_completo = _get("/remedies/history?limit=1000") or {}
    coincidencias = [
        h for h in (historial_completo.get("history") or [])
        if h.get("ip") == ip
    ]
    return {
        "ip": ip,
        "bloqueada_ahora": actual.get("blocked"),
        "es_ip_externa": actual.get("external"),
        "veces_bloqueada_historico": len(coincidencias),
        "ultimos_bloqueos": coincidencias[:3],
    }


def get_panel_users() -> list:
    """Usuarios reales con acceso al panel Shomer (login web), con su rol
    (admin/operator). 17 sep 2026: nunca se exponía al chat -- "quién tiene
    acceso al panel" no tenía forma de responderse con datos reales."""
    data = _get("/auth/users")
    if isinstance(data, dict):
        return data.get("users", [])
    return []


def get_health():
    return _get("/health")

def get_blocked_ips() -> Optional[list]:
    data = _get("/remedies/blocked")
    if isinstance(data, dict):
        return data.get("blocked", [])
    return data if isinstance(data, list) else None

def get_pipeline_health():
    return _get("/remedies/pipeline/health")

def get_backup_health():
    return _get("/backups/health")

def get_mac_reconcile_recent(hours: int = 24) -> list:
    """Cambios de IP-por-MAC aplicados por network_monitor en las últimas N horas."""
    DB = "file:/storage/db/network_monitor.db?mode=ro&immutable=1"
    try:
        con = _sq.connect(DB, uri=True)
        con.row_factory = _sq.Row
        try:
            rows = con.execute(
                "SELECT ts, fuente, name, mac, ip_vieja, ip_nueva FROM mac_reconcile_log "
                "WHERE datetime(ts) >= datetime('now', ?) ORDER BY ts DESC",
                (f"-{int(hours)} hours",),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            con.close()
    except Exception:
        return []


def get_blocked_recent(hours: int = 24) -> list:
    """IPs bloqueadas por Hunter en las últimas N horas (subconjunto de
    get_blocked_ips(), filtrado por blocked_at)."""
    blocked = get_blocked_ips() or []
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    recientes = []
    for b in blocked:
        try:
            ts = datetime.fromisoformat((b.get("blocked_at") or "").replace("Z", "+00:00"))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            if ts >= cutoff:
                recientes.append(b)
        except Exception:
            continue
    return recientes


def get_backup_devices() -> list:
    DB = "file:/storage/db/network_monitor.db?mode=ro&immutable=1"
    try:
        con = _sq.connect(DB, uri=True)
        con.row_factory = _sq.Row
        try:
            rows = con.execute(
                "SELECT id, name, ip, device_type, last_backup_at, last_status, is_active, schedule_enabled "
                "FROM backup_devices WHERE is_active=1"
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            con.close()
    except Exception:
        return []


def get_last_b2_sync() -> str | None:
    """Última vez que Protector sincronizó backups a la nube (B2), guardado
    por network_monitor cuando el sync programado o manual termina OK."""
    DB = "file:/storage/db/network_monitor.db?mode=ro&immutable=1"
    try:
        con = _sq.connect(DB, uri=True)
        try:
            row = con.execute(
                "SELECT value FROM system_state WHERE key='protector.last_b2_sync_at'"
            ).fetchone()
            return row[0] if row else None
        finally:
            con.close()
    except Exception:
        return None


def get_last_inventory_scan() -> dict | None:
    """Metadatos del último inventario (snapshot) hecho por Tracker."""
    DB = "file:/storage/db/inventory.db?mode=ro&immutable=1"
    try:
        con = _sq.connect(DB, uri=True)
        con.row_factory = _sq.Row
        try:
            row = con.execute(
                "SELECT name, created_at, asset_count FROM inventory_snapshots "
                "ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
            return dict(row) if row else None
        finally:
            con.close()
    except Exception:
        return None


# ── Acciones Hunter ───────────────────────────────────────────────────────────

def block_ip(ip: str, reason: str = "manual-agente") -> tuple[bool, str]:
    ok, body = _post("/remedies/block", {"ip": ip, "reason": reason})
    msg = body.get("message", str(body)) if isinstance(body, dict) else str(body)
    return ok, msg

def unblock_ip(ip: str) -> tuple[bool, str]:
    ok, body = _post("/remedies/unblock", {"ip": ip})
    msg = body.get("message", str(body)) if isinstance(body, dict) else str(body)
    return ok, msg


def reboot_guardian_node(ip: str) -> tuple[bool, str]:
    """Reinicia un nodo via Guardian API (usa las credenciales SSH/SNMP ya configuradas).

    Timeout 40s (7 sep 2026, bug real encontrado probando AP CONTABILIDAD): el
    endpoint /reboot/{ip} prueba hasta 3 metodos SSH en cadena del lado del
    servidor (credenciales BD -> llave -> password de respaldo), cada uno con
    su propio timeout de 10s -- hasta 30s en el peor caso. Con 15s el cliente
    cortaba con "Read timed out" mientras el reinicio SI se ejecutaba de
    verdad del lado del servidor -- un tecnico veia un error falso sobre una
    accion que si funciono.
    """
    global _session_token
    try:
        r = requests.post(f"{SHOMER_BASE}/reboot/{ip}", headers=_headers(), timeout=40)
        if r.status_code == 401:
            _login()
            r = requests.post(f"{SHOMER_BASE}/reboot/{ip}", headers=_headers(), timeout=40)
        if r.status_code == 423:
            return False, "Modo mantenimiento activo — reinicio rechazado"
        if r.ok:
            return True, "Reinicio enviado correctamente vía Guardian"
        try:
            detail = r.json().get("detail", f"Error {r.status_code}")
        except Exception:
            detail = f"Error {r.status_code}"
        return False, detail
    except Exception as e:
        return False, str(e)


def reload_rules() -> tuple[bool, str]:
    ok, body = _post("/remedies/rules/reload")
    msg = body.get("message", str(body)) if isinstance(body, dict) else str(body)
    return ok, msg


# ── Acciones Tracker ──────────────────────────────────────────────────────────

def trigger_scan(scan_type: str = "quick") -> tuple[bool, str]:
    """scan_type: 'quick' o 'deep'"""
    ok, body = _post(f"/inventory/scan/{scan_type}")
    msg = body.get("message", str(body)) if isinstance(body, dict) else str(body)
    return ok, msg


def get_tracker_summary() -> dict:
    """Resumen de Tracker: total equipos, últimas IPs descubiertas, estado último scan."""
    DB = "file:/storage/db/inventory.db?mode=ro&immutable=1"
    try:
        con = _sq.connect(DB, timeout=5, uri=True)
        try:
            total = con.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
            # 7 sep 2026: el escaneo profundo llena os_detected (autodetectado
            # por nmap), no os_family (campo manual/editable, casi siempre
            # vacío en la práctica) -- el panel web ya prioriza
            # os_name||os_detected||os_family correctamente (inventory.html),
            # pero este resumen solo leía os_family y por eso siempre
            # mostraba "Desconocido" aunque el scan sí hubiera detectado el
            # SO real de la mayoría de los equipos.
            os_col = "COALESCE(NULLIF(os_name, ''), NULLIF(os_detected, ''), NULLIF(os_family, ''))"
            recent = con.execute(
                f"SELECT ip, hostname, vendor, {os_col} AS os_real, last_seen "
                "FROM assets ORDER BY last_seen DESC LIMIT 5"
            ).fetchall()
            # Distribución por tipo de OS. NULL y '' son grupos SQL distintos
            # -- sin el COALESCE, "Desconocido" aparecía duplicado con
            # conteos separados (71 y 1 reales, visto en producción) en vez
            # de sumarse en una sola fila.
            os_dist = con.execute(
                f"SELECT COALESCE({os_col}, 'Desconocido') AS os_group, COUNT(*) "
                "FROM assets GROUP BY os_group ORDER BY COUNT(*) DESC LIMIT 5"
            ).fetchall()
            return {
                "total_devices": total,
                "recent": [
                    {"ip": r[0], "hostname": r[1] or "?", "vendor": r[2] or "?",
                     "os": r[3] or "?", "last_seen": r[4]}
                    for r in recent
                ],
                "os_distribution": [{"os": r[0] or "Desconocido", "count": r[1]} for r in os_dist],
            }
        finally:
            con.close()
    except Exception as e:
        return {"error": str(e)}


def get_device_profile(identificador: str) -> dict:
    """Perfil completo de Tracker para un equipo — por IP exacta o nombre (LIKE).
    Para el modo investigación: trae todo el detalle real, no un resumen."""
    DB = "file:/storage/db/inventory.db?mode=ro&immutable=1"
    try:
        con = _sq.connect(DB, timeout=5, uri=True)
        try:
            row = con.execute(
                "SELECT ip, hostname, vendor, asset_type, os_family, os_version, cpu, ram, "
                "storage_cap, serial_number, firmware_version, location, asset_model, "
                "software_list, last_seen, status_audit, internal_notes "
                "FROM assets WHERE ip = ? LIMIT 1",
                (identificador,),
            ).fetchone()
            if not row:
                row = con.execute(
                    "SELECT ip, hostname, vendor, asset_type, os_family, os_version, cpu, ram, "
                    "storage_cap, serial_number, firmware_version, location, asset_model, "
                    "software_list, last_seen, status_audit, internal_notes "
                    "FROM assets WHERE hostname LIKE ? LIMIT 1",
                    (f"%{identificador}%",),
                ).fetchone()
            if not row:
                return {}
            keys = (
                "ip", "hostname", "vendor", "asset_type", "os_family", "os_version", "cpu", "ram",
                "storage_cap", "serial_number", "firmware_version", "location", "asset_model",
                "software_list", "last_seen", "status_audit", "internal_notes",
            )
            return {k: v for k, v in zip(keys, row) if v not in (None, "")}
        finally:
            con.close()
    except Exception as e:
        log.debug("get_device_profile: %s", e)
        return {}


def get_recent_events(limit: int = 10) -> dict:
    """Últimos eventos reales (Guardian + Inframonitor).

    16 sep 2026: apuntaba a "event_log" con columnas "node_ip"/"details" que
    nunca existieron (las reales de esa tabla son ip_address/description) --
    daba un error de SQL crudo al chat. Peor: "event_log" está vacía desde
    siempre (0 filas) -- ya no es donde se guardan los eventos, quedó
    reemplazada por "status_events" (la misma fuente canónica que usa
    memoria_central.py), que sí tiene historial real."""
    DB = "file:/storage/db/network_monitor.db?mode=ro&immutable=1"
    try:
        con = _sq.connect(DB, timeout=5, uri=True)
        con.row_factory = _sq.Row
        try:
            rows = con.execute(
                "SELECT id, source, ip, name, event_type_calc AS event_type, "
                "reason AS details, ts AS created_at FROM ("
                "  SELECT *, prev_status || '→' || status AS event_type_calc "
                "  FROM status_events"
                ") ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return {
                "events": [dict(r) for r in rows],
                "total": len(rows),
            }
        finally:
            con.close()
    except Exception as e:
        return {"error": str(e)}


def get_top_fallas(dias: int = 30, limit: int = 10) -> dict:
    """Ranking real de qué equipo se ha caído MÁS veces, contando eventos
    reales de status_events -- no confundir con chronic_tickets (que solo
    dice si un problema sigue abierto, no cuántas veces pasó).

    16 sep 2026: verificado en producción -- preguntar "cuál es el equipo
    que más se ha caído" contestaba con el ticket crónico más VIEJO (más
    días abierto), no el que más veces cayó. El peor real (Terminal
    Ingenico .136, 40 caídas en 30 días) ni se mencionaba, porque no existía
    ninguna tool que contara caídas -- solo tickets abiertos/cerrados."""
    DB = "file:/storage/db/network_monitor.db?mode=ro&immutable=1"
    try:
        con = _sq.connect(DB, timeout=5, uri=True)
        con.row_factory = _sq.Row
        try:
            rows = con.execute(
                "SELECT name, ip, COUNT(*) AS caidas FROM status_events "
                "WHERE status='offline' AND ts >= datetime('now', ?) "
                "GROUP BY name, ip ORDER BY caidas DESC LIMIT ?",
                (f"-{int(dias)} days", limit),
            ).fetchall()
            return {
                "periodo_dias": dias,
                "equipos": [dict(r) for r in rows],
                "total": len(rows),
            }
        finally:
            con.close()
    except Exception as e:
        return {"error": str(e)}


def get_server_logs(service: str = "guardian", lines: int = 30) -> dict:
    """Últimas N líneas del log de un servicio Shomer vía SSH al host."""
    import subprocess, shutil
    unit_map = {
        "guardian": "shomer-guardian",
        "tools":    "shomer-tools",
        "nginx":    "nginx",
        "suricata": "suricata",
    }
    unit = unit_map.get(service.lower(), "shomer-guardian")
    key  = "/app/data/agent_restart_key"
    host = "127.0.0.1"

    # Primero intentar journalctl directo (por si corre fuera de container)
    jctl = shutil.which("journalctl")
    if jctl:
        try:
            r = subprocess.run(
                [jctl, "-u", unit, "-n", str(lines), "--no-pager", "--output=short"],
                capture_output=True, text=True, timeout=10,
            )
            output = (r.stdout or r.stderr).strip()
            return {"service": unit, "lines": output.splitlines()[-lines:], "ok": True}
        except Exception:
            pass

    # Fallback: SSH al host con la llave del agente
    ssh = shutil.which("ssh")
    if not ssh:
        return {"service": unit, "error": "ssh no disponible en el container", "ok": False}
    import os as _os
    ssh_user = _os.environ.get("HOST_SSH_USER", "usb_admin")
    try:
        r = subprocess.run(
            [ssh, "-i", key, "-o", "StrictHostKeyChecking=no",
             "-o", "UserKnownHostsFile=/dev/null",
             f"{ssh_user}@{host}",
             f"journalctl -u {unit} -n {lines} --no-pager --output=short 2>&1"],
            capture_output=True, text=True, timeout=15,
        )
        output = (r.stdout or r.stderr).strip()
        if output:
            return {"service": unit, "lines": output.splitlines()[-lines:], "ok": True}
        return {"service": unit, "error": "sin output del host", "ok": False}
    except Exception as e:
        return {"service": unit, "error": str(e), "ok": False}


# ── Disco ─────────────────────────────────────────────────────────────────────

def get_disk_usage() -> dict:
    """Disco del host vía API (ve todas las particiones reales)."""
    data = _get("/api/disk-partitions")
    if data and data.get("success") and data.get("partitions"):
        return {"ok": True, "partitions": data["partitions"]}
    return {"ok": False, "error": "No se pudo leer disco"}


# ── WAN desde firewall ────────────────────────────────────────────────────────

def ping_from_firewall(firewall_ip, firewall_user, firewall_pass, target="8.8.8.8") -> bool:
    import subprocess, shutil
    sshpass = shutil.which("sshpass")
    if not sshpass:
        return True
    try:
        cmd = [sshpass, "-p", firewall_pass, "ssh",
               "-o", "ConnectTimeout=6", "-o", "StrictHostKeyChecking=no",
               "-o", "UserKnownHostsFile=/dev/null",
               f"{firewall_user}@{firewall_ip}",
               f"ping -c 1 -W 3 {target} >/dev/null 2>&1 && echo yes || echo no"]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=12)
        return "yes" in r.stdout
    except Exception:
        return True


# ── Modo mantenimiento (Redis directo — bot tiene network_mode:host) ──────────

def _redis():
    try:
        import redis as _redis_lib
        r = _redis_lib.Redis(host="127.0.0.1", port=6379, db=0, decode_responses=True)
        r.ping()
        return r
    except Exception:
        return None

def get_maintenance() -> bool:
    r = _redis()
    return bool(r and r.get("shomer_maintenance") == "1")

def set_maintenance(on: bool) -> bool:
    """Activa/desactiva vía API Guardian (Redis + Telegram al chat configurado)."""
    path = "/maintenance/on" if on else "/maintenance/off"
    ok, _body = _post(path)
    if ok:
        return True
    r = _redis()
    if not r:
        return False
    if on:
        r.set("shomer_maintenance", "1")
    else:
        r.delete("shomer_maintenance")
    return True

def log_ia_action(engine: str, msg: str, action_type: str = "auto") -> None:
    """Registra acción IA / espejo Telegram en Redis noc:ia_log para display NOC (máx 25)."""
    from datetime import datetime
    import json as _json
    r = _redis()
    if not r:
        return
    try:
        try:
            from zoneinfo import ZoneInfo
            now = datetime.now(ZoneInfo("America/Bogota"))
        except Exception:
            now = datetime.utcnow()
        entry = _json.dumps({
            "at": now.strftime("%H:%M:%S"),
            "engine": engine,
            "msg": str(msg).strip()[:140],
            "type": action_type,
        }, ensure_ascii=False)
        r.lpush("noc:ia_log", entry)
        r.ltrim("noc:ia_log", 0, 24)
    except Exception:
        pass

def get_interfaces() -> list:
    """Estado de interfaces de red del host vía /proc (funciona sin comando 'ip')."""
    import os
    ifaces = []
    try:
        net_dir = "/sys/class/net"
        for name in sorted(os.listdir(net_dir)):
            if name == "lo":
                continue
            try:
                with open(f"{net_dir}/{name}/operstate") as f:
                    state = f.read().strip().upper()  # up, down, unknown → UP/DOWN/UNKNOWN
                ifaces.append({"name": name, "state": state})
            except Exception:
                ifaces.append({"name": name, "state": "UNKNOWN"})
    except Exception:
        pass
    return ifaces


def get_snmp_uptime(ip: str, community: str = "shomer2026") -> str | None:
    """Obtiene uptime vía SNMP (para EAPs sin SSH)."""
    import subprocess, shutil
    snmpget = shutil.which("snmpget")
    if not snmpget:
        return None
    try:
        r = subprocess.run(
            [snmpget, "-v2c", "-c", community, "-t", "5", "-r", "1",
             ip, "1.3.6.1.2.1.1.3.0"],
            capture_output=True, text=True, timeout=8
        )
        if r.returncode == 0 and "Timeticks" in r.stdout:
            # Formato: "Timeticks: (12345678) 1 day, 10:17:57.78"
            raw = r.stdout.strip()
            if ")" in raw:
                return raw.split(")", 1)[1].strip()
    except Exception:
        pass
    return None


def get_node_failures(ip: str) -> dict:
    """Retorna failures acumulados, último reboot, mantenimiento y racha offline
    de un nodo Guardian.

    Extendido 7 sep 2026 (integración Guardian → cerebro): además de failures/
    last_reboot ya usados en Fase 7, ahora incluye `en_mantenimiento`
    (global o por-nodo -- si está activo, cerebro NO debe tratar un offline
    como urgente, es intencional) y `offline_streak` (cuántos ciclos de
    poll lleva sin responder -- distingue una caída recién ocurrida de una
    crónica de semanas, algo que cerebro hoy no puede ver)."""
    r = _redis()
    if not r:
        return {}
    import time
    failures = int(r.get(f"failures:{ip}") or 0)
    last_raw = r.get(f"last_reboot:{ip}")
    last_reboot = int(last_raw) if last_raw else None
    last_reboot_ago = int(time.time()) - last_reboot if last_reboot else None
    en_mantenimiento = (
        r.get("shomer_maintenance") == "1" or r.get(f"node_maintenance:{ip}") == "1"
    )
    offline_streak = int(r.get(f"offline_streak:{ip}") or 0)
    return {
        "failures": failures,
        "last_reboot": last_reboot,
        "last_reboot_ago": last_reboot_ago,
        "en_mantenimiento": en_mantenimiento,
        "offline_streak": offline_streak,
    }


def get_last_status_reason(ip: str) -> dict:
    """Última razón real que Guardian calculó para el estado actual de un
    equipo (ver classify_health() en network_monitor) -- ej. 'ping 8.8.8.8
    falla', 'DNS no resuelve', 'rtt LAN 450ms'. Sin esto cerebro solo ve el
    evento crudo 'offline'/'degraded', no el motivo específico ya calculado
    por Guardian. Lectura directa de status_events, solo lectura."""
    import sqlite3 as _sqlite3
    DB = "/storage/db/network_monitor.db"
    try:
        conn = _sqlite3.connect(DB)
        conn.row_factory = _sqlite3.Row
        row = conn.execute(
            "SELECT status, reason, ts FROM status_events "
            "WHERE ip=? AND source='guardian' ORDER BY id DESC LIMIT 1",
            (ip,),
        ).fetchone()
        conn.close()
        if not row:
            return {}
        return {"status": row["status"], "reason": row["reason"], "ts": row["ts"]}
    except Exception:
        return {}


def get_last_reboot_attempt(ip: str) -> dict:
    """Resultado del intento de reinicio automático más reciente para esta IP
    (éxito/fallo, mensaje) -- lee la cola de eventos en vivo de Guardian
    (shomer_events en Redis, la misma que alimenta el panel de logs). Si el
    último intento falló por falta total de ruta de red, cerebro debería
    recomendar atención física en vez de sugerir reintentar por software --
    ver is_network_unreachable_error() en network_monitor."""
    r = _redis()
    if not r:
        return {}
    import json as _json
    try:
        raw_events = r.lrange("shomer_events", 0, 200)
    except Exception:
        return {}
    for raw in raw_events:
        try:
            ev = _json.loads(raw)
        except Exception:
            continue
        if ev.get("source") != "AUTO-REBOOT" or ip not in (ev.get("msg") or ""):
            continue
        msg = ev.get("msg") or ""
        sin_ruta = any(
            m in msg.lower()
            for m in ("no route to host", "connection timed out", "network is unreachable")
        )
        return {
            "ok": ev.get("level") != "error",
            "msg": msg,
            "ts": ev.get("ts"),
            "sin_ruta_de_red": sin_ruta,
        }
    return {}


# ── Config BD (system_state) ─────────────────────────────────────────────────

def get_config(key: str) -> Optional[str]:
    """Lee un valor de system_state en network_monitor.db."""
    DB = "file:/storage/db/network_monitor.db?mode=ro"
    try:
        con = _sq.connect(DB, timeout=5, uri=True)
        try:
            row = con.execute(
                "SELECT value FROM system_state WHERE key=? LIMIT 1", (key,)
            ).fetchone()
            return row[0] if row else None
        finally:
            con.close()
    except Exception:
        return None


def _config_bool(val) -> bool:
    if val is None:
        return False
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    try:
        import json as _json
        parsed = _json.loads(s)
        return parsed is True
    except Exception:
        return False


def get_hunter_autoblock() -> bool:
    return _config_bool(get_config("hunter.auto_block_enabled"))


def set_hunter_autoblock(enabled: bool) -> tuple[bool, str]:
    ok, body = _post("/config/system", {"hunter": {"auto_block_enabled": enabled}})
    if not ok:
        return False, str(body)
    if isinstance(body, dict) and not body.get("success", True):
        errs = body.get("errors") or []
        return False, ", ".join(errs) if errs else "error al guardar"
    return True, "ok"


def get_pc_credentials(ip: str) -> dict:
    """
    Devuelve credenciales SSH/WMI para un PC por IP.
    Prioridad: override_user/override_pass del activo → credenciales globales base.service_user/password.
    """
    user = password = None
    INVENTORY_DB = "file:/storage/db/inventory.db?mode=ro&immutable=1"
    try:
        con = _sq.connect(INVENTORY_DB, timeout=5, uri=True)
        try:
            row = con.execute(
                "SELECT override_user, override_pass FROM assets WHERE ip=? LIMIT 1", (ip,)
            ).fetchone()
            if row:
                user = row[0] or None
                password = row[1] or None
        finally:
            con.close()
    except Exception:
        pass
    # Fallback a credenciales globales de servicio
    if not user:
        user = get_config("base.service_user") or ""
    if not password:
        password = get_config("base.service_password") or ""
    return {"user": user, "password": password, "source": "override" if (user and password) else "global"}


def _mirror_nic_ip(iface: str) -> Optional[str]:
    """Retorna la IP asignada a la interfaz espejo, o None si no tiene."""
    import subprocess
    try:
        r = subprocess.run(
            ["ip", "-br", "addr", "show", iface],
            capture_output=True, text=True, timeout=5
        )
        parts = r.stdout.strip().split()
        return parts[2] if len(parts) >= 3 else None
    except Exception:
        return None


def run_install_check() -> dict:
    """
    Ejecuta todos los checks de verificación post-instalación.
    Retorna dict con results[], total, ok, warnings, site_name.
    """
    results = []

    def _add(label: str, ok: bool, detail: str = "", warn_if_not_ok: bool = True):
        results.append({"label": label, "ok": ok,
                        "warn": (not ok) if warn_if_not_ok else False,
                        "detail": detail})

    # 1. Core + Redis
    health = get_health()
    core_ok = health is not None
    redis_ok = (health or {}).get("redis") == "ok"
    _add("Servicio Guardian (core)", core_ok,
         "activo" if core_ok else "sin respuesta — revisar shomer-guardian")
    _add("Redis (memoria de estado)", redis_ok,
         "activo" if redis_ok else "caído — Guardian no funciona sin Redis")

    # 2. Nombre del sitio
    site_name = get_config("base.site_name") or ""
    site_ok = bool(site_name and site_name.lower() not in ("shomer", "default", ""))
    _add("Nombre del sitio", site_ok,
         f'"{site_name}"' if site_ok else "no configurado — Setup → Nombre del sitio")

    # 3. Zona horaria
    tz = get_config("base.timezone") or ""
    tz_ok = bool(tz and tz not in ("UTC", "Etc/UTC", ""))
    _add("Zona horaria", tz_ok,
         tz if tz_ok else f"{'UTC — ' if tz else ''}configurar en Setup para hora local")

    # 4. Telegram (ya funciona si recibimos el comando)
    _add("Telegram", True, "funcionando")

    # 5. Nodos Guardian
    nodes = get_guardian_nodes() or []
    nodes_ok = len(nodes) > 0
    _add("Guardian — nodos monitoreados", nodes_ok,
         f"{len(nodes)} nodo(s)" if nodes_ok else "ninguno — agregar APs en Guardian → Dispositivos")

    # 6. Hunter firewall
    fw_ip = get_config("hunter.firewall_ip") or get_config("hunter.firewall_host") or ""
    fw_ok = bool(fw_ip)
    _add("Hunter — firewall configurado", fw_ok,
         f"IP: {fw_ip}" if fw_ok else "sin firewall — completar Paso 9")

    # 7. Hunter subredes internas
    subnets = get_config("hunter.subnets") or get_config("hunter.local_networks") or ""
    subnets_ok = bool(subnets)
    _add("Hunter — subredes internas", subnets_ok,
         subnets if subnets_ok else "no configuradas — riesgo de bloquear clientes reales")

    # 8. Suricata / pipeline (solo si Hunter habilitado)
    hunter_enabled = get_config("modules.hunter") in ("1", "true", "True")
    if hunter_enabled:
        pipeline = get_pipeline_health() or {}
        pipe_ok = pipeline.get("overall_ok", False)
        _add("Suricata — espejo activo", pipe_ok,
             "recibiendo tráfico" if pipe_ok else "sin tráfico — verificar SPAN en el switch")

    # 9. NIC espejo sin IP
    # 2 dic 2026 (auditoría de código): caía a "enp4s0" (nombre de una
    # máquina específica) cuando no había base.mirror_interface configurado
    # -- este mismo checklist corre durante /verificar en una instalación
    # NUEVA, justo cuando esa variable todavía puede no estar puesta, y
    # revisaba una interfaz que no existe en vez de decir honestamente que
    # falta configurar. Mismo fix ya aplicado en tools.py::get_network_interfaces.
    mirror_iface = get_config("base.mirror_interface")
    if not mirror_iface:
        _add("NIC espejo sin IP", False, "base.mirror_interface sin configurar")
    else:
        mirror_ip = _mirror_nic_ip(mirror_iface)
        mirror_clean = not mirror_ip or "/" not in (mirror_ip or "")
        _add(f"NIC espejo ({mirror_iface}) sin IP", mirror_clean,
             "correcto — sin IP" if mirror_clean else f"tiene IP {mirror_ip} — puede causar conflictos de red")

    # 10. Internet del servidor
    wan = get_wan_status() or {}
    wan_ok = wan.get("internet", False)
    _add("Internet del servidor Shomer", wan_ok,
         "activo" if wan_ok else "sin internet — Telegram y alertas afectados")

    # 11. Protector (solo si habilitado)
    protector_enabled = get_config("modules.protector") in ("1", "true", "True")
    if protector_enabled:
        backup_devs = get_backup_devices()
        prot_ok = len(backup_devs) > 0
        _add("Protector — equipos con backup", prot_ok,
             f"{len(backup_devs)} equipo(s)" if prot_ok else "ninguno — ¿el cliente tiene backup contratado?")

    ok_count = sum(1 for r in results if r["ok"])
    warn_count = sum(1 for r in results if r.get("warn"))
    return {
        "results": results,
        "total": len(results),
        "ok": ok_count,
        "warnings": warn_count,
        "site_name": site_name or "Sin nombre configurado",
    }


# ── Seguridad perimetral (firewall Hunter vía SSH) ────────────────────────────

def get_firewall_security_log() -> dict:
    """
    Lee log de drops y conteo de conexiones del firewall perimetral (OpenWrt/Linux)
    usando las credenciales hunter.firewall_* de system_state.
    """
    import subprocess, shutil, re as _re
    fw_ip   = get_config("hunter.firewall_ip") or get_config("hunter.firewall_host") or ""
    fw_user = get_config("hunter.firewall_user") or "root"
    fw_pass = get_config("hunter.firewall_pass") or ""
    if not fw_ip:
        return {"ok": False, "error": "firewall no configurado"}

    sshpass = shutil.which("sshpass")
    if not sshpass or not fw_pass:
        return {"ok": False, "error": "sin sshpass o credenciales SSH"}

    cmd_str = (
        "logread -l 200 2>/dev/null | grep -iE 'DROP|REJECT|blocked' | tail -100 ;"
        " echo '---CONN---' ;"
        " cat /proc/net/nf_conntrack 2>/dev/null | wc -l || echo 0"
    )
    try:
        r = subprocess.run(
            [sshpass, "-p", fw_pass, "ssh",
             "-o", "ConnectTimeout=8", "-o", "StrictHostKeyChecking=no",
             "-o", "UserKnownHostsFile=/dev/null",
             f"{fw_user}@{fw_ip}", cmd_str],
            capture_output=True, text=True, timeout=18,
        )
        out = r.stdout or ""
        parts = out.split("---CONN---")
        log_lines = [l for l in parts[0].strip().splitlines() if l.strip()]
        try:
            conn_count = int(parts[1].strip().splitlines()[0]) if len(parts) > 1 else 0
        except Exception:
            conn_count = 0

        drop_ips: dict = {}
        for line in log_lines:
            m = _re.search(r'SRC=(\d{1,3}(?:\.\d{1,3}){3})', line, _re.IGNORECASE)
            if m:
                ip = m.group(1)
                drop_ips[ip] = drop_ips.get(ip, 0) + 1

        top = sorted(drop_ips.items(), key=lambda x: x[1], reverse=True)[:5]
        return {
            "ok": True,
            "fw_ip": fw_ip,
            "drop_count": len(log_lines),
            "conn_count": conn_count,
            "top_attackers": [{"ip": ip, "drops": n} for ip, n in top],
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ── Resumen LLM ───────────────────────────────────────────────────────────────

def get_infra_devices() -> list:
    """Lista equipos Inframonitor con estado ICMP, TCP y SNMP."""
    return get_infra_snapshot().get("devices", [])


def find_infra_device_by_ip(ip: str) -> Optional[dict]:
    ip = (ip or "").strip()
    for d in get_infra_devices():
        if d.get("ip") == ip:
            return d
    return None


def _normalizar_texto(s: str) -> str:
    """Sin acentos y en minúsculas -- 'recepcion' debe encontrar 'Recepción'."""
    import unicodedata
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()


_PALABRAS_VACIAS = frozenset({
    "de", "del", "la", "el", "los", "las", "que", "con", "sin", "en", "un", "una",
    "esta", "esta", "como", "pasa", "hay", "tiene", "impresora", "equipo",
})


def find_infra_devices_by_query(query: str) -> list:
    """Busca equipos por nombre o ubicación (16 sep 2026: no existía ninguna
    forma de resolver 'impresora de recepción' a una IP -- todas las tools
    de detalle piden la IP de entrada, así que el LLM tenía que adivinar
    cuál de la lista completa era la correcta. Con 4 impresoras reales
    (recepción, cocina, 2 Bixolon) adivinó mal: preguntaron por la de
    recepción y contestó con el estado de la Bixolon .243. Esta función es
    la búsqueda real que faltaba, insensible a acentos y mayúsculas.

    Coincide por palabra, no por la frase completa: "impresora de recepcion"
    no aparece literal en "IMP Recepción" (está abreviado a IMP), así que se
    parte la consulta en palabras significativas y alcanza con que UNA
    coincida -- "recepcion" sola ya es señal suficiente para no confundir
    con la Bixolon.

    16 sep 2026: con 2+ equipos que comparten una palabra ("Terminal pago
    Ingenico .136" y "...143"), el match por "cualquier palabra coincide"
    los devolvía en el orden crudo de get_infra_devices(), sin distinguir
    cuál es más específico. Verificado en producción: preguntar por
    "terminal ingenico 143" devolvía ambos y el modelo contestaba con datos
    del .136 -- el número exacto que sí distingue a los equipos (143) se
    perdía en el empate. Ahora se ordena por CANTIDAD de palabras que
    coinciden, así el que además matchea "143" queda primero."""
    q = _normalizar_texto(query)
    if not q:
        return []
    palabras = [p for p in q.split() if len(p) >= 3 and p not in _PALABRAS_VACIAS]
    if not palabras:
        palabras = q.split()
    puntuados = []
    for d in get_infra_devices():
        campo = _normalizar_texto(f"{d.get('name','')} {d.get('location','')}")
        score = sum(1 for p in palabras if p in campo)
        if score > 0:
            puntuados.append((score, d))
    puntuados.sort(key=lambda x: x[0], reverse=True)
    return [d for _, d in puntuados]


def edit_infra_device(device_id: int, *, name: str = None,
                       device_type: str = None, location: str = None) -> tuple[bool, Any]:
    """Editar nombre/tipo/ubicación de un equipo Inframonitor ya existente
    (pedido Juan Pablo 3 sep 2026: poder marcar criticidad de negocio -- Tarea
    pendiente 2 opción 4 -- también por Telegram, no solo desde el panel)."""
    body = {}
    if name is not None:
        body["name"] = name
    if device_type is not None:
        body["device_type"] = device_type
    if location is not None:
        body["location"] = location
    if not body:
        return False, "Nada para actualizar"
    return _patch(f"/infra/devices/{device_id}", body)


def get_infra_snapshot() -> dict:
    """Equipos Infra + contador de caídas distintas en 24 h."""
    data = _get("/infra/devices") or {}
    return {
        "devices": data.get("devices", []),
        "outages_24h": data.get("outages_24h", 0),
        "poll_context": data.get("poll_context") or {},
        "last_blip": data.get("last_blip") or {},
        "pulse_enabled": data.get("pulse_enabled", False),
    }


def pulse_alert_ack(ip: str) -> bool:
    """Marca cooldown Pulse EWMA en servidor tras Telegram enviado."""
    ip = (ip or "").strip()
    if not ip:
        return False
    ok, _ = _post(f"/infra/pulse/{ip}/alerted", {})
    return bool(ok)


def get_infra_summary() -> dict:
    """Resumen compacto Infra para reportes y /salud."""
    snap = get_infra_snapshot()
    devs = snap.get("devices") or []
    off = [d for d in devs if d.get("status") == "offline"]
    by_type: Dict[str, int] = {}
    for d in devs:
        t = d.get("device_type") or "generic"
        by_type[t] = by_type.get(t, 0) + 1
    low_toner = [
        d for d in devs
        if d.get("device_type") in ("printer", "pos")
        and (d.get("printer") or {}).get("toner_pct") is not None
        and int((d.get("printer") or {}).get("toner_pct", 100)) <= 15
    ]
    return {
        "total": len(devs),
        "online": len(devs) - len(off),
        "offline": off,
        "outages_24h": snap.get("outages_24h", 0),
        "by_type": by_type,
        "low_toner": low_toner,
    }


def get_infra_snmp(ip: str) -> dict:
    """Datos SNMP de un equipo Inframonitor: modelo, uptime, interfaces."""
    return _get(f"/infra/snmp/{ip}") or {}


def get_infra_device(ip: str) -> dict:
    """Un equipo Infra por IP (estado, tóner, TCP, SNMP) o dict vacío."""
    ip = (ip or "").strip()
    if not ip:
        return {}
    for d in get_infra_devices():
        if d.get("ip") == ip:
            return d
    return {}


def get_topology_parents(ips: list) -> dict:
    """Switch/equipo padre REAL (descubierto por LLDP/SNMP, ver shomer_topology.py
    en network_monitor) para una lista de IPs. Lectura directa de network_links --
    misma máquina, solo lectura, mismo patrón que get_switch_port_errors().
    Devuelve {ip: {parent_ip, parent_name, parent_port}} solo para las IPs con
    enlace conocido. Usado por brain.py (6 sep 2026) para convertir 'cayeron
    juntos, probablemente el mismo switch' (coincidencia de tiempo) en
    'confirmado: mismo switch X' (hecho verificado) cuando el enlace existe."""
    import sqlite3 as _sqlite3
    DB = "/storage/db/network_monitor.db"
    ips = [ip for ip in (ips or []) if ip]
    if not ips:
        return {}
    result: dict = {}
    try:
        conn = _sqlite3.connect(DB)
        conn.row_factory = _sqlite3.Row
        placeholders = ",".join("?" * len(ips))
        rows = conn.execute(
            f"SELECT child_ip, parent_ip, parent_name, parent_port "
            f"FROM network_links WHERE child_ip IN ({placeholders})",
            ips,
        ).fetchall()
        conn.close()
        for r in rows:
            result[r["child_ip"]] = {
                "parent_ip": r["parent_ip"],
                "parent_name": r["parent_name"] or r["parent_ip"],
                "parent_port": r["parent_port"] or "",
            }
    except Exception as e:
        log.debug("get_topology_parents error: %s", e)
    return result


def get_recent_ip_change(ip: str, hours: int = 6) -> dict:
    """¿Esta IP cambió recientemente por reconciliación MAC (shomer_mac_reconcile.py
    en network_monitor)? Si un equipo aparece 'offline' pero en realidad solo cambió
    de IP (DHCP/reconfiguración), esto evita que el cerebro lo trate como una falla
    real. Lectura directa de mac_reconcile_log -- mismo patrón que las demás
    funciones de topología/errores de puerto."""
    import sqlite3 as _sqlite3
    ip = (ip or "").strip()
    if not ip:
        return {}
    DB = "/storage/db/network_monitor.db"
    try:
        conn = _sqlite3.connect(DB)
        conn.row_factory = _sqlite3.Row
        row = conn.execute(
            "SELECT name, mac, ip_vieja, ip_nueva, ts FROM mac_reconcile_log "
            "WHERE ip_vieja = ? AND ts >= datetime('now', ?) "
            "ORDER BY ts DESC LIMIT 1",
            (ip, f"-{hours} hours"),
        ).fetchone()
        conn.close()
        if row:
            return dict(row)
    except Exception as e:
        log.debug("get_recent_ip_change error: %s", e)
    return {}


def get_hunter_incidents(ips: list) -> list:
    """Incidentes de Hunter (IDS/Suricata) actualmente ABIERTOS sobre IPs
    INTERNAS específicas -- distinto del ruido de IPs externas de mala
    reputación (ese es la mayoría de los 108 incidentes vistos en la auditoría
    del 6 sep 2026). Sin ventana de tiempo a propósito: los incidentes de
    Hunter quedan abiertos indefinidamente en la práctica (ninguno se
    reconoce/cierra hoy, confirmado en esa misma auditoría -- el más viejo
    lleva desde junio) -- filtrar por 'reciente' descartaría exactamente los
    casos reales. Lo que importa es si SIGUE abierto ahora, no cuándo abrió."""
    import sqlite3 as _sqlite3
    ips = [ip for ip in (ips or []) if ip]
    if not ips:
        return []
    DB = "/storage/db/network_monitor.db"
    out: list = []
    try:
        conn = _sqlite3.connect(DB)
        conn.row_factory = _sqlite3.Row
        placeholders = ",".join("?" * len(ips))
        rows = conn.execute(
            f"SELECT ip, alert_signature, severity, opened_at FROM incidents "
            f"WHERE ip IN ({placeholders}) AND closed_at IS NULL "
            f"ORDER BY opened_at DESC",
            ips,
        ).fetchall()
        conn.close()
        out = [dict(r) for r in rows]
    except Exception as e:
        log.debug("get_hunter_incidents error: %s", e)
    return out


def get_pending_audit_findings(ips: list) -> list:
    """Hallazgos de auditoría de red PENDIENTES y de severidad alta/crítica
    (ej. 'RDP expuesto', 'VNC expuesto') para IPs específicas -- si un equipo del
    cluster ya tenía un riesgo conocido documentado, es contexto real relevante
    para el diagnóstico, no un dato nuevo que el cerebro deba redescubrir."""
    import sqlite3 as _sqlite3
    ips = [ip for ip in (ips or []) if ip]
    if not ips:
        return []
    DB = "/storage/db/network_monitor.db"
    out: list = []
    try:
        conn = _sqlite3.connect(DB)
        conn.row_factory = _sqlite3.Row
        placeholders = ",".join("?" * len(ips))
        rows = conn.execute(
            f"SELECT ip, title, severity FROM network_audit_findings "
            f"WHERE ip IN ({placeholders}) AND finding_status='pendiente' "
            f"AND severity IN ('critico','alto') ORDER BY severity",
            ips,
        ).fetchall()
        conn.close()
        out = [dict(r) for r in rows]
    except Exception as e:
        log.debug("get_pending_audit_findings error: %s", e)
    return out


def close_stale_noise_incidents(days: int = 14) -> list[dict]:
    """Cierra automáticamente SOLO el ruido de internet confirmado y documentado
    (ver conocimiento_general.py, dominio siem_analisis: 'Bloqueo de IP externa
    con firma de escaneo genérico... ruido de fondo normal de internet') --
    IPs externas con firma 'Poor Reputation' que llevan `days` días abiertas
    sin que nadie las cierre. Decisión explícita de Juan Pablo (7 sep 2026):
    NUNCA cerrar automáticamente incidentes de IPs internas (192.168.x) ni
    firmas ambiguas/distintas -- esos siempre requieren revisión humana,
    solo este patrón específico está confirmado como seguro de auto-cerrar.

    Va por HTTP a Guardian (POST /incidents/close_stale_noise), NO por
    escritura directa a la BD -- /storage/db está montado SOLO-LECTURA en
    este contenedor a propósito (ver docker-compose.yml), precisamente para
    que el bot nunca pueda escribir la base de datos de Guardian sin pasar
    por su propia lógica de auditoría. Bug real encontrado el 7 sep 2026: la
    primera versión de esta función escribía SQL directo y fallaba en
    silencio con 'attempt to write a readonly database' -- devolvía lista
    vacía sin avisar del error real (log.debug no es visible a nivel
    WARNING). Corregido a pasar por la API, igual que block_ip/unblock_ip."""
    ok, body = _post(f"/incidents/close_stale_noise?days={int(days)}")
    if not ok:
        log.warning("close_stale_noise_incidents: fallo en la API -- %s", body)
        return []
    if isinstance(body, dict):
        return body.get("closed") or []
    return []


def get_switch_port_errors() -> list:
    """
    Lee contadores de errores SNMP por puerto de todos los switches/routers
    con SNMP activo en Inframonitor.
    Retorna lista de dicts:
      {ip, name, device_type, ports: [{name, oper, in_errors, out_errors, speed_mbps}]}
    Solo incluye dispositivos que tienen interfaces con datos de errores.
    """
    import sqlite3 as _sqlite3
    import json as _json
    DB = "/storage/db/network_monitor.db"
    results = []
    try:
        conn = _sqlite3.connect(DB)
        conn.row_factory = _sqlite3.Row
        rows = conn.execute("""
            SELECT d.ip, d.name, d.device_type, s.snmp_data
            FROM infra_devices d
            JOIN infra_status s ON s.ip = d.ip
            WHERE d.device_type IN ('switch', 'router')
              AND d.active = 1
              AND s.snmp_ok = 1
              AND s.snmp_data IS NOT NULL
              AND length(s.snmp_data) > 20
            ORDER BY s.checked_at DESC
        """).fetchall()
        conn.close()
        seen = set()
        for r in rows:
            if r["ip"] in seen:
                continue
            seen.add(r["ip"])
            try:
                sd = _json.loads(r["snmp_data"])
                ifaces = sd.get("interfaces", [])
                if not ifaces:
                    continue
                ports = []
                for i in ifaces:
                    ports.append({
                        "name":       i.get("name", "?"),
                        "oper":       i.get("oper", "unknown"),
                        "in_errors":  int(i.get("in_errors") or 0),
                        "out_errors": int(i.get("out_errors") or 0),
                        "speed_mbps": i.get("speed_mbps"),
                    })
                results.append({
                    "ip":          r["ip"],
                    "name":        r["name"],
                    "device_type": r["device_type"],
                    "ports":       ports,
                })
            except Exception:
                continue
    except Exception:
        pass
    return results


def get_suppressed_events(ips: list, days: int = 30) -> dict:
    """Eventos que Shomer DECIDIÓ NO avisar para esas IPs (eventos_filtrados).

    Las reglas de ruido (blip de gateway, caída masiva -- ver shomer_network_blip.py
    en network_monitor) suprimen a propósito transiciones que casi siempre son del
    propio sitio y no del equipo. Eso está bien para no inundar Telegram, pero deja
    al cerebro razonando sobre una parte muy chica de lo que realmente pasó: en
    Ópera, 30 días = 854 eventos avisados contra 7.592 suprimidos.

    Sin esto, un equipo al que se le callaron 200 caídas en el mes se ve idéntico a
    uno sano, y la conclusión sale mal por falta de contexto, no por mal criterio.

    Se devuelve AGREGADO y no evento por evento a propósito: inyectar 7.592 eventos
    en la bitácora ahogaría al cerebro y lo haría escalar por puro volumen -- justo
    el problema de costo/ruido que evita _should_escalate_to_llm().

    Lectura directa, solo lectura, misma máquina: mismo patrón que
    get_switch_port_errors() y get_topology_parents().

    Devuelve {ip: {"total": N, "por_motivo": {motivo: N}, "ultimo": ts}} solo para
    las IPs que tengan algo suprimido.
    """
    import sqlite3 as _sqlite3

    lista = [str(i).strip() for i in (ips or []) if str(i).strip()]
    if not lista:
        return {}
    DB = "/storage/db/network_monitor.db"
    out: Dict[str, dict] = {}
    try:
        conn = _sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=3)
        conn.row_factory = _sqlite3.Row
        marcas = ",".join("?" * len(lista))
        rows = conn.execute(
            f"""SELECT ip, motivo, COUNT(*) AS n, MAX(ts) AS ultimo
                FROM eventos_filtrados
                WHERE ip IN ({marcas}) AND ts > datetime('now', ?)
                GROUP BY ip, motivo""",
            (*lista, f"-{int(days)} days"),
        ).fetchall()
        conn.close()
    except Exception as e:
        log.debug("get_suppressed_events: %s", e)
        return {}

    for r in rows:
        reg = out.setdefault(r["ip"], {"total": 0, "por_motivo": {}, "ultimo": ""})
        reg["total"] += int(r["n"] or 0)
        reg["por_motivo"][r["motivo"] or "?"] = int(r["n"] or 0)
        if (r["ultimo"] or "") > reg["ultimo"]:
            reg["ultimo"] = r["ultimo"] or ""
    return out


def get_perfil_equipo(ip: str, days: int = 30) -> dict:
    """Cómo se comporta REALMENTE este equipo, según los hechos registrados.

    Es la diferencia entre una recomendación de manual y una de sitio:

        de manual: "inspeccionar el cableado y verificar la configuración VLAN"
        de sitio:  "este equipo cayó 41 veces en 30 días y vuelve solo en ~2
                    minutos: es intermitencia, no una caída puntual; el cable ya
                    se descarta y conviene revisar alimentación o el puerto"

    Nada de esto lo tiene que enseñar nadie: sale de lo que Shomer ya registró.
    Se construyó porque el contexto de aprendizaje que había dependía de que el
    técnico guardara soluciones a mano, y eso casi no ocurre — medido, 6 acciones
    en 3 meses y solo 2 de 4 equipos con algún dato.

    Devuelve {} si el equipo no tiene historial: sin hechos no se afirma nada.
    """
    import sqlite3 as _sqlite3

    ip = (ip or "").strip()
    if not ip:
        return {}
    DB = "/storage/db/network_monitor.db"
    try:
        conn = _sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=5)
        conn.row_factory = _sqlite3.Row
        filas = conn.execute(
            "SELECT ts, status FROM status_events "
            "WHERE ip = ? AND ts > datetime('now', ?) ORDER BY ts ASC",
            (ip, f"-{int(days)} days"),
        ).fetchall()
        conn.close()
    except Exception as e:
        log.debug("perfil de equipo %s: %s", ip, e)
        return {}

    if not filas:
        return {}

    from datetime import datetime as _dt

    caidas = 0
    recuperaciones: list = []
    ultimo_offline = None
    for f in filas:
        estado = (f["status"] or "").lower()
        try:
            momento = _dt.strptime((f["ts"] or "")[:19], "%Y-%m-%d %H:%M:%S")
        except Exception:
            continue
        if estado in ("offline", "no-internet"):
            caidas += 1
            ultimo_offline = momento
        elif estado == "online" and ultimo_offline:
            minutos = (momento - ultimo_offline).total_seconds() / 60
            if 0 < minutos < 1440:  # descarta cruces de día sin par real
                recuperaciones.append(minutos)
            ultimo_offline = None

    perfil: dict = {"caidas": caidas, "dias": int(days)}
    if recuperaciones:
        ordenadas = sorted(recuperaciones)
        mediana = ordenadas[len(ordenadas) // 2]
        perfil["recuperaciones"] = len(recuperaciones)
        perfil["recuperacion_tipica_min"] = round(mediana, 1)
        # Vuelve solo: se recupera rápido y de forma consistente, sin que nadie
        # haga nada. Eso descarta el cable suelto y apunta a intermitencia.
        perfil["vuelve_solo"] = mediana <= 10
    if caidas >= 10:
        perfil["lectura"] = (
            f"cae seguido ({caidas} veces en {days} días): es un patrón, no un "
            "incidente aislado"
        )
    return perfil


def knowledge_hint(ip: str, max_len: int = 55) -> str:
    """Texto corto de la última solución guardada para esa IP (alertas / IA)."""
    dec = knowledge_decision(ip)
    hint = (dec.get("hint") or "").strip()
    if not hint:
        return ""
    if len(hint) > max_len:
        return hint[: max_len - 1] + "…"
    return hint


def knowledge_decision(ip: str, limit: int = 8) -> dict:
    """
    Memoria operativa para alertas e IA (no piloto automático).

    Usa lo que el técnico guardó con /guardar o botones post-acción.
    Devuelve consejo accionable; NUNCA ejecuta reboot/bloqueo por sí sola.
    """
    empty = {
        "hint": "",
        "advice": "",
        "tags": [],
        "prefer_physical": False,
        "likely_false_positive": False,
        "reboot_resolved_count": 0,
        "entries": 0,
    }
    if not ip:
        return empty
    try:
        hist = get_knowledge(ip=ip, limit=limit)
    except Exception:
        return empty
    if not hist:
        return empty

    tags: list[str] = []
    reboot_n = 0
    physical = False
    false_pos = False
    texts: list[str] = []

    for row in hist:
        blob = f"{row.get('problem') or ''} {row.get('action') or ''}".lower()
        texts.append((row.get("action") or row.get("problem") or "").strip())
        if any(k in blob for k in (
            "falso positivo", "false positive", "no bloquear", "whitelist", "excepción",
        )):
            false_pos = True
            if "falso_positivo" not in tags:
                tags.append("falso_positivo")
        if any(k in blob for k in (
            "reinicio resolvió", "reboot resolvió", "reinicio ok", "se reinició",
            "reinicio automatico", "reinicio automático",
        )):
            reboot_n += 1
        if any(k in blob for k in (
            "cable", "alimentación", "alimentacion", "poe", "físico", "fisico",
            "sobrecalentamiento", "switch", "puerto",
        )):
            physical = True
            if "fisico" not in tags:
                tags.append("fisico")

    if reboot_n >= 2 and "reboot_recurrente" not in tags:
        tags.append("reboot_recurrente")

    advice_parts: list[str] = []
    if false_pos:
        advice_parts.append(
            "Historial: posible falso positivo — revisar antes de volver a bloquear esa IP/firma."
        )
    if physical:
        advice_parts.append(
            "Historial: causas físicas previas (cable/PoE/alimentación) — priorizar revisión en sitio."
        )
    if reboot_n >= 2:
        advice_parts.append(
            f"Historial: reinicio resolvió {reboot_n} veces — no insistir en otro reboot; revisar causa raíz."
        )
    elif reboot_n == 1:
        advice_parts.append(
            "Historial: un reinicio resolvió antes — probar reboot solo si sigue caído tras verificación."
        )

    hint = texts[0] if texts else ""
    return {
        "hint": hint,
        "advice": " ".join(advice_parts),
        "tags": tags,
        "prefer_physical": physical,
        "likely_false_positive": false_pos,
        "reboot_resolved_count": reboot_n,
        "entries": len(hist),
    }


def get_daily_health() -> dict:
    """Blips 24h + delta RX dropped NIC gestión."""
    return _get("/api/host-health/daily") or {}


def summary_text() -> str:
    lines = []
    health = get_health()
    if health:
        redis = health.get("redis", "?")
        lines.append(f"Shomer core: {'✅' if redis == 'ok' else '⚠️'} (redis={redis})")
    nodes = get_guardian_nodes()
    if nodes and isinstance(nodes, list):
        online = sum(1 for n in nodes if n.get("status") == "online")
        lines.append(f"Guardian: {online}/{len(nodes)} nodos online")
        for n in nodes:
            # Pedido Juan Pablo (3 sep 2026): un nodo en mantenimiento (Guardian
            # no lo reinicia solo, pero sigue vigilándolo) debe distinguirse de
            # una caída real -- si no, el resumen no explica por qué no se
            # arregló solo, y parece una falla sin resolver.
            etiqueta = n.get("status", "?")
            if n.get("node_maintenance") and etiqueta != "online":
                etiqueta = f"{etiqueta} (EN MANTENIMIENTO, sin auto-reboot)"
            lines.append(f"  • {n.get('name', n.get('ip'))} ({n.get('ip', '?')}) — {etiqueta}")
    metrics = get_server_metrics()
    if metrics and metrics.get("success"):
        now = metrics.get("now", {})
        cpu = round(now.get("cpu", 0), 1)
        ram = round(now.get("ram", 0), 1)
        temp = now.get("temp", "?")
        lines.append(f"Servidor: CPU {cpu}% | RAM {ram}% | Temp {temp}°C")
    alerts = get_hunter_alerts(5)
    if alerts:
        count = alerts.get("total", 0) if isinstance(alerts, dict) else len(alerts)
        lines.append(f"Hunter: {count} evento(s) recientes — vigilancia activa")
    blocked = get_blocked_ips() or []
    if blocked:
        lines.append(f"Protección Hunter: {len(blocked)} IP(s) contenida(s) — red protegida")
        # Pedido Juan Pablo (3 sep 2026): cuántas se bloquearon en las últimas
        # 24h (no solo el total histórico activo) y por qué, para el resumen.
        recientes = get_blocked_recent(24)
        if recientes:
            lines.append(f"IPs bloqueadas hoy (24h): {len(recientes)}")
            for b in recientes[:8]:
                motivo = (b.get("alert_signature") or "").strip()
                motivo = f" — {motivo[:60]}" if motivo else ""
                lines.append(f"  • {b.get('ip', '?')} ({b.get('blocked_by', '?')}){motivo}")
            extra = len(recientes) - 8
            if extra > 0:
                lines.append(f"  • …y {extra} más")
    audit = get_network_audit_summary()
    if isinstance(audit, dict) and audit.get("by_severity"):
        by = audit["by_severity"]
        crit = by.get("critico", 0)
        alto = by.get("alto", 0)
        if crit or alto:
            lines.append(
                f"Riesgos de red pendientes: {crit} crítico(s), {alto} alto(s) — "
                f"panel Hunter → Riesgos de Red"
            )
    infra = get_infra_summary()
    if infra.get("total"):
        lines.append(
            f"Infra: {infra['online']}/{infra['total']} online "
            f"({', '.join(f'{v} {k}' for k, v in sorted(infra['by_type'].items(), key=lambda x: -x[1]))})"
        )
        if infra.get("outages_24h"):
            lines.append(f"Infra caídas 24h: {infra['outages_24h']} equipo(s) distintos")
        for d in infra.get("offline", [])[:8]:
            lines.append(
                f"  • {d.get('name', d.get('ip'))} ({d.get('device_type', '?')}) — caído"
            )
        extra = len(infra.get("offline", [])) - 8
        if extra > 0:
            lines.append(f"  • …y {extra} más caídos")
        if infra.get("low_toner"):
            lines.append(f"Impresoras con tóner bajo: {len(infra['low_toner'])}")
    # Pedido Juan Pablo (3 sep 2026): que el resumen diario siempre diga algo
    # sobre reconciliación IP-por-MAC, incluso cuando no hubo cambios -- para
    # que el técnico sepa que el sistema sí revisó, no que se le olvidó.
    reconciliados = get_mac_reconcile_recent(24)
    if reconciliados:
        lines.append(f"Cambios de IP por MAC (24h): {len(reconciliados)} equipo(s)")
        for r in reconciliados[:8]:
            lines.append(
                f"  • {r.get('name', '?')} ({r.get('fuente', '?')}) — "
                f"{r.get('ip_vieja', '?')} → {r.get('ip_nueva', '?')}"
            )
        extra = len(reconciliados) - 8
        if extra > 0:
            lines.append(f"  • …y {extra} más")
    else:
        lines.append("Cambios de IP por MAC (24h): ninguno")
    daily = get_daily_health()
    if daily.get("success"):
        if daily.get("text_blips"):
            lines.append(daily["text_blips"])
        if daily.get("text_nic"):
            lines.append(daily["text_nic"])
    try:
        from core import llm_router as _llm
        lines.append("IA:")
        lines.extend(_llm.status_lines(html=False))
    except Exception:
        pass
    return "\n".join(lines) if lines else "No se pudo obtener estado de Shomer"


def get_network_audit_findings(severity: str = "", finding_status: str = "") -> dict:
    """Hallazgos de auditoría de red. severity: critico/alto/medio/bajo. finding_status: pendiente/en_revision/terminado."""
    params = []
    if severity:
        params.append(f"severity={severity}")
    if finding_status:
        params.append(f"finding_status={finding_status}")
    qs = "?" + "&".join(params) if params else ""
    findings = _get(f"/audit/network/findings{qs}")
    summary = _get("/audit/network/summary")
    return {
        "findings": findings,
        "summary": summary,
    }


def get_network_audit_summary() -> dict:
    """Resumen rápido de hallazgos activos de auditoría de red (para el bot)."""
    return _get("/audit/network/summary") or {}


def run_network_audit_scan() -> dict:
    """
    Lanza escaneo de auditoría de red (nmap + parches SSH).
    Hace polling hasta completar o timeout de 8 minutos.
    Retorna: {ok, status, findings_count, total_hosts, error}
    """
    ok, body = _post("/audit/network/scan")
    if not ok:
        msg = body.get("detail", str(body)) if isinstance(body, dict) else str(body)
        # Si ya hay un escaneo corriendo, body puede ser el estado actual
        if isinstance(body, dict) and body.get("status") in ("running", "pending"):
            pass  # continuar con polling
        else:
            return {"ok": False, "status": "failed", "error": msg}

    # Polling hasta completar (máx 8 min = 48 intentos × 10s)
    for _ in range(48):
        import time as _time
        _time.sleep(10)
        status = _get("/audit/network/status")
        if not status:
            continue
        current = status.get("status", "")
        if current == "completed":
            return {
                "ok":             True,
                "status":         "completed",
                "findings_count": status.get("findings_count", 0),
                "total_hosts":    status.get("total_hosts", 0),
                "error":          None,
            }
        if current == "failed":
            return {
                "ok":    False,
                "status": "failed",
                "error": status.get("error_msg", "Error desconocido"),
            }

    return {"ok": False, "status": "timeout", "error": "El escaneo tardó más de 8 minutos."}


# ── Base de conocimiento de incidentes ────────────────────────────────────────

_KNOWLEDGE_DB = "/app/data/knowledge.db"

def _init_knowledge_db():
    with _sq.connect(_KNOWLEDGE_DB) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS incident_knowledge (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            device_ip   TEXT,
            device_name TEXT,
            problem     TEXT NOT NULL,
            action      TEXT NOT NULL,
            result      TEXT DEFAULT 'resuelto',
            saved_by    TEXT,
            created_at  TEXT DEFAULT (datetime('now'))
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS technician_actions (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            telegram_id TEXT NOT NULL,
            action_type TEXT NOT NULL,
            device_ip   TEXT DEFAULT '',
            device_name TEXT DEFAULT '',
            created_at  TEXT DEFAULT (datetime('now'))
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS technician_names (
            telegram_id TEXT PRIMARY KEY,
            nombre      TEXT NOT NULL,
            created_at  TEXT DEFAULT (datetime('now'))
        )""")


def save_knowledge(device_ip: str, device_name: str, problem: str, action: str, saved_by: str = "") -> dict:
    """Guarda incidente resuelto. Retorna {kid, task_id, skill_id}."""
    _init_knowledge_db()
    with _sq.connect(_KNOWLEDGE_DB) as conn:
        cur = conn.execute(
            "INSERT INTO incident_knowledge (device_ip, device_name, problem, action, saved_by) VALUES (?,?,?,?,?)",
            (device_ip or "", device_name or "", problem, action, saved_by)
        )
        kid = cur.lastrowid
    meta = {"kid": kid, "task_id": None, "skill_id": None}
    try:
        from core import learning

        meta.update(
            learning.on_knowledge_saved(
                problem,
                action,
                device_ip=device_ip,
                device_name=device_name,
                saved_by=saved_by,
            )
        )
        meta["kid"] = kid
    except Exception:
        pass
    return meta


def get_knowledge(ip: str = None, limit: int = 8) -> list:
    """Consulta incidentes resueltos. Si se da ip, filtra por ese equipo."""
    _init_knowledge_db()
    with _sq.connect(_KNOWLEDGE_DB) as conn:
        conn.row_factory = _sq.Row
        if ip:
            rows = conn.execute(
                "SELECT * FROM incident_knowledge WHERE device_ip=? ORDER BY created_at DESC LIMIT ?",
                (ip, limit)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM incident_knowledge ORDER BY created_at DESC LIMIT ?",
                (limit,)
            ).fetchall()
    return [dict(r) for r in rows]


def log_technician_action(telegram_id: str, action_type: str, device_ip: str = "", device_name: str = ""):
    """Registra una acción del técnico para métricas de gestión."""
    _init_knowledge_db()
    with _sq.connect(_KNOWLEDGE_DB) as conn:
        conn.execute(
            "INSERT INTO technician_actions (telegram_id, action_type, device_ip, device_name) VALUES (?,?,?,?)",
            (str(telegram_id), action_type, device_ip or "", device_name or "")
        )


def save_technician_name(telegram_id: str, nombre: str):
    """Registra o actualiza el nombre de un técnico."""
    _init_knowledge_db()
    with _sq.connect(_KNOWLEDGE_DB) as conn:
        conn.execute(
            "INSERT INTO technician_names (telegram_id, nombre) VALUES (?,?) "
            "ON CONFLICT(telegram_id) DO UPDATE SET nombre=excluded.nombre",
            (str(telegram_id), nombre)
        )


def get_technician_stats(month: str = None) -> list:
    """
    Retorna métricas por técnico para el mes dado (YYYY-MM) o el mes actual.
    Métricas: acciones_total, reboots, soluciones_documentadas, reboots_repetidos.
    """
    import datetime as _dt
    if not month:
        month = _dt.datetime.now().strftime("%Y-%m")
    _init_knowledge_db()
    with _sq.connect(_KNOWLEDGE_DB) as conn:
        conn.row_factory = _sq.Row
        # Técnicos con acciones en el mes
        techs = conn.execute(
            "SELECT DISTINCT telegram_id FROM technician_actions "
            "WHERE strftime('%Y-%m', created_at) = ?", (month,)
        ).fetchall()

        # Nombres registrados
        names_rows = conn.execute("SELECT telegram_id, nombre FROM technician_names").fetchall()
        names = {r["telegram_id"]: r["nombre"] for r in names_rows}

        result = []
        for t in techs:
            tid = t["telegram_id"]
            # Total acciones
            total = conn.execute(
                "SELECT COUNT(*) FROM technician_actions WHERE telegram_id=? AND strftime('%Y-%m',created_at)=?",
                (tid, month)
            ).fetchone()[0]
            # Reboots
            reboots = conn.execute(
                "SELECT COUNT(*) FROM technician_actions WHERE telegram_id=? AND action_type='reboot' AND strftime('%Y-%m',created_at)=?",
                (tid, month)
            ).fetchone()[0]
            # Soluciones documentadas
            docs = conn.execute(
                "SELECT COUNT(*) FROM incident_knowledge WHERE saved_by=? AND strftime('%Y-%m',created_at)=?",
                (tid, month)
            ).fetchone()[0]
            # Reboots repetidos: mismo device_ip reiniciado >2 veces en 7 días en el mes
            rep_rows = conn.execute(
                """SELECT device_ip, COUNT(*) as cnt,
                          MIN(created_at) as first_at, MAX(created_at) as last_at
                   FROM technician_actions
                   WHERE telegram_id=? AND action_type='reboot'
                     AND strftime('%Y-%m',created_at)=?
                     AND device_ip != ''
                   GROUP BY device_ip
                   HAVING cnt > 2""",
                (tid, month)
            ).fetchall()
            reboots_repetidos = len(rep_rows)

            # Score 0-100
            doc_rate = round((docs / reboots * 100) if reboots > 0 else 100)
            penalty  = min(reboots_repetidos * 10, 30)
            score    = max(0, min(100, doc_rate - penalty))

            result.append({
                "telegram_id":        tid,
                "nombre":             names.get(tid, f"Técnico {tid[-4:]}"),
                "mes":                month,
                "acciones_total":     total,
                "reboots":            reboots,
                "soluciones_doc":     docs,
                "reboots_repetidos":  reboots_repetidos,
                "doc_rate_pct":       doc_rate,
                "score":              score,
            })

        return sorted(result, key=lambda x: x["score"], reverse=True)


def get_technician_names() -> list:
    """Lista todos los técnicos registrados con nombre."""
    _init_knowledge_db()
    with _sq.connect(_KNOWLEDGE_DB) as conn:
        conn.row_factory = _sq.Row
        rows = conn.execute("SELECT * FROM technician_names ORDER BY nombre").fetchall()
    return [dict(r) for r in rows]
