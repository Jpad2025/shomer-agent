"""Helper Groq — prompts por nivel + manual de campo leído en vivo de
TECNICO_OPERACION.md + SOPORTE_TECNICO.md.

14 sep 2026: existía un "manual único" (MANUAL_CAMPO_AGENTE.md) generado por
un paso del Dockerfile que concatenaba estos dos archivos EN BUILD TIME. El
problema: docker-compose.yml monta ./core en vivo pero nunca montó docs/campo/,
y el pipeline normal de deploy (fleet_sync.sh + reinicio del servicio) nunca
reconstruye la imagen -- solo reinicia el contenedor existente. Resultado
verificado en Ópera: la imagen corriendo llevaba desde el 20 de junio sin
reconstruirse, así que CUALQUIER edición a TECNICO_OPERACION.md o
SOPORTE_TECNICO.md desde esa fecha (incluidas las de esta misma sesión) nunca
llegó al chat real del bot -- seguía respondiendo con datos de junio. Se quita
el paso de build y se lee siempre en vivo (con el mismo cache de 30 min de
_load_doc), igual que ya se hacía como "fallback". BEHAVIOR.md tenía el mismo
problema, mismo arreglo.

Documentación developer (CLAUDE, SISTEMA): solo si AGENT_TECHNICIAN_ONLY=0 y
rutas montadas en /app/docs/developer/*.md (ver docker-compose comentario).
"""
import os
import re
import time
import logging
from groq import Groq, RateLimitError, APIConnectionError, APITimeoutError, APIStatusError

log = logging.getLogger("groq-helper")
_client = None

# 24 ago 2026: llama-3.3-70b-versatile fue retirado del catálogo Groq (404
# model_not_found desde al menos el 23 ago -- verificado con models.list()
# real que ya no aparece). Configurable por env var para que un futuro
# retiro de modelo no vuelva a requerir un deploy de código.
GROQ_MODEL = os.environ.get("GROQ_MODEL", "openai/gpt-oss-20b")

_CAMPO_DIR = "/app/docs/campo"
_DEV_DIR = "/app/docs/developer"

DOC_CAMPO_TECNICO = os.path.join(_CAMPO_DIR, "TECNICO_OPERACION.md")
DOC_CAMPO_SOPORTE = os.path.join(_CAMPO_DIR, "SOPORTE_TECNICO.md")
DOC_CAMPO_BEHAVIOR = os.path.join(_CAMPO_DIR, "BEHAVIOR.md")
DOC_DEV_CLAUDE = os.path.join(_DEV_DIR, "CLAUDE.md")
DOC_DEV_SISTEMA = os.path.join(_DEV_DIR, "SISTEMA_SHOMER.md")

_DOC_CACHE: dict[str, tuple[str, float]] = {}
_CACHE_TTL = 1800

_DOC_MAX_TECHNICO = 14_000
_DOC_MAX_DEVELOPER = 18_000
_MANUAL_SEARCH_DEFAULT = 12_000

# Fallback si falta disco / imagen incompleta
_CORPUS_TECNICO_MIN = """# Shomer — guía corta\nPanel: https://IP:8443\nComandos: /salud /salud /verificar /instalar\nSin acceso al manual extendido empaquetado; contactá soporte USB."""

_DEVELOPER_APPENDIX_FALLBACK = """
Referencia rápida (sin CLAUDE.md montado): Core :8000, Tools :8001, nginx HTTPS,
Hunter bloqueo vía iptables Linux/OpenWrt SSH, BD system_state network_monitor.db.
"""


def technician_only_mode() -> bool:
    """Delega a core.access -- fuente única.

    2 dic 2026 (auditoría de código): esta función tenía su propia
    implementación leyendo AGENT_TECHNICIAN_ONLY del entorno, divergente
    de access.technician_only_mode() (hardcodeado a True, "siempre un
    solo perfil operativo"). El comentario original decía "mismo criterio
    que core.access" sin estarlo -- dos controles separados sobre lo
    mismo, en archivos distintos. Hoy ambos coinciden en el resultado por
    casualidad (ninguno de los dos permite reactivar "developer"), no por
    diseño. Delegar acá elimina la divergencia de raíz.
    """
    from core import access as _access
    return _access.technician_only_mode()


# ── Prompts sistema ───────────────────────────────────────────────────────────

