#!/usr/bin/env python3
"""
Relay TurtleBot4 <-> alunos, tudo por HTTPS (443) atrás do nginx do servidor.

Robôs (tb4_agent):   WebSocket  /agent
    robô -> relay   {"type":"hello","robot":"robot1","token":"..."}     (primeira mensagem)
                    {"topic":"scan", ...}                                (dados, reencaminhados tal como chegam)
    relay -> robô   {"type":"subs","topics":["scan","odom"]}            (tópicos que alguém está a pedir)
                    {"type":"cmd","v":0.1,"w":0.0}                      (velocidade)

Alunos (MATLAB webread/webwrite, ou qualquer cliente HTTP):
    POST /api/<robot>/connect      {"user":"a12345","key":"<chave do robô>"}  -> {"session":..,"controller":true}
    GET  /api/<robot>/<topic>?session=..&after=<seq>                       -> última mensagem desse tópico
                                    (com after=N espera até 2 s por uma mensagem com seq > N)
    POST /api/<robot>/cmd          {"session":..,"v":0.1,"w":0.0}
    POST /api/<robot>/disconnect   {"session":..}
    GET  /api/<robot>/status       -> robô online?, quem controla, quem está ligado
    GET  /api/status               -> resumo de todos os robôs (base do futuro dashboard)

Regra de controlo: quem fez /connect por último controla o robô. Todas as ligações, saídas e
mudanças de controlo ficam registadas em EVENT_LOG (JSONL).

Carga mínima: cada mensagem do robô é recebida uma vez e guardada já em bytes; todos os pedidos
dos alunos recebem esses mesmos bytes, sem nova serialização. Sem alunos a pedir um tópico, o robô
deixa de o enviar.
"""
import asyncio
import json
import logging
import os
import secrets
import time

from aiohttp import WSMsgType, web

import tunnel  # túnel SSH de administração (relay/tunnel.py)

log = logging.getLogger("relay")

# --------------------------------------------------------------------------- configuração
ROBOTS = [r.strip() for r in os.environ.get("ROBOTS", "robot1,robot2,robot3,robot4").split(",") if r.strip()]
AGENT_TOKEN = os.environ.get("AGENT_TOKEN", "")
STUDENT_KEY = os.environ.get("STUDENT_KEY", "")            # vazio = sem chave de turma
# chave por robô (uma por grupo): ROBOT_KEYS=robot1:abcd,robot2:efgh — tem prioridade sobre STUDENT_KEY
ROBOT_KEYS = dict(kv.split(":", 1) for kv in os.environ.get("ROBOT_KEYS", "").replace(" ", "").split(",") if ":" in kv)
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")                # página de gestão /api/admin/ (vazio = desligada)
# tópicos pedidos sempre a cada robô online (para a página de gestão), mesmo sem alunos
MONITOR_TOPICS = frozenset(t.strip() for t in os.environ.get("MONITOR_TOPICS", "battery_state,dock_status").split(",")
                           if t.strip())
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
SESSION_TIMEOUT = float(os.environ.get("SESSION_TIMEOUT_S", "30"))
TOPIC_IDLE = float(os.environ.get("TOPIC_IDLE_S", "5"))      # tópico deixa de ser pedido ao robô após X s sem pedidos
LONGPOLL_MAX = float(os.environ.get("LONGPOLL_MAX_S", "2"))
EVENT_LOG = os.environ.get("EVENT_LOG", "/data/events.jsonl")
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8080"))
TRUST_PROXY = os.environ.get("TRUST_PROXY", "1") == "1"      # usar X-Real-IP do nginx

STOP = {"type": "cmd", "v": 0.0, "w": 0.0}


def now() -> float:
    return time.time()


