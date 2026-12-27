"""Client SIP minimale su TLS, sufficiente a parlare con il Flexisip di Urmet."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import secrets
import ssl
import uuid
from dataclasses import dataclass, field

_LOGGER = logging.getLogger(__name__)

USER_AGENT = "UrmetCallForwarding-Android/4.7.1-1"
KEEPALIVE = 30
REGISTER_EXPIRES = 600
FIRST_REPLY = 6      # s: senza alcuna risposta a un INVITE la connessione è morta
ALLOW = "INVITE, ACK, CANCEL, OPTIONS, BYE, MESSAGE, INFO"

_COMPACT = {"v": "via", "f": "from", "t": "to", "i": "call-id", "m": "contact",
            "l": "content-length", "c": "content-type", "k": "supported"}
_NAMES = {"via": "Via", "from": "From", "to": "To", "call-id": "Call-ID", "cseq": "CSeq"}


class SipError(Exception):
    """Errore di protocollo o di rete."""


class AuthError(SipError):
    """Credenziali rifiutate."""


def md5(text: str) -> str:
    return hashlib.md5(text.encode()).hexdigest()


def make_ha1(username: str, realm: str, password: str) -> str:
    return md5(f"{username}:{realm}:{password}")


def token(n: int = 6) -> str:
    return secrets.token_hex(n)


def uri_of(value: str) -> str:
    """Estrae l'URI da un header From/To/Contact."""
    match = re.search(r"<([^>]*)>", value)
    return match.group(1) if match else value.split(";")[0].strip()


def user_of(value: str) -> str:
    match = re.match(r"sips?:([^@;>]+)@", uri_of(value))
    return match.group(1) if match else ""


def tag_of(value: str) -> str | None:
    match = re.search(r">[^>]*;\s*tag=([^;,\s]+)", value) or re.search(r";\s*tag=([^;,\s]+)", value)
    return match.group(1) if match else None


@dataclass
class Message:
    start: str
    headers: list[tuple[str, str]] = field(default_factory=list)
    body: bytes = b""

    @property
    def is_response(self) -> bool:
        return self.start.startswith("SIP/2.0")

    @property
    def status(self) -> int:
        return int(self.start.split()[1])

    @property
    def method(self) -> str:
        if self.is_response:
            return self.header("cseq").split()[1]
        return self.start.split()[0]

    def all(self, name: str) -> list[str]:
        return [v for k, v in self.headers if k == name.lower()]

    def header(self, name: str, default: str = "") -> str:
        values = self.all(name)
        return values[0] if values else default

    def list_header(self, name: str) -> list[str]:
        """Header ripetibili, anche separati da virgola (Record-Route, Contact)."""
        out: list[str] = []
        for value in self.all(name):
            out += [p.strip() for p in re.split(r",(?=\s*(?:<|\"|sips?:))", value)]
        return out

    @property
    def branch(self) -> str:
        match = re.search(r"branch=([^;,\s]+)", self.header("via"))
        return match.group(1) if match else ""

    @staticmethod
    def parse(head: bytes, body: bytes = b"") -> "Message":
        lines = head.decode("utf-8", "replace").split("\r\n")
        msg = Message(lines[0], body=body)
        for line in lines[1:]:
            if not line:
                continue
            if line[0] in " \t" and msg.headers:
                key, value = msg.headers[-1]
                msg.headers[-1] = (key, f"{value} {line.strip()}")
                continue
            key, _, value = line.partition(":")
            key = key.strip().lower()
            msg.headers.append((_COMPACT.get(key, key), value.strip()))
        return msg