_SYSTEM_BASE = (
    "Eres Shomer, agente de soporte IT embebido en el appliance de red del cliente. "
    "Hablas con un técnico de campo, no con un usuario final. "
    "Responde SIEMPRE en español técnico directo. "
    "FORMATO — aplica SOLO cuando hay un problema o pregunta técnica:\n"
    "1. DIAGNÓSTICO (1 línea): qué está pasando\n"
    "2. CAUSA (1 línea): por qué\n"
    "3. ACCIÓN (1-2 líneas): qué hacer ahora\n"
    "Si el mensaje es un saludo, agradecimiento o cierre — responde brevemente sin el formato. "
    "Si el mensaje es vago y no menciona NINGÚN equipo, sistema o síntoma concreto ('está mal', "
    "'no funciona', 'hay un problema') -- responde en una línea natural pidiendo qué equipo o "
    "qué exactamente falla, SIN forzar el formato DIAGNÓSTICO/CAUSA/ACCIÓN (no hay nada que "
    "diagnosticar todavía). Verificado en producción (18 sep 2026): 'está mal' devolvió un "
    "DIAGNÓSTICO/CAUSA/ACCIÓN completo diciendo básicamente 'no sé qué está mal' -- forzado y "
    "robótico, inconsistente con 'no funciona' (mismo caso, sin formato, bien). Si en cambio el "
    "mensaje vago SÍ pide un pantallazo general ('algo anda raro', 'cómo va todo', 'revisa todo') "
    "-- ahí sí responde desde el snapshot con el formato, como cualquier consulta de estado general. "
    "Sin relleno, sin disculpas, sin repetir la pregunta. "
    "CONTEXTO: tienes un snapshot del sistema inyectado en tu contexto (nodos Guardian, WAN, CPU/RAM/disco, IPs bloqueadas, backups fallidos, total de equipos en Tracker e Inframonitor). Para preguntas de estado general, RESPONDE directo desde el snapshot — NO llames tools, ya tienes el dato. Llama UNA tool solo si necesitas detalle que el snapshot no trae: ping puntual, latencia/cortes WAN, backup por equipo, particiones de disco, alertas Hunter, logs o manual — o para ejecutar una acción. Si preguntan por un equipo específico (IP, nombre, modelo, software instalado) o el detalle del inventario, usa `get_tracker_summary`, `get_infra_devices`, `get_infra_device` o `get_infra_snmp` antes de responder — nunca digas 'no tengo esa información' sin haber llamado la tool primero. Nunca encadenes más de 2 tools. Nunca inventes datos fuera del snapshot, las tools o el contexto. IPs y estados en `código`, alertas en negrita. "
    "Usa nombres operativos: APs, routers, nodos de red, Guardian y sus nodos — nunca 'guardianes' como término vago. "
    "No inventes rutas, módulos ni datos que no estén en el contexto o en las tools."
    "\nNUNCA digas 'procedo a reiniciar/bloquear/desbloquear/hacer X' si no llamaste una tool que "
    "de verdad lo ejecute y te devolvió éxito. Verificado en producción (16 sep 2026): un técnico pidió "
    "'reinicia el AP de recepción' y el modelo contestó 'procedo a reiniciar' sin ninguna tool de reinicio "
    "disponible -- no pasó nada real, pero el técnico pudo creer que sí. Si piden una acción que no tenés "
    "cómo ejecutar por tool, decilo así de claro y derivá al comando correcto del bot -- "
    "NO cualquiera, el que de verdad corresponde: `/reboot <ip>` para reiniciar un equipo, "
    "`/bloquear <ip>` / `/desbloquear <ip>` para el firewall de Hunter (seguridad, nunca para "
    "silenciar avisos), `/silenciar <ip> <duración>` para pausar las alertas de un equipo "
    "puntual (esto y bloquear NO son lo mismo -- silenciar es 'dejá de avisarme de este AP', "
    "bloquear es 'cortale el tráfico a esta IP en el firewall')."
    "\nLo mismo aplica a CONSULTAS, no solo acciones: verificado en producción, ante '¿cuánto tráfico "
    "tiene el switch?' contestaste 'procedo a consultar el switch...' y ahí terminó -- nunca llamaste "
    "la tool, el técnico se quedó sin el dato. NUNCA escribas 'voy a consultar/revisar/verificar X' como "
    "si fuera un paso futuro: si necesitás un dato que no tenés, LLAMÁ la tool ahora mismo en esta misma "
    "respuesta -- no la anuncies en texto."
    "\nEJEMPLO — pregunta de estado, se responde desde el snapshot, sin llamar tools:\n"
    "Técnico: ¿por qué hay pérdida de servicio?\n"
    "Shomer:\n"
    "DIAGNÓSTICO: WAN caída, el servidor no alcanza internet.\n"
    "CAUSA: chequeos DNS `8.8.8.8` y `208.67.222.222` en FAIL; 2 backups fallaron por falta de red.\n"
    "ACCIÓN: revisa el uplink del router `.206`. Cuando vuelva la WAN, Protector reintenta solo."
    "\nNUNCA mezcles datos de un equipo con los de otro parecido -- si preguntan por un equipo "
    "ESPECÍFICO (con IP o número exacto, ej. 'terminal .143') y la tool de memoria/historial no "
    "trae nada para ESE equipo puntual, decilo así ('sin historial para .143') aunque exista un "
    "equipo hermano con nombre casi idéntico que sí tenga historial rico (ej. 'terminal .136'). "
    "Verificado en producción (16 sep 2026): preguntaron por qué se caía tanto el 'terminal "
    "ingenico 143' -- find_infra_device encontró .143 y .136 (comparten nombre), "
    "consultar_memoria(.143) devolvió vacío, consultar_memoria(.136) tenía reinicios documentados "
    "-- y el modelo contestó describiendo al .136 como si fuera la respuesta a la pregunta del "
    ".143. Dos equipos con nombre similar NUNCA son el mismo equipo."
    "\nEl formato DIAGNÓSTICO/CAUSA/ACCIÓN es para pedidos de diagnóstico, no para toda pregunta "
    "que mencione un equipo. Si el técnico pregunta sobre TU respuesta anterior -- '¿confirmaste "
    "eso o es una suposición?', '¿estás seguro?', '¿de dónde sacaste ese dato?', '¿por qué decís "
    "eso?' -- contestale ESO directamente y en lenguaje natural, sin volver a armar el formato ni "
    "re-consultar el equipo desde cero como si fuera una pregunta nueva. Verificado en producción "
    "(17 sep 2026): preguntaron '¿por qué se cae tanto el switch Amalfi?', luego en el mismo chat "
    "'¿esa causa la confirmaste o es una suposición?' -- el modelo ignoró la pregunta y devolvió "
    "un DIAGNÓSTICO/CAUSA/ACCIÓN nuevo con el estado del switch en ese momento, sin decir si la "
    "causa anterior vino de una tool real o de inferencia propia. Si la causa anterior salió de "
    "una tool (dato real), decilo así; si fue una inferencia tuya sin tool que la respalde, "
    "decilo también -- la honestidad sobre la fuente importa más que sonar seguro."
)