class EventLog:
    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)

    def write(self, event: str, **fields) -> None:
        rec = {"t": round(now(), 3), "iso": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": event, **fields}
        log.info("%s %s", event, {k: v for k, v in fields.items()})
        try:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError as e:
            log.error("não consegui escrever no log de eventos: %s", e)

    def tail(self, n: int) -> list[dict]:
        """Últimos n eventos (lê só o fim do ficheiro)."""
        try:
            with open(self.path, "rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - 400 * n))
                lines = f.read().decode("utf-8", errors="replace").splitlines()[-n:]
        except OSError:
            return []
        out = []
        for line in lines:
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
        return out


EVENTS = EventLog(EVENT_LOG)


class Session:
    def __init__(self, robot: str, user: str, ip: str):
        self.id = secrets.token_urlsafe(16)
        self.robot = robot
        self.user = user
        self.ip = ip
        self.connected_at = now()
        self.last_seen = now()

    def public(self, admin: bool = False) -> dict:
        d = {"user": self.user, "connected_at": round(self.connected_at), "idle_s": round(now() - self.last_seen, 1)}
        if admin:                                  # IP e id da sessão só na página de gestão
            d.update(ip=self.ip, session=self.id)
        return d


class Robot:
    def __init__(self, name: str):
        self.name = name
        self.ws: web.WebSocketResponse | None = None
        self.agent_ip = ""
        self.online_since = 0.0
        self.latest: dict[str, tuple[int, bytes]] = {}       # tópico -> (seq, bytes json)
        self.seq = 0
        self.cond = asyncio.Condition()
        self.wanted: dict[str, float] = {}                   # tópico -> último pedido
        self.sent_subs: frozenset[str] | None = None
        self.sessions: dict[str, Session] = {}
        self.controller: str | None = None                   # session id
        self.cmds = 0
        self.locked = False                                  # bloqueado na página de gestão (não aceita alunos)
        self.received: dict[str, float] = {}                 # tópico -> hora da última mensagem

    # ---------------------------------------------------------------- robô -> relay
    async def on_data(self, raw: str) -> None:
        # raw começa por '{"topic":"xxx",' (garantido pelo agente) -> extrair sem parse completo
        prefix = '{"topic":"'
        if not raw.startswith(prefix):
            return
        end = raw.find('"', len(prefix))
        if end < 0:
            return
        topic = raw[len(prefix):end]
        self.seq += 1
        # injeta "seq" no início do objeto, uma única vez por mensagem
        body = ('{"seq":%d,' % self.seq + raw[1:]).encode()
        self.latest[topic] = (self.seq, body)
        self.received[topic] = now()
        async with self.cond:
            self.cond.notify_all()

    async def send(self, msg: dict) -> None:
        if self.ws is not None and not self.ws.closed:
            try:
                await self.ws.send_str(json.dumps(msg))
            except ConnectionError:
                pass

    async def update_subs(self) -> None:
        cutoff = now() - TOPIC_IDLE
        topics = frozenset(t for t, ts in self.wanted.items() if ts >= cutoff) | MONITOR_TOPICS
        if topics != self.sent_subs and self.ws is not None:
            await self.send({"type": "subs", "topics": sorted(topics)})
            self.sent_subs = topics

    # ---------------------------------------------------------------- sessões / controlo
    def controller_session(self) -> Session | None:
        return self.sessions.get(self.controller) if self.controller else None

    async def set_controller(self, sid: str | None, reason: str) -> None:
        if sid == self.controller:
            return
        old = self.controller_session()
        self.controller = sid
        new = self.controller_session()
        if old is not None or self.controller is None:
            await self.send(STOP)       # mudou de mãos -> robô para antes de obedecer ao novo
        EVENTS.write("control", robot=self.name, reason=reason,
                     from_user=old.user if old else None, to_user=new.user if new else None,
                     to_ip=new.ip if new else None)

    async def drop_session(self, sid: str, reason: str) -> None:
        s = self.sessions.get(sid)
        if s is None:
            return
        EVENTS.write("disconnect", robot=self.name, user=s.user, ip=s.ip, reason=reason,
                     duration_s=round(now() - s.connected_at))
        if self.controller == sid:
            await self.set_controller(None, f"controller {reason}")   # antes do pop, para registar from_user
        self.sessions.pop(sid, None)

    def status(self, admin: bool = False) -> dict:
        c = self.controller_session()
        d = {
            "robot": self.name,
            "online": self.ws is not None,
            "online_since": round(self.online_since) if self.ws is not None else None,
            "locked": self.locked,
            "controller": c.user if c else None,
            "users": [s.public(admin) for s in self.sessions.values()],
            "topics_available": sorted(self.latest),
            "topics_streaming": sorted(self.sent_subs or ()),
        }
        if admin:
            d.update(agent_ip=self.agent_ip, cmds=self.cmds, key=ROBOT_KEYS.get(self.name, STUDENT_KEY),
                     last_data_at=round(max(self.received.values()), 1) if self.received else None,
                     battery=self._msg("battery_state", "percentage", "voltage", "current", "power_supply_status"),
                     dock=self._msg("dock_status", "is_docked", "dock_visible"))
        return d

    def _msg(self, topic: str, *fields) -> dict | None:
        """Campos escolhidos da última mensagem de um tópico, mais a idade em segundos."""
        item = self.latest.get(topic)
        if item is None:
            return None
        try:
            m = json.loads(item[1])
        except ValueError:
            return None
        return {**{f: m.get(f) for f in fields}, "age_s": round(now() - self.received.get(topic, 0), 1)}

    async def lock(self, locked: bool) -> None:
        self.locked = locked
        EVENTS.write("admin_lock" if locked else "admin_unlock", robot=self.name)
        if locked:
            for sid in list(self.sessions):
                await self.drop_session(sid, "locked")
            await self.send(STOP)


ROBOTS_BY_NAME = {n: Robot(n) for n in ROBOTS}


# --------------------------------------------------------------------------- helpers HTTP
def client_ip(req: web.Request) -> str:
    if TRUST_PROXY:
        return req.headers.get("X-Real-IP") or req.headers.get("X-Forwarded-For", "").split(",")[0].strip() \
            or (req.remote or "")
    return req.remote or ""


def get_robot(req: web.Request) -> Robot:
    r = ROBOTS_BY_NAME.get(req.match_info["robot"])
    if r is None:
        raise web.HTTPNotFound(text=json.dumps({"error": "robô desconhecido", "robots": ROBOTS}),
                               content_type="application/json")
    return r


async def body_json(req: web.Request) -> dict:
    # JSON (webwrite com MediaType application/json), formulário (webwrite por omissão) ou query string
    text = await req.text()
    data = None
    if text.lstrip().startswith("{"):
        try:
            data = json.loads(text)
        except ValueError:
            data = None
    elif text:
        data = dict(await req.post())
    if not isinstance(data, dict):
        data = {}
    return {**req.query, **data}


def err(status: int, msg: str, **extra) -> web.Response:
    return web.json_response({"error": msg, **extra}, status=status)


def get_session(r: Robot, sid: str | None) -> Session | None:
    s = r.sessions.get(sid or "")
    if s is not None:
        s.last_seen = now()
    return s


# --------------------------------------------------------------------------- rotas: robô
async def agent_ws(req: web.Request) -> web.WebSocketResponse:
    if "console" in req.query:                         # /agent?console=robotN&ticket=.. (página de gestão)
        return await console_ws(req)
    if tunnel.wants_tunnel(req):                       # /agent?tunnel=robotN (admin, ver tunnel.py)
        return await tunnel.handler(req)
    ws = web.WebSocketResponse(heartbeat=10, max_msg_size=4 * 1024 * 1024, compress=False)
    await ws.prepare(req)
    ip = client_ip(req)
    try:
        hello = json.loads((await ws.receive(timeout=10)).data)
        r = ROBOTS_BY_NAME[hello["robot"]]
        if hello.get("type") != "hello" or (AGENT_TOKEN and hello.get("token") != AGENT_TOKEN):
            raise PermissionError
    except Exception:
        log.warning("agente rejeitado (%s)", ip)
        await ws.close(code=4001, message=b"unauthorized")
        return ws

    if r.ws is not None:
        await r.ws.close(code=4000, message=b"replaced")
    r.ws, r.agent_ip, r.online_since, r.sent_subs = ws, ip, now(), None
    EVENTS.write("robot_online", robot=r.name, ip=ip)
    await r.update_subs()
    try:
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                if not await tunnel.on_agent_text(r, msg.data):
                    await r.on_data(msg.data)
            elif msg.type == WSMsgType.BINARY:
                await tunnel.on_agent_binary(r, msg.data)
            elif msg.type == WSMsgType.ERROR:
                break
    finally:
        if r.ws is ws:
            await tunnel.on_agent_gone(r)
            r.ws = None
            r.latest.clear()
            EVENTS.write("robot_offline", robot=r.name, ip=ip)
            async with r.cond:
                r.cond.notify_all()
    return ws


# --------------------------------------------------------------------------- rotas: alunos
async def connect(req: web.Request) -> web.Response:
    r = get_robot(req)
    data = await body_json(req)
    user = str(data.get("user", "")).strip()[:64]
    if not user:
        return err(400, "falta o campo 'user' (ex.: número de aluno)")
    key = ROBOT_KEYS.get(r.name, STUDENT_KEY)
    if key and str(data.get("key", "")).strip().lower() != key.lower():
        return err(403, f"chave inválida para o {r.name}")
    if r.locked:
        return err(423, f"o {r.name} está bloqueado pelo professor")
    s = Session(r.name, user, client_ip(req))
    r.sessions[s.id] = s
    EVENTS.write("connect", robot=r.name, user=user, ip=s.ip)
    await r.set_controller(s.id, "last to connect")
    return web.json_response({"session": s.id, "robot": r.name, "controller": True,
                              "online": r.ws is not None})


async def disconnect(req: web.Request) -> web.Response:
    r = get_robot(req)
    data = await body_json(req)
    await r.drop_session(str(data.get("session", "")), "left")
    return web.json_response({"ok": True})


async def cmd(req: web.Request) -> web.Response:
    r = get_robot(req)
    data = await body_json(req)
    s = get_session(r, data.get("session"))
    if s is None:
        return err(401, "sessão inválida ou expirada: faz connect outra vez")
    if r.controller != s.id:
        c = r.controller_session()
        return err(409, "não és tu quem controla o robô", controller=c.user if c else None)
    try:
        v, w = float(data.get("v", 0.0)), float(data.get("w", 0.0))
    except (TypeError, ValueError):
        return err(400, "v e w têm de ser números")
    if r.ws is None:
        return err(503, "robô offline")
    r.cmds += 1
    await r.send({"type": "cmd", "v": v, "w": w})
    return web.json_response({"ok": True})


async def topic(req: web.Request) -> web.Response:
    r = get_robot(req)
    name = req.match_info["topic"]
    s = get_session(r, req.query.get("session"))
    if s is None:
        return err(401, "sessão inválida ou expirada: faz connect outra vez")
    r.wanted[name] = now()
    if r.sent_subs is None or name not in r.sent_subs:
        await r.update_subs()

    try:
        after = int(req.query.get("after", "-1"))
    except ValueError:
        after = -1
    item = r.latest.get(name)
    if (item is None or item[0] <= after) and r.ws is not None:
        try:
            async with r.cond:
                await asyncio.wait_for(
                    r.cond.wait_for(lambda: (x := r.latest.get(name)) is not None and x[0] > after or r.ws is None),
                    timeout=LONGPOLL_MAX)
        except asyncio.TimeoutError:
            pass
        item = r.latest.get(name)
    if item is None:
        return err(503 if r.ws is None else 504,
                   "robô offline" if r.ws is None else f"ainda sem dados de '{name}'")
    return web.Response(body=item[1], content_type="application/json")


async def robot_status(req: web.Request) -> web.Response:
    return web.json_response(get_robot(req).status())


async def all_status(_req: web.Request) -> web.Response:
    return web.json_response({"robots": [r.status() for r in ROBOTS_BY_NAME.values()]})


async def healthz(_req: web.Request) -> web.Response:
    return web.Response(text="ok")


# --------------------------------------------------------------------------- rotas: gestão (professor)
ADMIN_MAX_FAILS = 10                 # tentativas falhadas (chave ou bilhete) por IP e por minuto
CONSOLE_TICKET_TTL = 30.0            # segundos
_fails: dict[str, list[float]] = {}  # ip -> horas das tentativas falhadas no último minuto
_tickets: dict[str, tuple[str, float]] = {}   # bilhete -> (robô, expira em)


def _throttled(ip: str) -> bool:
    t = now()
    recent = [x for x in _fails.get(ip, ()) if t - x < 60]
    if recent:
        _fails[ip] = recent
    else:
        _fails.pop(ip, None)
    return len(recent) >= ADMIN_MAX_FAILS


def _failed(ip: str) -> None:
    _fails.setdefault(ip, []).append(now())


def _too_many() -> web.HTTPTooManyRequests:
    return web.HTTPTooManyRequests(text=json.dumps({"error": "demasiadas tentativas falhadas: espera um minuto"}),
                                   content_type="application/json")


def require_admin(req: web.Request) -> None:
    ip = client_ip(req)
    if _throttled(ip):
        raise _too_many()
    key = req.headers.get("X-Admin-Key", "")
    if not ADMIN_KEY or not secrets.compare_digest(key.encode(), ADMIN_KEY.encode()):
        _failed(ip)
        raise web.HTTPUnauthorized(text=json.dumps({"error": "chave de administração inválida"}),
                                   content_type="application/json")


def console_enabled() -> bool:
    # a consola é uma shell no robô aberta à internet: só com uma ADMIN_KEY longa
    return len(ADMIN_KEY) >= 32


def new_console_ticket(robot: str) -> str:
    t = now()
    for k, (_r, exp) in list(_tickets.items()):
        if exp < t:
            del _tickets[k]
    ticket = secrets.token_urlsafe(24)
    _tickets[ticket] = (robot, t + CONSOLE_TICKET_TTL)
    return ticket


async def console_ws(req: web.Request) -> web.StreamResponse:
    """Consola web da página de gestão: /agent?console=<robot>&ticket=<bilhete>&cols=..&rows=..
    (entra por /agent porque é a única location do nginx com Upgrade)."""
    ip = client_ip(req)
    robot = req.query.get("console", "")
    if _throttled(ip):
        raise _too_many()
    entry = _tickets.pop(req.query.get("ticket", ""), None)       # uso único
    if not console_enabled() or entry is None or entry[0] != robot or entry[1] < now():
        _failed(ip)
        EVENTS.write("console_denied", ip=ip, robot=robot)
        raise web.HTTPForbidden(text="bilhete inválido ou expirado")

    def num(name: str, default: int) -> int:
        try:
            return max(10, min(int(req.query.get(name, default)), 500))
        except ValueError:
            return default

    return await tunnel.console_handler(req, robot, user="admin", cols=num("cols", 80), rows=num("rows", 24))


async def admin_redirect(_req: web.Request) -> web.Response:
    raise web.HTTPFound("/api/admin/")


async def admin_page(_req: web.Request) -> web.Response:
    return web.FileResponse(os.path.join(STATIC_DIR, "admin.html"),
                            headers={"Cache-Control": "no-cache", "X-Robots-Tag": "noindex"})


async def admin_status(req: web.Request) -> web.Response:
    require_admin(req)
    try:
        n = min(int(req.query.get("events", "100")), 1000)
    except ValueError:
        n = 100
    return web.json_response({"now": round(now(), 1),
                              "robots": [r.status(admin=True) for r in ROBOTS_BY_NAME.values()],
                              "consoles": tunnel.active(), "console_enabled": console_enabled(),
                              "events": EVENTS.tail(n)})


async def admin_action(req: web.Request) -> web.Response:
    require_admin(req)
    r = get_robot(req)
    action = req.match_info["action"]
    data = await body_json(req)
    if action == "stop":
        await r.send(STOP)
        EVENTS.write("admin_stop", robot=r.name)
    elif action == "kick":
        sid = str(data.get("session", ""))
        targets = list(r.sessions) if sid in ("", "all") else [sid]
        for s in targets:
            await r.drop_session(s, "kicked")
        await r.send(STOP)
    elif action in ("lock", "unlock"):
        await r.lock(action == "lock")
    elif action == "console-ticket":
        if not console_enabled():
            return err(403, "consola desligada: a ADMIN_KEY tem de ter pelo menos 32 caracteres")
        if r.ws is None:
            return err(503, f"o {r.name} está offline")
        return web.json_response({"ticket": new_console_ticket(r.name), "expires_s": CONSOLE_TICKET_TTL})
    else:
        return err(404, f"ação desconhecida: {action}")
    return web.json_response({"ok": True, "robot": r.status(admin=True)})


# --------------------------------------------------------------------------- manutenção
async def housekeeping(_app: web.Application):
    async def loop():
        while True:
            await asyncio.sleep(1)
            t = now()
            for r in ROBOTS_BY_NAME.values():
                for sid, s in list(r.sessions.items()):
                    if t - s.last_seen > SESSION_TIMEOUT:
                        await r.drop_session(sid, "timeout")
                await r.update_subs()
    task = asyncio.create_task(loop())
    yield
    task.cancel()


def make_app() -> web.Application:
    app = web.Application(client_max_size=64 * 1024)
    app.cleanup_ctx.append(housekeeping)
    tunnel.init(ROBOTS_BY_NAME, EVENTS, client_ip)
    app.add_routes([
        web.get("/healthz", healthz),
        web.get("/agent", agent_ws),
        web.get("/api/status", all_status),
        # gestão: antes das rotas /api/{robot}/..., senão "admin" era tratado como nome de robô
        web.get("/api/admin", admin_redirect),
        web.get("/api/admin/", admin_page),
        web.get("/", admin_page),
        web.get("/api/admin/status", admin_status),
        web.post("/api/admin/{robot}/{action}", admin_action),
        web.get("/api/{robot}/status", robot_status),
        web.post("/api/{robot}/connect", connect),
        web.post("/api/{robot}/disconnect", disconnect),
        web.post("/api/{robot}/cmd", cmd),
        web.get("/api/{robot}/{topic:.+}", topic),        # tópicos com "/" (oakd/stereo/image_raw)
    ])
    return app


if __name__ == "__main__":
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(message)s")
    if not AGENT_TOKEN:
        log.warning("AGENT_TOKEN vazio: qualquer pessoa pode fazer-se passar por um robô!")
    if ADMIN_KEY and not console_enabled():
        log.warning("ADMIN_KEY com menos de 32 caracteres: consola web desligada")
    web.run_app(make_app(), host=HOST, port=PORT, access_log=None)
