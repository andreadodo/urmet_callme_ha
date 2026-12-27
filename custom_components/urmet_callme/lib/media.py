"""SDP, SRTP (AES_CM_128_HMAC_SHA1_80) e ricezione H.264 per il fermo immagine."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import os
import struct
from dataclasses import dataclass

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_LOGGER = logging.getLogger(__name__)

SUITE = "AES_CM_128_HMAC_SHA1_80"
START_CODE = b"\x00\x00\x00\x01"


def _aes_ctr(key: bytes, iv: int, data: bytes) -> bytes:
    enc = Cipher(algorithms.AES(key), modes.CTR(iv.to_bytes(16, "big"))).encryptor()
    return enc.update(data)


def derive(master_key: bytes, master_salt: bytes, label: int, length: int) -> bytes:
    """Derivazione chiavi RFC 3711 (key derivation rate = 0)."""
    x = int.from_bytes(master_salt, "big") ^ (label << 48)
    return _aes_ctr(master_key, x << 16, bytes(length))


class Srtp:
    def __init__(self, inline: str) -> None:
        raw = base64.b64decode(inline)
        key, salt = raw[:16], raw[16:30]
        self.key = derive(key, salt, 0, 16)
        self.auth = derive(key, salt, 1, 20)
        self.salt = int.from_bytes(derive(key, salt, 2, 14), "big")
        self._highest: dict[int, int] = {}

    def _crypt(self, ssrc: int, index: int, data: bytes) -> bytes:
        return _aes_ctr(self.key, (self.salt << 16) ^ (ssrc << 64) ^ (index << 16), data)

    def encrypt(self, header: bytes, seq: int, ssrc: int, payload: bytes, roc: int = 0) -> bytes:
        """Cifra un pacchetto RTP (header di 12 byte, senza estensioni)."""
        body = header + self._crypt(ssrc, (roc << 16) | seq, payload)
        tag = hmac.new(self.auth, body + struct.pack("!I", roc), hashlib.sha1).digest()[:10]
        return body + tag

    def decrypt(self, packet: bytes) -> tuple[int, bool, int, int, bytes] | None:
        """Ritorna (indice, marker, payload type, ssrc, payload) o None."""
        if len(packet) < 22 or packet[0] >> 6 != 2:
            return None
        body, tag = packet[:-10], packet[-10:]
        seq, ssrc = struct.unpack("!H", body[2:4])[0], struct.unpack("!I", body[8:12])[0]
        highest = self._highest.get(ssrc, seq)
        roc = highest >> 16
        delta = seq - (highest & 0xFFFF)
        if delta < -32768:
            roc += 1
        elif delta > 32768:
            roc -= 1
        if roc < 0:
            return None
        expected = hmac.new(self.auth, body + struct.pack("!I", roc), hashlib.sha1).digest()[:10]
        if not hmac.compare_digest(expected, tag):
            return None
        offset = 12 + 4 * (body[0] & 0x0F)
        if body[0] & 0x10:
            offset += 4 + 4 * struct.unpack("!H", body[offset + 2:offset + 4])[0]
        index = (roc << 16) | seq
        self._highest[ssrc] = max(index, self._highest.get(ssrc, 0))
        payload = self._crypt(ssrc, index, body[offset:])
        if body[0] & 0x20 and payload:
            payload = payload[:-payload[-1]]
        return index, bool(body[1] & 0x80), body[1] & 0x7F, ssrc, payload


@dataclass
class Media:
    kind: str
    host: str
    port: int
    payloads: list[int]
    crypto: dict[str, tuple[int, str]]   # suite -> (tag, chiave inline)
    rtpmap: dict[int, str]


def parse_sdp(sdp: str) -> list[Media]:
    session_host, medias = "", []
    for line in sdp.replace("\r", "").split("\n"):
        if line.startswith("c=IN IP4 "):
            if medias:
                medias[-1].host = line.split()[2]
            else:
                session_host = line.split()[2]
        elif line.startswith("m="):
            parts = line[2:].split()
            medias.append(Media(parts[0], session_host, int(parts[1]),
                                [int(p) for p in parts[3:]], {}, {}))
        elif medias and line.startswith("a=crypto:"):
            parts = line[9:].split()
            medias[-1].crypto[parts[1]] = (int(parts[0]), parts[2][7:].split("|")[0])
        elif medias and line.startswith("a=rtpmap:"):
            number, name = line[9:].split(None, 1)
            medias[-1].rtpmap[int(number)] = name
    return medias


def new_key() -> str:
    return base64.b64encode(os.urandom(30)).decode()


class _Udp(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=2000)
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        if not self.queue.full():
            self.queue.put_nowait(data)


class MediaSession:
    """Porte RTP/RTCP locali per una chiamata."""

    def __init__(self) -> None:
        self.socks: dict[str, tuple[_Udp, _Udp]] = {}
        self.keys = {"audio": new_key(), "video": new_key()}
        self._tasks: list[asyncio.Task] = []

    async def open(self, local_ip: str) -> None:
        loop = asyncio.get_running_loop()
        for kind in ("audio", "video"):
            pair = []
            for _ in range(2):
                _, proto = await loop.create_datagram_endpoint(_Udp, local_addr=(local_ip, 0))
                pair.append(proto)
            self.socks[kind] = (pair[0], pair[1])

    def _port(self, kind: str, index: int = 0) -> int:
        return self.socks[kind][index].transport.get_extra_info("sockname")[1]

    def sdp(self, user: str, ip: str, offer: list[Media] | None = None) -> str:
        """Offerta (offer=None) oppure risposta a un'offerta ricevuta."""
        sid = int.from_bytes(os.urandom(3), "big")
        lines = ["v=0", f"o={user} {sid} {sid} IN IP4 {ip}", "s=Talk", f"c=IN IP4 {ip}", "t=0 0"]
        wanted = offer or [Media("audio", "", 0, [8, 0], {}, {}),
                           Media("video", "", 0, [97], {}, {97: "H264/90000"})]
        for media in wanted:
            if media.kind == "audio":
                payloads = [p for p in media.payloads if p in (8, 0)][:1] if offer else [8, 0]
            else:
                payloads = [p for p in media.payloads
                            if media.rtpmap.get(p, "").upper().startswith("H264")][:1]
            if media.kind not in self.socks or not payloads or (offer and SUITE not in media.crypto):
                lines.append(f"m={media.kind} 0 RTP/SAVP {media.payloads[0]}")
                continue
            tag = media.crypto[SUITE][0] if offer else 1
            lines += [f"m={media.kind} {self._port(media.kind)} RTP/SAVP {' '.join(map(str, payloads))}",
                      f"a=rtcp:{self._port(media.kind, 1)}",
                      f"a=crypto:{tag} {SUITE} inline:{self.keys[media.kind]}"]
            if media.kind == "video":
                lines += [f"a=rtpmap:{payloads[0]} H264/90000",
                          f"a=fmtp:{payloads[0]} profile-level-id=42801F"]
                if offer:
                    lines.append("a=recvonly")
        return "\r\n".join(lines) + "\r\n"

    def punch(self, remote: list[Media]) -> None:
        """STUN, audio muto e piccoli pacchetti video, per aprire il percorso nel relay."""
        async def stun() -> None:
            while True:
                for media in remote:
                    if media.port and media.kind in self.socks:
                        for i, proto in enumerate(self.socks[media.kind]):
                            packet = struct.pack("!HHI", 0x0011, 0, 0x2112A442) + os.urandom(12)
                            proto.transport.sendto(packet, (media.host, media.port + i))
                await asyncio.sleep(0.5)

        async def silence(media: Media, payload_type: int) -> None:
            srtp = Srtp(self.keys["audio"])
            ssrc = int.from_bytes(os.urandom(4), "big")
            data = bytes([0xD5 if payload_type == 8 else 0xFF]) * 160
            transport = self.socks["audio"][0].transport
            count = 0
            while True:
                seq, roc = count & 0xFFFF, count >> 16
                header = struct.pack("!BBHII", 0x80, payload_type, seq,
                                     (count * 160) & 0xFFFFFFFF, ssrc)
                transport.sendto(srtp.encrypt(header, seq, ssrc, data, roc), (media.host, media.port))
                count += 1
                await asyncio.sleep(0.02)

        async def video_keepalive(media: Media, payload_type: int) -> None:
            srtp = Srtp(self.keys["video"])
            ssrc = int.from_bytes(os.urandom(4), "big")
            transport = self.socks["video"][0].transport
            count = 0
            while True:
                seq, roc = count & 0xFFFF, count >> 16
                header = struct.pack("!BBHII", 0x80, 0x80 | payload_type, seq,
                                     (count * 18000) & 0xFFFFFFFF, ssrc)
                # access unit delimiter: un NAL vuoto, non contiene immagini
                transport.sendto(srtp.encrypt(header, seq, ssrc, b"\x09\x10", roc),
                                 (media.host, media.port))
                count += 1
                await asyncio.sleep(0.2)

        self._tasks.append(asyncio.create_task(stun()))
        for media in remote:
            if (media.kind == "video" and media.port and media.payloads and SUITE in media.crypto
                    and "video" in self.socks):
                self._tasks.append(asyncio.create_task(video_keepalive(media, media.payloads[0])))
            payload = next((p for p in media.payloads if p in (8, 0)), None)
            if media.kind == "audio" and media.port and payload is not None and SUITE in media.crypto:
                self._tasks.append(asyncio.create_task(silence(media, payload)))

    def close(self) -> None:
        for task in self._tasks:
            task.cancel()
        for pair in self.socks.values():
            for proto in pair:
                proto.transport.close()