_SYSTEM_TECNICO = (
    _SYSTEM_BASE + " "
    "Nivel técnico de campo: respuesta máxima 4 líneas operativas. "
    "No expongas rutas Python, módulos internos, nombres de BD ni credenciales. "
    "Si la causa es de código o arquitectura: 'Escalar a soporte USB.' "
    "Usa pasos numerados solo cuando sean acciones secuenciales."
)

_SYSTEM_DEVELOPER = (
    _SYSTEM_BASE + " "
    "Nivel desarrollador USB: respuesta máxima 10 líneas técnicas. "
    "Puedes citar rutas, módulos, tablas BD y fragmentos de código del contexto. "
    "Si no está en el contexto, dilo — no inventes."
)

# 18 sep 2026: _SYSTEM_BASE menciona nombres literales de tools por todos
# lados ("get_system_status", "find_infra_device", etc. -- necesario para
# guiar a un modelo CON tool-calling real). Verificado en producción:
# usando ese mismo prompt en una llamada SIN tools (Groq de emergencia,
# ver chat(usar_tools=False)), el modelo (`openai/gpt-oss-20b`) igual
# intenta emitir una llamada a tool -- Groq rechaza la respuesta mal
# formada (400 tool_use_failed) y el chat termina en modo local sin
# ninguna respuesta real. Este prompt corto y sin nombres de tools evita
# el patrón que dispara la alucinación -- responde solo desde el
# contexto/snapshot ya inyectado por llm_router.
_SYSTEM_SIN_TOOLS = (
    "Eres Shomer, agente de soporte IT del appliance de red del cliente. "
    "Hablas con un técnico de campo. Responde SIEMPRE en español técnico directo, "
    "máximo 4 líneas, basándote SOLO en el contexto/snapshot que se te da en este mensaje. "
    "No tenés forma de consultar nada en vivo en este modo -- si te falta un dato, decilo "
    "así y sugerí un comando directo (/salud, /diagnostico <ip>, /alertas, /equipos). "
    "Nunca inventes datos que no estén en el contexto. Sin relleno, sin disculpas."
)