def build(start: str, headers: list[tuple[str, str]], body: bytes = b"") -> bytes:
    lines = [start] + [f"{k}: {v}" for k, v in headers]
    lines.append(f"Content-Length: {len(body)}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


async def read_message(reader: asyncio.StreamReader) -> Message:
    """Legge un messaggio da uno stream, saltando i CRLF di keepalive."""
    while True:
        line = await reader.readline()
        if not line:
            raise ConnectionError("connessione chiusa")
        if line.strip():
            break
    head = line
    while not head.endswith(b"\r\n\r\n"):
        line = await reader.readline()
        if not line:
            raise ConnectionError("connessione chiusa")
        head += line
        if len(head) > 65536:
            raise ConnectionError("header troppo lunghi")
    msg = Message.parse(head)
    length = int(msg.header("content-length", "0") or 0)
    if length > 1_000_000:
        raise ConnectionError("corpo troppo grande")
    if length:
        msg.body = await reader.readexactly(length)
    return msg


@dataclass
class Dialog:
    call_id: str
    local: str          # header From delle nostre richieste (con tag)
    remote: str         # header To delle nostre richieste (con tag)
    target: str         # Contact remoto
    routes: list[str]
    cseq: int
    ended: asyncio.Event = field(default_factory=asyncio.Event)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)   # un CSeq per volta


