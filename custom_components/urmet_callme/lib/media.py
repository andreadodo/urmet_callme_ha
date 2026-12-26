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
        self._punch: asyncio.Task | None = None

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
                          f"a=fmtp:{payloads[0]} profile-level-id=42801F", "a=recvonly"]
        return "\r\n".join(lines) + "\r\n"

    def punch(self, remote: list[Media]) -> None:
        """STUN binding indication periodiche: aprono NAT e relay, come fa l'app."""
        async def run() -> None:
            while True:
                for media in remote:
                    if media.port and media.kind in self.socks:
                        for i, proto in enumerate(self.socks[media.kind]):
                            packet = struct.pack("!HHI", 0x0011, 0, 0x2112A442) + os.urandom(12)
                            proto.transport.sendto(packet, (media.host, media.port + i))
                await asyncio.sleep(0.5)
        self._punch = asyncio.create_task(run())

    def close(self) -> None:
        if self._punch:
            self._punch.cancel()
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


async def receive_keyframe(session: MediaSession, key: str, timeout: float) -> bytes | None:
    srtp, assembler = Srtp(key), H264Assembler()
    queue = session.socks["video"][0].queue
    loop = asyncio.get_running_loop()
    deadline, ssrc = loop.time() + timeout, None
    while (left := deadline - loop.time()) > 0:
        try:
            packet = await asyncio.wait_for(queue.get(), left)
        except asyncio.TimeoutError:
            break
        if len(packet) > 1 and 72 <= packet[1] & 0x7F <= 76:
            continue                          # RTCP multiplexato
        decoded = srtp.decrypt(packet)
        if not decoded:
            continue
        index, marker, _, source, payload = decoded
        ssrc = source if ssrc is None else ssrc
        if source == ssrc and assembler.add(index, marker, payload):
            return bytes(assembler.out)
    return None


async def h264_to_jpeg(data: bytes, ffmpeg: str = "ffmpeg") -> bytes | None:
    proc = await asyncio.create_subprocess_exec(
        ffmpeg, "-loglevel", "error", "-f", "h264", "-i", "pipe:0", "-frames:v", "1",
        "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(data), 10)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return None
    if not out:
        _LOGGER.warning("ffmpeg non ha prodotto immagini: %s", err.decode(errors="replace")[-300:])
    return out or None