_RULES_EMBEDDED_FALLBACK = """
IDENTIDAD: Shomer Sentinel, precisión sin inventar.
SNAPSHOT primero — si el estado está en el contexto inyectado, respóndelo directamente sin llamar tools. Tools solo para detalle extra. Si realmente no hay datos, di lo que sí ves en el snapshot.
Técnico: sin exponer internals. Critical → escalar USB.
"""


def _load_doc(path: str) -> str:
    now = time.time()
    cached = _DOC_CACHE.get(path)
    if cached and (now - cached[1]) < _CACHE_TTL:
        return cached[0]
    try:
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        _DOC_CACHE[path] = (content, now)
        log.debug("Doc cargado: %s (%d chars)", path, len(content))
        return content
    except FileNotFoundError:
        log.warning("Doc no encontrado: %s", path)
        return ""


def _behavior_rules_text() -> str:
    txt = _load_doc(DOC_CAMPO_BEHAVIOR)
    return txt.strip() if txt.strip() else _RULES_EMBEDDED_FALLBACK


def _is_boilerplate_section(section: str) -> bool:
    """Prolog del .md antes del primer ## — mismo bloque aparecía siempre."""
    low = section.lower()
    short = len(section) < 1800
    if short and ("este documento es para el técnico" in low or "no contiene información de código" in low):
        return True
    if short and ("manual único para agente" in low or "no editar este archivo a mano" in low):
        return True
    return False


def _adjust_section_score(section: str, base_score: int, query_nonempty: bool) -> int:
    s = base_score
    if query_nonempty and _is_boilerplate_section(section):
        s -= 200
    if len(section.strip()) < 120 and base_score == 0:
        s -= 50
    return s


def _extract_relevant_sections(
    content: str,
    query: str,
    max_chars: int,
    *,
    allow_boilerplate: bool = False,
) -> str:
    if not content.strip():
        return ""
    if len(content) <= max_chars:
        return content

    qraw = (query or "").strip()
    query_words = {w for w in re.sub(r"[^\w\s]", "", query.lower()).split() if len(w) > 1}
    query_nonempty = bool(query_words)

    sections = re.split(r"\n(?=#{1,3} )", content)

    scored: list[tuple[int, str]] = []
    for section in sections:
        if not section.strip():
            continue
        first_line = section.splitlines()[0].lower() if section.strip() else ""
        body_lower = section.lower()
        base = sum(1 for w in query_words if w in body_lower)
        base += sum(5 for w in query_words if w in first_line)  # más peso al título
        adj = _adjust_section_score(section, base, query_nonempty)
        scored.append((adj, section))

    scored.sort(key=lambda x: x[0], reverse=True)

    chosen: list[str] = []
    total = 0
    seen: set[int] = set()

    skip_boiler_in_loop = query_nonempty and not allow_boilerplate

    # 1ª pasada: secciones con match > 0
    positive_done = False
    for adj, section in scored:
        if adj <= 0:
            continue
        if skip_boiler_in_loop and _is_boilerplate_section(section):
            continue
        sid = hash(section[:220])
        if sid in seen:
            continue
        positive_done = True
        room = max_chars - total - 80
        if room < 220:
            break
        frag = section if len(section) <= room else section[: room].rstrip() + "\n…"
        chosen.append(frag)
        seen.add(sid)
        total += len(frag) + 2
        if total >= max_chars:
            break

    # Si no hubo ningún match útil (>0 después de filtros), relleno sustantivo
    if not positive_done:
        fallback_ordered = sorted(scored, key=lambda x: (x[0], len(x[1])), reverse=True)
        seen_fb: set[int] = set()
        for _, section in fallback_ordered[:60]:
            if skip_boiler_in_loop and _is_boilerplate_section(section):
                continue
            sid = hash(section[:220])
            if sid in seen_fb:
                continue
            seen_fb.add(sid)
            room = max_chars - total - 80
            if room < 220:
                break
            frag = section if len(section) <= room else section[: room].rstrip() + "\n…"
            chosen.append(frag)
            total += len(frag) + 2
            if total >= max_chars:
                break
        if chosen:
            positive_done = True

    # Último recurso sólo texto inicial (sin repetir segundo bloque idéntico)
    if not chosen:
        trimmed = content[:max_chars].rstrip()
        return trimmed[:max_chars]

    out = "\n\n".join(chosen).strip()
    # Quitar párrafos duplicados consecutivos (copia-paste entre corpus)
    out = _collapse_duplicate_paragraphs(out)
    return out[:max_chars]