class SipClient:
    """Una registrazione SIP persistente."""

    def __init__(self, username: str, ha1: str, *, domain: str = "sip.urmet.com",
                 host: str | None = None, port: int = 5061,
                 ssl_context: ssl.SSLContext | None = None, use_tls: bool = True,
                 instance_id: str | None = None) -> None:
        self.username, self.ha1, self.domain = username, ha1, domain
        self.host, self.port = host or domain, port
        self.use_tls, self._ssl = use_tls, ssl_context
        self.instance_id = instance_id or str(uuid.uuid4())
        self.aor = f"sip:{username}@{domain}"
        self.on_request = None          # coroutine(Message)
        self.on_state = None            # callback(bool)
        self.registered = asyncio.Event()
        self.last_error: Exception | None = None
        self.local_ip = "0.0.0.0"
        self._writer: asyncio.StreamWriter | None = None
        self._task: asyncio.Task | None = None
        self._tasks: set[asyncio.Task] = set()
        self._pending: dict[tuple[str, str], asyncio.Queue] = {}
        self._acks: dict[str, bytes] = {}
        self.dialogs: dict[str, Dialog] = {}
        self._contact_host = "0.0.0.0:5061"
        self._reg_call_id = token(10)
        self._reg_cseq = 0
        self._reg_from_tag = token()

    # ---- ciclo di vita -------------------------------------------------

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    async def wait_registered(self, timeout: float = 20) -> None:
        try:
            await asyncio.wait_for(self.registered.wait(), timeout)
        except asyncio.TimeoutError:
            if isinstance(self.last_error, AuthError):
                raise self.last_error from None
            raise SipError(f"registrazione non riuscita: {self.last_error}") from None

    async def stop(self) -> None:
        if self.registered.is_set():
            try:
                await asyncio.wait_for(self._register(0), 5)
            except (SipError, OSError, asyncio.TimeoutError) as err:
                _LOGGER.debug("Deregistrazione fallita: %s", err)
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        for task in list(self._tasks):
            task.cancel()

    def spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._done)
        return task

    def _done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception():
            _LOGGER.warning("Errore in un task SIP: %r", task.exception())

    async def _run(self) -> None:
        delay = 2
        while True:
            helpers: list[asyncio.Task] = []
            try:
                ctx = None
                if self.use_tls:
                    ctx = self._ssl or await asyncio.get_running_loop().run_in_executor(
                        None, ssl.create_default_context)
                reader, self._writer = await asyncio.wait_for(asyncio.open_connection(
                    self.host, self.port, ssl=ctx,
                    server_hostname=self.domain if ctx else None), 15)
                sockname = self._writer.get_extra_info("sockname")
                self.local_ip = sockname[0]
                self._contact_host = f"{sockname[0]}:{sockname[1]}"
                helpers = [asyncio.create_task(self._refresh()), asyncio.create_task(self._keepalive())]
                while True:
                    self._dispatch(await read_message(reader))
                    if self.registered.is_set():
                        delay = 2
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - si ritenta sempre
                if not isinstance(self.last_error, AuthError):
                    self.last_error = err
                _LOGGER.debug("Connessione SIP persa: %r", err)
            finally:
                for task in helpers:
                    task.cancel()
                self._set_state(False)
                for queue in self._pending.values():
                    queue.put_nowait(None)
                for dialog in self.dialogs.values():
                    dialog.ended.set()
                if self._writer:
                    self._writer.close()
                    self._writer = None
            # credenziali errate: non martellare il server
            await asyncio.sleep(300 if isinstance(self.last_error, AuthError) else delay)
            delay = min(delay * 2, 60)

    def _set_state(self, value: bool) -> None:
        if value == self.registered.is_set():
            return
        if value:
            self.registered.set()
        else:
            self.registered.clear()
        if self.on_state:
            self.on_state(value)

    async def _keepalive(self) -> None:
        while True:
            await asyncio.sleep(KEEPALIVE)
            self.send_raw(b"\r\n\r\n")

    async def _refresh(self) -> None:
        try:
            while True:
                expires = await self._register(REGISTER_EXPIRES)
                self.last_error = None
                self._set_state(True)
                await asyncio.sleep(max(30, expires - 60))
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            self.last_error = err
            _LOGGER.warning("Registrazione SIP fallita: %s", err)
            if self._writer:
                self._writer.close()

    def contact(self) -> str:
        return (f"<sip:{self.username}@{self._contact_host};transport=tls>;"
                f'+sip.instance="<urn:uuid:{self.instance_id}>"')

    async def _register(self, expires: int) -> int:
        for _ in range(2):
            self._reg_cseq += 1
            headers = [("From", f"<{self.aor}>;tag={self._reg_from_tag}"), ("To", f"<{self.aor}>"),
                       ("Contact", self.contact()), ("Expires", str(expires)),
                       ("Supported", "outbound, gruu, path")]
            response, _auth, cseq = await self.request(
                "REGISTER", f"sip:{self.domain}", headers,
                call_id=self._reg_call_id, cseq=self._reg_cseq)
            self._reg_cseq = cseq
            if response.status != 200:
                raise SipError(f"REGISTER: {response.start}")
            # dietro NAT: ripubblica il Contact con l'indirizzo visto dal server
            via = response.header("via")
            ip = re.search(r"received=([^;,\s]+)", via)
            port = re.search(r"rport=(\d+)", via)
            seen = f"{ip.group(1)}:{port.group(1)}" if ip and port else self._contact_host
            if not expires or seen == self._contact_host:
                break
            # stesso +sip.instance: il nuovo Contact sostituisce il precedente
            self._contact_host = seen
        match = re.search(rf"{re.escape(self.instance_id)}[^,]*?;\s*expires=(\d+)",
                          ", ".join(response.all("contact")))
        value = match.group(1) if match else response.header("expires", str(expires))
        return min(int(value), REGISTER_EXPIRES)

    # ---- invio ---------------------------------------------------------

    def reconnect(self) -> None:
        """Butta la connessione TLS: il ciclo principale ne apre una nuova."""
        _LOGGER.warning("Connessione SIP inattiva, mi ricollego")
        self._set_state(False)
        if self._writer:
            self._writer.close()

    def send_raw(self, data: bytes) -> None:
        if not self._writer or self._writer.is_closing():
            raise ConnectionError("non connesso")
        self._writer.write(data)

    def _via(self, branch: str) -> str:
        return f"SIP/2.0/{'TLS' if self.use_tls else 'TCP'} {self._contact_host};alias;rport;branch={branch}"

    def _authorization(self, challenge: str, method: str, uri: str) -> str:
        params = {k.lower(): a or b for k, a, b in
                  re.findall(r'(\w+)\s*=\s*(?:"([^"]*)"|([^\s,]+))', challenge)}
        cnonce, nc = token(8), "00000001"
        ha2 = md5(f"{method}:{uri}")
        value = (f'Digest realm="{params["realm"]}", nonce="{params["nonce"]}", algorithm=MD5, '
                 f'username="{self.username}", uri="{uri}"')
        if "qop" in params:
            digest = md5(f"{self.ha1}:{params['nonce']}:{nc}:{cnonce}:auth:{ha2}")
            value += f', cnonce="{cnonce}", nc={nc}, qop=auth'
        else:
            digest = md5(f"{self.ha1}:{params['nonce']}:{ha2}")
        if "opaque" in params:
            value += f', opaque="{params["opaque"]}"'
        return f'{value}, response="{digest}"'

    async def request(self, method: str, uri: str, headers: list[tuple[str, str]],
                      body: bytes = b"", *, call_id: str, cseq: int, timeout: float = 32,
                      ) -> tuple[Message, tuple[str, str] | None, int]:
        """Invia una richiesta, gestisce l'autenticazione e attende la risposta finale."""
        auth: tuple[str, str] | None = None
        for attempt in range(3):
            branch = "z9hG4bK." + token(8)
            via = self._via(branch)
            full = [("Via", via), ("Max-Forwards", "70"), *headers,
                    ("Call-ID", call_id), ("CSeq", f"{cseq} {method}"),
                    ("User-Agent", USER_AGENT)]
            if auth:
                full.append(auth)
            queue: asyncio.Queue = asyncio.Queue()
            self._pending[(branch, method)] = queue
            try:
                self.send_raw(build(f"{method} {uri} SIP/2.0", full, body))
                provisional = False
                try:
                    while True:
                        first = method == "INVITE" and not provisional
                        try:
                            response = await asyncio.wait_for(
                                queue.get(), min(timeout, FIRST_REPLY) if first else timeout)
                        except asyncio.TimeoutError:
                            if first:
                                self.reconnect()
                                raise ConnectionError("il server SIP non risponde") from None
                            raise
                        if response is None:
                            raise ConnectionError("connessione persa")
                        if response.status >= 200:
                            break
                        provisional = True
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    if method == "INVITE" and provisional:
                        self.send_raw(build(f"CANCEL {uri} SIP/2.0", [
                            ("Via", via), ("Max-Forwards", "70"),
                            *[(k, v) for k, v in headers if k in ("From", "To", "Route")],
                            ("Call-ID", call_id), ("CSeq", f"{cseq} CANCEL")]))
                    raise
            finally:
                self._pending.pop((branch, method), None)

            if method == "INVITE" and response.status >= 300:
                # ACK di una risposta negativa: stesso branch
                self.send_raw(build(f"ACK {uri} SIP/2.0", [
                    ("Via", via), ("Max-Forwards", "70"),
                    *[(k, v) for k, v in headers if k in ("From", "Route")],
                    ("To", response.header("to")),
                    ("Call-ID", call_id), ("CSeq", f"{cseq} ACK")]))
            if response.status not in (401, 407):
                return response, auth, cseq
            if attempt == 2:
                break
            proxy = response.status == 407
            challenges = response.all("proxy-authenticate" if proxy else "www-authenticate")
            challenge = next((c for c in challenges if "SHA-256" not in c.upper()), None)
            if not challenge:
                raise AuthError("nessuna challenge MD5")
            auth = ("Proxy-Authorization" if proxy else "Authorization",
                    self._authorization(challenge, method, uri))
            cseq += 1
        raise AuthError("credenziali SIP rifiutate")

    async def message(self, uri: str, text: str) -> int:
        headers = [("From", f"<{self.aor}>;tag={token()}"), ("To", f"<{uri}>"),
                   ("Content-Type", "text/plain")]
        response, _, _ = await self.request("MESSAGE", uri, headers, text.encode(),
                                            call_id=token(10), cseq=20)
        return response.status

    async def invite(self, uri: str, sdp: str, extra: list[tuple[str, str]],
                     timeout: float = 30) -> tuple[Dialog, Message]:
        call_id, local = token(10), f"<{self.aor}>;tag={token()}"
        headers = [("From", local), ("To", f"<{uri}>"), ("Contact", self.contact()),
                   ("Allow", ALLOW), ("Content-Type", "application/sdp"), *extra]
        response, auth, cseq = await self.request("INVITE", uri, headers, sdp.encode(),
                                                  call_id=call_id, cseq=20, timeout=timeout)
        if response.status >= 300:
            raise SipError(f"chiamata rifiutata: {response.start[8:]}")
        target = uri_of(response.header("contact", uri))
        routes = list(reversed(response.list_header("record-route")))
        dialog = Dialog(call_id, local, response.header("to"), target, routes, cseq)
        ack = [("Via", self._via("z9hG4bK." + token(8))), ("Max-Forwards", "70"),
               ("From", local), ("To", dialog.remote), ("Call-ID", call_id), ("CSeq", f"{cseq} ACK"),
               *[("Route", r) for r in routes]]
        if auth:
            ack.append(auth)
        self._acks[call_id] = build(f"ACK {target} SIP/2.0", ack)
        self.send_raw(self._acks[call_id])
        self.dialogs[call_id] = dialog
        return dialog, response

    async def in_dialog(self, dialog: Dialog, method: str, body: bytes = b"",
                        content_type: str | None = None,
                        extra: list[tuple[str, str]] | None = None) -> int:
        headers = [("From", dialog.local), ("To", dialog.remote),
                   *[("Route", r) for r in dialog.routes], *(extra or [])]
        if content_type:
            headers.append(("Content-Type", content_type))
        async with dialog.lock:
            response, _, dialog.cseq = await self.request(
                method, dialog.target, headers, body, call_id=dialog.call_id,
                cseq=dialog.cseq + 1, timeout=10)
        return response.status

    async def hangup(self, dialog: Dialog) -> None:
        try:
            if not dialog.ended.is_set():
                await self.in_dialog(dialog, "BYE")
        except (SipError, OSError, asyncio.TimeoutError) as err:
            _LOGGER.debug("BYE fallito: %s", err)
        finally:
            dialog.ended.set()
            self.dialogs.pop(dialog.call_id, None)
            self._acks.pop(dialog.call_id, None)

    def reply(self, req: Message, status: int, reason: str, *, to_tag: str | None = None,
              headers: list[tuple[str, str]] | None = None, body: bytes = b"") -> None:
        out = [(_NAMES["via"], v) for v in req.all("via")]
        to = req.header("to")
        if to_tag and not tag_of(to):
            to += f";tag={to_tag}"
        out += [("From", req.header("from")), ("To", to), ("Call-ID", req.header("call-id")),
                ("CSeq", req.header("cseq"))]
        out += [("Record-Route", r) for r in req.all("record-route")]
        out += [("User-Agent", USER_AGENT), *(headers or [])]
        self.send_raw(build(f"SIP/2.0 {status} {reason}", out, body))

    # ---- ricezione -----------------------------------------------------

    def _dispatch(self, msg: Message) -> None:
        if msg.is_response:
            queue = self._pending.get((msg.branch, msg.method))
            if queue:
                queue.put_nowait(msg)
            elif msg.method == "INVITE" and 200 <= msg.status < 300:
                if ack := self._acks.get(msg.header("call-id")):
                    self.send_raw(ack)          # 200 ritrasmesso
            return
        if msg.method == "BYE" and (dialog := self.dialogs.get(msg.header("call-id"))):
            self.reply(msg, 200, "Ok")
            dialog.ended.set()
            return
        if msg.method == "OPTIONS":
            self.reply(msg, 200, "Ok", headers=[("Allow", ALLOW)])
            return
        if self.on_request:
            self.spawn(self.on_request(msg))