class H264Assembler:
    """RTP -> Annex B (RFC 6184), con un piccolo buffer di riordino."""

    def __init__(self) -> None:
        self.out = bytearray()
        self._buffer: dict[int, tuple[bool, bytes]] = {}
        self._next: int | None = None
        self._fragment: bytearray | None = None
        self._sps = self._idr = False

    def add(self, index: int, marker: bool, payload: bytes) -> bool:
        """True quando c'è almeno un fotogramma chiave completo."""
        if self._next is None:
            self._next = index
        if index < self._next:
            return False
        self._buffer[index] = (marker, payload)
        if len(self._buffer) > 32:
            self._next, self._fragment = min(self._buffer), None
            self._idr = False
        while self._next in self._buffer:
            marker, data = self._buffer.pop(self._next)
            self._next += 1
            self._payload(data)
            if marker and self._idr:
                return True
        return False

    def _payload(self, data: bytes) -> None:
        if not data:
            return
        kind = data[0] & 0x1F
        if 1 <= kind <= 23:
            self._nal(data)
        elif kind == 24:                      # STAP-A
            pos = 1
            while pos + 2 <= len(data):
                size = struct.unpack("!H", data[pos:pos + 2])[0]
                self._nal(data[pos + 2:pos + 2 + size])
                pos += 2 + size
        elif kind == 28 and len(data) > 2:    # FU-A
            if data[1] & 0x80:
                self._fragment = bytearray([(data[0] & 0xE0) | (data[1] & 0x1F)])
            if self._fragment is None:
                return
            self._fragment += data[2:]
            if data[1] & 0x40:
                self._nal(bytes(self._fragment))
                self._fragment = None

    def _nal(self, nal: bytes) -> None:
        if not nal:
            return
        kind = nal[0] & 0x1F
        if kind == 7:
            self._sps = True
        if not self._sps:
            return
        if kind == 5:
            self._idr = True
        self.out += START_CODE + nal