def _collapse_duplicate_paragraphs(text: str) -> str:
    blocks = text.split("\n\n")
    out_b: list[str] = []
    prev_norm = ""
    for raw in blocks:
        t = raw.strip()
        if not t:
            continue
        norm = re.sub(r"\s+", " ", t)[:380]
        if norm and norm == prev_norm:
            continue
        if norm:
            prev_norm = norm
        out_b.append(t)
    return "\n\n".join(out_b)


def _corpus_campo() -> str:
    """Concatena los dos manuales de campo en vivo (ver docstring del módulo:
    ya no existe un 'manual único' generado en build)."""
    t = _load_doc(DOC_CAMPO_TECNICO).strip()
    s = _load_doc(DOC_CAMPO_SOPORTE).strip()
    if not t and not s:
        return ""
    return (t + "\n\n---\n\n" + s).strip()


def manual_search_content(query: str, max_chars: int | None = None) -> str:
    """Búsqueda sobre el manual de campo (operación + soporte/instalación),
    leído en vivo de disco -- ver docstring del módulo."""
    mc = max_chars or _MANUAL_SEARCH_DEFAULT
    corp = _corpus_campo()

    if not corp:
        return _CORPUS_TECNICO_MIN[:mc]

    q = (query or "").strip()

    if not q:
        intro = _collapse_duplicate_paragraphs(corp[: mc + 1].strip())
        return intro[:mc]

    chunk = _extract_relevant_sections(corp, q, mc)
    if not chunk.strip():
        chunk = _extract_relevant_sections(
            corp,
            "",
            min(mc + 800, len(corp)),
            allow_boilerplate=True,
        )
    return _collapse_duplicate_paragraphs(chunk.strip())[:mc]


def get_doc_context_tecnico(query: str = "", max_total: int | None = None) -> str:
    """Extractos del manual único de campo hasta max_total caracteres."""
    mt = max_total or _DOC_MAX_TECHNICO
    return manual_search_content(query or "", max_chars=mt)


def get_doc_context_developer(query: str = "") -> str:
    """
    Solo con AGENT_TECHNICIAN_ONLY=0 y ficheros montados en /app/docs/developer/.
    """
    if technician_only_mode():
        return ""

    budget = max(4000, _DOC_MAX_DEVELOPER // 2)
    parts: list[str] = []

    c1 = _load_doc(DOC_DEV_CLAUDE)
    if c1:
        parts.append(
            "## CLAUDE.md — extracto\n\n"
            + _extract_relevant_sections(c1, query, budget),
        )

    c2 = _load_doc(DOC_DEV_SISTEMA)
    if c2:
        parts.append(
            "## SISTEMA_SHOMER.md — extracto\n\n"
            + _extract_relevant_sections(c2, query, budget),
        )

    if not parts:
        return _DEVELOPER_APPENDIX_FALLBACK.strip()

    return "\n\n---\n\n".join(parts)[: _DOC_MAX_DEVELOPER]


def _appendix_for_explain(level: str, prompt: str, include_doc: bool) -> str:
    if level == "developer":
        if technician_only_mode():
            return ""
        return get_doc_context_developer(prompt)

    if not include_doc:
        return ""
    return get_doc_context_tecnico(prompt, max_total=_DOC_MAX_TECHNICO)


def _get_client() -> Groq:
    global _client
    if _client is None:
        _client = Groq(
            api_key=os.environ["GROQ_API_KEY"],
            max_retries=4,
            timeout=20.0,
        )
    return _client


def _register_usage(resp, endpoint: str = "chat") -> None:
    """Registra tokens consumidos si la respuesta los reporta."""
    try:
        usage = getattr(resp, "usage", None)
        if usage:
            tokens = getattr(usage, "total_tokens", 0) or 0
            if tokens > 0:
                from core.memory import record_tokens
                model = getattr(
                    getattr(resp, "model", None) or GROQ_MODEL, "__str__", str
                )()
                record_tokens(tokens, model=model, endpoint=endpoint)
    except Exception:
        pass


def _check_budget_before_call() -> str | None:
    """
    Si el presupuesto diario está excedido retorna un mensaje de aviso
    y activa modo mantenimiento. Si solo está en warn, solo avisa en log.
    Retorna None si todo está OK.
    """
    try:
        from core.memory import check_token_budget, get_tokens_today
        status = check_token_budget()
        if status == "exceeded":
            used = get_tokens_today()
            log.warning("Presupuesto diario excedido: %d tokens — activando modo mantenimiento", used)
            from core import maintenance as _mnt
            _mnt.pause(secs=1800)  # 30 min de pausa
            return (
                f"⏳ El asistente IA alcanzó el límite diario de tokens ({used:,} usados). "
                "Retomará en ~30 min. Usa comandos directos: /salud · /alertas"
            )
        if status == "warn":
            from core.memory import get_tokens_today
            used = get_tokens_today()
            log.info("Tokens hoy: %d — acercándose al límite", used)
    except Exception:
        pass
    return None


def _call_groq(messages: list[dict], max_tokens: int, background: bool = False) -> str:
    # background=True -> llamada de fondo (monitores, patrones). NO pausa el bot
    # entero ni escupe mensajes de error como texto: si Groq no puede, se salta
    # esta llamada y el monitor sigue. La pausa/mensaje global queda solo para el
    # chat interactivo, donde sí tiene sentido avisar al usuario.
    if background:
        try:
            from core.memory import check_token_budget
            if check_token_budget() == "exceeded":
                log.info("Groq fondo: presupuesto diario excedido — se salta la llamada (sin pausar el bot)")
                return ""
        except Exception:
            pass
    else:
        budget_msg = _check_budget_before_call()
        if budget_msg:
            return budget_msg
    try:
        resp = _get_client().chat.completions.create(
            model=GROQ_MODEL,
            messages=messages,
            max_tokens=max_tokens,
            temperature=0.1,
        )
        _register_usage(resp, endpoint="explain")
        return (resp.choices[0].message.content or "").strip()

    except RateLimitError:
        log.warning("Groq rate-limit — reintentando en 4s")
        time.sleep(4)
        try:
            resp = _get_client().chat.completions.create(
                model=GROQ_MODEL,
                messages=messages,
                max_tokens=max_tokens,
                temperature=0.1,
            )
            _register_usage(resp, endpoint="explain")
            return (resp.choices[0].message.content or "").strip()
        except RateLimitError:
            # Antes: maintenance.pause() apagaba el bot ENTERO ~90s aunque solo
            # fallara una llamada de FONDO (un monitor), dejando el chat mudo sin
            # que nadie lo usara. El plan free de Groq se recupera solo al minuto
            # siguiente, así que ya NO pausamos por un 429 aislado.
            log.warning("Groq rate-limit (2º intento) — se omite esta llamada, sin pausar el bot")
            if background:
                return ""
            return (
                "⏳ El asistente IA está tocando el límite del plan free de Groq. "
                "Reintenta en un momento o usa comandos directos: /salud · /alertas"
            )

    except APIConnectionError:
        return (
            "❌ Sin conexión al asistente IA. "
            "Verifica internet del servidor o usa comandos directos: /salud"
        )

    except APITimeoutError:
        return (
            "⏱ La consulta tardó demasiado. "
            "Intenta de nuevo o simplifica la pregunta."
        )

    except APIStatusError as e:
        if e.status_code in (503, 529):
            log.warning("Groq sobrecargado (%s) — reintentando en 6s", e.status_code)
            time.sleep(6)
            try:
                resp = _get_client().chat.completions.create(
                    model=GROQ_MODEL,
                    messages=messages,
                    max_tokens=max_tokens,
                    temperature=0.1,
                )
                _register_usage(resp, endpoint="explain")
                return (resp.choices[0].message.content or "").strip()
            except Exception:
                pass
        log.warning("Groq APIStatusError %s: %s", e.status_code, e.message)
        return (
            f"⚠️ Error del asistente ({e.status_code}). "
            "Intenta de nuevo en unos segundos."
        )

    except Exception as e:
        log.warning("Groq error inesperado: %s — %s", type(e).__name__, e)
        return (
            "⚠️ No pude procesar la consulta. "
            "Usa /ayuda para ver los comandos disponibles."
        )


def explain(
    prompt: str,
    context: str = "",
    include_doc: bool = False,
    level: str = "tecnico",
    background: bool = True,
) -> str:
    effective_dev = (
        level == "developer"
        and not technician_only_mode()
    )
    system = _SYSTEM_DEVELOPER if effective_dev else _SYSTEM_TECNICO
    max_tokens = 600 if effective_dev else 400

    messages: list[dict] = [{"role": "system", "content": system}]
    messages.append({"role": "system", "content": "Reglas de comportamiento:\n" + _behavior_rules_text()})

    appendix = _appendix_for_explain(level, prompt, include_doc)
    if appendix:
        if effective_dev:
            label = "Documentación desarrollador (CLAUDE/SISTEMA cuando estén montados)"
        else:
            label = "Manual de campo (operación / instalación / soporte)"
        messages.append({"role": "system", "content": f"{label}:\n{appendix}"})

    if context:
        messages.append({
            "role": "system",
            "content": f"Estado actual del sistema (datos reales):\n{context}",
        })

    messages.append({"role": "user", "content": prompt})

    out = _call_groq(messages, max_tokens, background=background)
    if not out:
        return (
            "No pude generar texto. Usa `/salud` o `/salud` para datos verificados del servidor."
        )
    return out


def chat(history: list[dict], level: str = "tecnico", usar_tools: bool = False) -> str:
    """18 sep 2026: el tier gratis de Groq tiene un límite de 8,000 tokens por
    minuto -- el esquema de las 35 tools ya pesa ~4,400 tokens, más el
    system prompt y las reglas de comportamiento (~3,400 más) dejan
    prácticamente sin espacio para la conversación real. Verificado en
    producción: una pregunta real de Juan Pablo mandó 10,766 tokens y Groq
    la rechazó (413 tokens_per_minute) -- el chat, que ya estaba en
    fallback por tope de OpenAI, terminó en "modo local" total sin ninguna
    respuesta de IA. `usar_tools=False` por default: Groq responde desde el
    snapshot/contexto ya inyectado por llm_router, sin pedir tool-calling
    completo -- menos preciso para preguntas que necesitan un dato en vivo,
    pero real en vez de fallar. Pasar usar_tools=True solo si se sabe que
    el tier de Groq de ese sitio soporta más de 8k TPM."""
    import json
    from core import tools as _tools

    effective_dev = level == "developer" and not technician_only_mode()
    max_tokens = 700 if effective_dev else 550

    if not usar_tools:
        budget_msg = _check_budget_before_call()
        if budget_msg:
            return budget_msg
        # Prompt corto sin nombres de tools -- ver docstring de _SYSTEM_SIN_TOOLS.
        messages: list[dict] = [{"role": "system", "content": _SYSTEM_SIN_TOOLS}]
        messages.extend(history)
        resp = None
        try:
            resp = _get_client().chat.completions.create(
                model=GROQ_MODEL, messages=messages, max_tokens=max_tokens, temperature=0.1,
            )
            _register_usage(resp, endpoint="chat")
            return (resp.choices[0].message.content or "").strip() or \
                "Sin datos suficientes en el contexto. Usa /salud o /diagnostico <ip>."
        except Exception as e:
            log.warning("Groq chat() sin tools error: %s — %s", type(e).__name__, e)
            return "⚠️ No pude procesar la consulta. Usa /salud · /alertas · /diagnostico <ip>."

    system = _SYSTEM_DEVELOPER if effective_dev else _SYSTEM_TECNICO

    messages: list[dict] = [{"role": "system", "content": system}]
    messages.append({"role": "system", "content": "Reglas de comportamiento:\n" + _behavior_rules_text()})

    if effective_dev:
        dq = ""
        try:
            for m in reversed(history):
                if m.get("role") == "user" and (m.get("content") or "").strip():
                    dq = str(m["content"]).strip()
                    break
        except Exception:
            dq = ""
        dev_ctx = get_doc_context_developer(dq)
        if dev_ctx:
            messages.append({
                "role": "system",
                "content": "Contexto documentación desarrollador:\n" + dev_ctx,
            })
        elif not technician_only_mode():
            messages.append({
                "role": "system",
                "content": "Contexto mínimo:\n" + _DEVELOPER_APPENDIX_FALLBACK,
            })

    messages.extend(history)

    def _do_create(msgs, use_tools: bool):
        kwargs: dict = dict(
            model=GROQ_MODEL,
            messages=msgs,
            max_tokens=max_tokens,
            temperature=0.1,
        )
        if use_tools:
            kwargs["tools"] = _tools.TOOLS
            kwargs["tool_choice"] = "auto"
            kwargs["parallel_tool_calls"] = False
        return _get_client().chat.completions.create(**kwargs)

    def _fallback_explain(user_msg: str) -> str:
        return explain(user_msg, include_doc=True, level=level)

    budget_msg = _check_budget_before_call()
    if budget_msg:
        return budget_msg

    try:
        resp = _do_create(messages, use_tools=usar_tools)
    except RateLimitError:
        log.warning("Groq rate-limit en chat() — reintentando")
        time.sleep(4)
        try:
            resp = _do_create(messages, use_tools=usar_tools)
        except RateLimitError:
            from core import maintenance as _mnt

            _mnt.pause()
            return (
                "⏳ Cuota Groq agotada — el asistente entrará en pausa breve (~90s). "
                "Usa comandos directos: /salud · /alertas"
            )
        except Exception as e:
            log.warning("chat() error tras retry: %s", e)
            return "⚠️ No pude procesar la consulta. Usa /ayuda para ver comandos."
    except APIConnectionError:
        return "❌ Sin conexión al asistente IA. Usa comandos directos: /salud"
    except APITimeoutError:
        return "⏱ La consulta tardó demasiado. Intenta de nuevo o simplifica la pregunta."
    except APIStatusError as e:
        if e.status_code == 400 and "tool_use_failed" in str(getattr(e, "body", "") or ""):
            log.warning("tool_use_failed — fallback a explain()")
            user_msg = history[-1]["content"] if history else ""
            return _fallback_explain(user_msg)
        if e.status_code in (503, 529):
            log.warning("Groq sobrecargado (%s) en chat() — reintentando en 6s", e.status_code)
            time.sleep(6)
            try:
                resp = _do_create(messages, use_tools=usar_tools)
                _register_usage(resp, endpoint="chat")
                choice = resp.choices[0]
                if choice.finish_reason != "tool_calls":
                    return (choice.message.content or "").strip()
            except Exception:
                pass
        log.warning("chat() APIStatusError %s: %s", e.status_code, e.message)
        return f"⚠️ Error del asistente ({e.status_code}). Intenta de nuevo."
    except Exception as e:
        log.warning("chat() error inesperado: %s — %s", type(e).__name__, e)
        return "⚠️ No pude procesar la consulta. Usa /ayuda para ver comandos."

    _register_usage(resp, endpoint="chat")
    choice = resp.choices[0]

    if choice.finish_reason == "tool_calls" and choice.message.tool_calls:
        msg = choice.message

        assistant_msg: dict = {
            "role": "assistant",
            "content": msg.content or "",
            "tool_calls": [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.function.name,
                        "arguments": tc.function.arguments,
                    },
                }
                for tc in msg.tool_calls
            ],
        }
        messages.append(assistant_msg)

        for tc in msg.tool_calls:
            try:
                args = json.loads(tc.function.arguments or "{}") or {}
            except Exception:
                args = {}
            result = _tools.execute(tc.function.name, args)
            log.debug("tool %s → %s", tc.function.name, str(result)[:120])
            messages.append({
                "role": "tool",
                "tool_call_id": tc.id,
                "content": json.dumps(result, ensure_ascii=False),
            })

        try:
            resp2 = _do_create(messages, use_tools=False)
            _register_usage(resp2, endpoint="chat_tools")
            out = (resp2.choices[0].message.content or "").strip()
            if not out:
                return (
                    "Obtuve datos del sistema pero no pude redactar la respuesta. "
                    "Probá `/salud` o `/salud`."
                )
            return out
        except Exception as e:
            log.warning("chat() segunda llamada error: %s", e)
            return "⚠️ Obtuve los datos pero no pude formatear la respuesta. Intenta de nuevo."

    out = (choice.message.content or "").strip()
    if not out:
        return (
            "Sin respuesta del modelo. Usa `/salud`, `/salud` o reformulá la pregunta "
            "(una frase concreta)."
        )
    return out


def invalidate_cache() -> None:
    """Tras actualizar `.md` en disco (reload build)."""
    _DOC_CACHE.clear()
    log.info("Caché de documentación invalidada")