@dataclass
class VideoStats:
    packets: int = 0      # datagrammi ricevuti
    decrypted: int = 0    # RTP autenticati
    frames: int = 0       # JPEG prodotti


async def stream_video(session: MediaSession, key: str, ffmpeg: str, on_frame,
                       stats: VideoStats, started: asyncio.Event) -> None:
    """SRTP H.264 -> fotogrammi JPEG, finché il task non viene annullato."""
    # niente "-fflags nobuffer": butta i pacchetti letti durante l'analisi, cioè l'unico
    # fotogramma chiave iniziale, e l'immagine non compare mai
    proc = await asyncio.create_subprocess_exec(
        ffmpeg, "-loglevel", "error", "-flags", "low_delay",
        "-probesize", "32", "-analyzeduration", "0", "-threads", "1", "-f", "h264", "-i", "pipe:0",
        "-f", "image2pipe", "-vcodec", "mjpeg", "-pix_fmt", "yuvj420p", "-q:v", "5", "-flush_packets", "1", "pipe:1",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE)

    async def read() -> None:
        buffer = bytearray()
        while chunk := await proc.stdout.read(65536):
            buffer += chunk
            while (end := buffer.find(b"\xff\xd9")) >= 0:
                on_frame(bytes(buffer[:end + 2]))
                del buffer[:end + 2]

    errors: list[str] = []

    async def read_errors() -> None:
        while line := await proc.stderr.readline():
            errors.append(line.decode(errors="replace").strip())
            del errors[:-5]

    reader = asyncio.create_task(read())
    error_reader = asyncio.create_task(read_errors())
    try:
        srtp, assembler, ssrc = Srtp(key), H264Assembler(), None
        queue = session.socks["video"][0].queue
        while True:
            packet = await queue.get()
            if len(packet) > 1 and 72 <= packet[1] & 0x7F <= 76:
                continue                      # RTCP multiplexato
            stats.packets += 1
            if not (decoded := srtp.decrypt(packet)):
                continue
            stats.decrypted += 1
            started.set()
            index, marker, _, source, payload = decoded
            if source != ssrc:                # nuovo flusso (es. cambio telecamera)
                ssrc, assembler = source, H264Assembler()
            assembler.add(index, marker, payload)
            if assembler.out:
                proc.stdin.write(bytes(assembler.out))
                assembler.out.clear()
                await proc.stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        _LOGGER.warning("ffmpeg si è chiuso durante il video")
    finally:
        reader.cancel()
        error_reader.cancel()
        if errors and not stats.frames:
            _LOGGER.warning("ffmpeg: %s", " | ".join(errors))
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
