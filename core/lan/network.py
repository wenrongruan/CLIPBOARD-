"""LAN-only discovery, TLS pairing and transport. All sockets live on one asyncio loop."""
import asyncio
import collections
import contextlib
import ipaddress
import json
import logging
import secrets
import socket
import struct
import threading

from . import identity

PORT = 46783
SERVICE = "_sc-lan._tcp.local."
HEADER = struct.Struct("!QcI")
VIDEO_HEADER = struct.Struct("!HBBI")
MAX_CLIP = 16 * 1024 * 1024
MAX_VIDEO_PACKET = 4 * 1024 * 1024
MAX_PIXELS = 24_000_000
VIDEO_CODEC_H264 = 1
logger = logging.getLogger(__name__)


def _set_nodelay(writer):
    sock = writer.get_extra_info("socket")
    if sock is not None:
        with contextlib.suppress(OSError, AttributeError):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)


def local_ip(address):
    try:
        ip = ipaddress.IPv4Address(address)
        return ip.is_private and not (ip.is_unspecified or ip.is_multicast or ip.is_reserved)
    except ValueError:
        return False


def addresses():
    import ifaddr
    return sorted({ip.ip for adapter in ifaddr.get_adapters() for ip in adapter.ips
                   if ip.is_IPv4 and local_ip(ip.ip) and not ip.ip.startswith("127.")})


async def discover(server, name, cert, found):
    from zeroconf import IPVersion, ServiceInfo, ServiceStateChange
    from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf

    zc = AsyncZeroconf(ip_version=IPVersion.V4Only)
    browser = None
    tasks = set()

    async def resolve(instance):
        info = AsyncServiceInfo(SERVICE, instance)
        if await info.async_request(zc.zeroconf, 1800):
            for ip in info.parsed_addresses():
                if local_ip(ip) and info.port == PORT:
                    label = info.properties.get(b"name") or b""
                    found(instance, label.decode("utf8", "replace")[:48], ip)

    def changed(zeroconf, service_type, name, state_change):
        if state_change is ServiceStateChange.Removed:
            found(name, "", "")
        else:
            task = asyncio.create_task(resolve(name))
            tasks.add(task)
            task.add_done_callback(tasks.discard)

    try:
        if server:
            tag = identity.fingerprint(cert).hex()[:20]
            info = ServiceInfo(SERVICE, f"{tag}.{SERVICE}", port=PORT,
                               parsed_addresses=addresses(), server=f"{tag}.local.",
                               properties={"name": name[:48]})
            await zc.async_register_service(info)
        else:
            browser = AsyncServiceBrowser(zc.zeroconf, SERVICE, handlers=[changed])
        await asyncio.Future()
    finally:
        if browser:
            await browser.async_cancel()
        for task in tasks:
            task.cancel()
        await zc.async_close()


def encode_clip(kind, value, limit):
    if kind == "text":
        data = value.encode("utf-8")
    else:
        from PySide6.QtCore import QBuffer, QIODevice
        buffer = QBuffer()
        buffer.open(QIODevice.WriteOnly)
        if not value.save(buffer, "PNG"):
            raise ValueError("PNG encode")
        data = bytes(buffer.data())
        if limit and len(data) > limit * 1024:
            raise ValueError("Image size")
    if not 0 < len(data) <= MAX_CLIP:
        raise ValueError("Clipboard size")
    return data


def decode_clip(kind, data):
    if kind == b"t":
        return "text", data.decode("utf-8")
    from PySide6.QtGui import QImage
    if (
        kind != b"i"
        or len(data) < 24
        or not data.startswith(b"\x89PNG\r\n\x1a\n")
        or data[12:16] != b"IHDR"
    ):
        raise ValueError("Invalid type")
    width, height = struct.unpack_from("!II", data, 16)
    if width <= 0 or height <= 0 or width * height > MAX_PIXELS:
        raise ValueError("Image size")
    image = QImage.fromData(data, "PNG")
    if image.isNull():
        raise ValueError("Invalid PNG")
    return "images", image


class Network(threading.Thread):
    def __init__(self, options, emit, *, port=PORT, identity_loader=identity.load_identity):
        super().__init__(daemon=True, name="LAN")
        self.options = options
        self.server = not options.lan_controller
        self.peer = options.lan_peer_cert
        self.port = port
        self.load = identity_loader
        self.emit = emit
        self.loop = None
        self.closed = threading.Event()
        self.commands = asyncio.Queue(maxsize=1024)
        self.clips = asyncio.Queue(maxsize=1)
        self.addresses = asyncio.Queue(maxsize=32)
        self.answer = asyncio.Queue(maxsize=1)
        self._video_lock = threading.Lock()
        self._video_queue = collections.deque()
        self._video_seq = 0
        self._aux_ready = None
        self._video_sink = None
        self.verified = False
        self.writers = []

    def set_video_sink(self, sink):
        self._video_sink = sink

    def video_backlog(self):
        with self._video_lock:
            return len(self._video_queue)

    def clear_video(self):
        with self._video_lock:
            self._video_queue.clear()

    def send_video(self, stream_id, flags, pts_ms, payload, codec=VIDEO_CODEC_H264):
        if self.closed.is_set() or not payload:
            return
        if len(payload) > MAX_VIDEO_PACKET - VIDEO_HEADER.size:
            logger.warning("Dropping oversized LAN video packet (%d bytes)", len(payload))
            return
        with self._video_lock:
            if len(self._video_queue) >= 32:
                logger.debug("Dropping LAN video packet due to send queue backlog")
                return
            self._video_queue.append((stream_id & 0xFFFF, flags & 0xFF, codec & 0xFF, pts_ms & 0xFFFFFFFF, payload))
        if self.loop and self._aux_ready is not None:
            with contextlib.suppress(RuntimeError):
                self.loop.call_soon_threadsafe(self._aux_ready.set)

    def report(self, event, value=None):
        if not self.closed.is_set():
            self.emit(self, event, value)

    def run(self):
        try:
            asyncio.run(self._run())
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.warning("LAN session ended (%s)", type(exc).__name__)
            self.report("ended", "offline" if self.verified else "failed")
        finally:
            self.closed.set()
            self.emit(self, "finished", None)

    def stop(self):
        self.closed.set()
        if self.loop:
            with contextlib.suppress(RuntimeError):
                self.loop.call_soon_threadsafe(self.task.cancel)

    def post(self, queue, value):
        def enqueue():
            if queue.full():
                if queue is self.commands:
                    # Never silently drop a key-up or release.
                    self.report("ended", "offline")
                    self.task.cancel()
                    return
                queue.get_nowait()
            queue.put_nowait(value)
            if queue is self.clips and self._aux_ready is not None:
                self._aux_ready.set()

        if self.loop and not self.closed.is_set():
            with contextlib.suppress(RuntimeError):
                self.loop.call_soon_threadsafe(enqueue)

    async def _run(self):
        self.task = asyncio.current_task()
        self.loop = asyncio.get_running_loop()
        self._aux_ready = asyncio.Event()
        if self.closed.is_set():
            return
        try:
            device = self.load()
            cert = identity.certificate(device)
            self.tls = identity.context(device, self.server, self.peer)
        except Exception:
            self.report("ended", "identity")
            return
        if self.closed.is_set():
            return
        try:
            self.report("addresses", addresses())
        except OSError:
            self.report("discovery_error")
        discovery = asyncio.create_task(self._discover(cert))
        try:
            if self.server:
                await self._listen(cert)
            else:
                await self._connect(cert)
        finally:
            for writer in self.writers:
                writer.close()
            self.writers.clear()
            discovery.cancel()
            await asyncio.gather(discovery, return_exceptions=True)

    async def _discover(self, cert):
        try:
            await discover(self.server, self.options.device_name, cert, self._found)
        except Exception as exc:
            logger.info("LAN discovery unavailable (%s)", type(exc).__name__)
            self.report("discovery_error")

    def _found(self, instance, name, ip):
        self.report("found", (instance, name, ip))
        if (ip and self.peer and not self.verified and self.options.lan_auto
                and instance.startswith(identity.fingerprint(self.peer).hex()[:20] + ".")):
            self.post(self.addresses, ip)

    async def _confirm(self, code):
        self.report("code", code)
        return await self.answer.get()

    async def _listen(self, cert):
        streams = asyncio.Queue(maxsize=2)

        def accepted(reader, writer):
            try:
                peername = writer.get_extra_info("peername")
                ip = peername[0] if peername else ""
                if self.peer:
                    identity.check_pin(writer, self.peer)
                if not ip or not local_ip(ip) or streams.full():
                    raise ValueError("Unexpected peer")
                self.writers.append(writer)
                streams.put_nowait((reader, writer, ip))
            except Exception:
                writer.close()

        server = await asyncio.start_server(accepted, "0.0.0.0", self.port, ssl=self.tls,
                                            ssl_handshake_timeout=5, limit=4096)
        reader = writer = aux = out = None
        ip = ""
        try:
            self.report("listening", server.sockets[0].getsockname()[1])
            async with asyncio.timeout(None if self.peer else 90):
                reader, writer, ip = await streams.get()
                if not self.peer:
                    server.close()
                    peer = await identity.pair(reader, writer, cert, True, self._confirm)
                    self.report("paired", (peer, ip))
                    writer.close()
                    return
            async with asyncio.timeout(6):
                token = secrets.token_bytes(32)
                writer.write(token)
                await writer.drain()
                aux, out, _ = await streams.get()
                if not secrets.compare_digest(await aux.readexactly(32), token):
                    raise ValueError("Unexpected channel")
        finally:
            # 仅关闭监听套接字，避免 Python 3.12+ 中 `async with server` 的 wait_closed()
            # 在客户端连接尚未全部关闭前永久阻塞。
            server.close()
        await self._session(reader, writer, aux, out, ip)

    async def _open(self, ip):
        if not local_ip(ip):
            raise ValueError("LAN IPv4 required")
        reader, writer = await asyncio.open_connection(ip, self.port, ssl=self.tls,
                                                       server_hostname="", limit=4096)
        self.writers.append(writer)
        if self.peer:
            identity.check_pin(writer, self.peer)
        return reader, writer

    async def _connect(self, cert):
        if self.peer and self.options.lan_address:
            self.addresses.put_nowait(self.options.lan_address)
        self.report("connecting" if self.peer and self.options.lan_address else "ready")
        while True:
            ip = await self.addresses.get()
            try:
                async with asyncio.timeout(5):
                    reader, writer = await self._open(ip)
                break
            except OSError:
                self.report("retry")
                if self.peer and self.options.lan_auto:
                    if self.addresses.empty():
                        await asyncio.sleep(3)
                        if self.addresses.empty():
                            self.addresses.put_nowait(ip)
                elif self.peer:
                    raise
        if not self.peer:
            async with asyncio.timeout(75):
                peer = await identity.pair(reader, writer, cert, False, self._confirm)
            self.report("paired", (peer, ip))
            writer.close()
            return
        async with asyncio.timeout(6):
            token = await reader.readexactly(32)
            aux, out = await self._open(ip)
            out.write(token)
        await self._session(reader, writer, aux, out, ip)

    async def _session(self, reader, writer, aux, out, ip):
        _set_nodelay(writer)
        _set_nodelay(out)
        self.verified = True
        self.report("connected", ip)
        async with asyncio.TaskGroup() as group:
            group.create_task(self._receive(reader))
            group.create_task(self._send(writer))
            group.create_task(self._read_aux(aux))
            group.create_task(self._send_aux(out))

    async def _send(self, writer):
        while True:
            message = await self.commands.get()
            writer.write(json.dumps(message, separators=(",", ":"), allow_nan=False).encode() + b"\n")
            await writer.drain()

    async def _receive(self, reader):
        while True:
            line = await asyncio.wait_for(reader.readline(), 3)
            if not line:
                raise EOFError
            message = json.loads(line)
            if not isinstance(message, list) or not message or not isinstance(message[0], str):
                raise ValueError("Invalid message")
            self.report("message", message)

    async def _send_aux(self, writer):
        while True:
            if not self.clips.empty():
                seq, kind, value, limit = self.clips.get_nowait()
                try:
                    data = await asyncio.to_thread(encode_clip, kind, value, limit)
                except Exception:
                    self.report("clip_error", seq)
                    continue
                writer.write(HEADER.pack(seq, kind[:1].encode(), len(data)))
                writer.write(data)
                await writer.drain()
                continue
            pkt = None
            with self._video_lock:
                if self._video_queue:
                    pkt = self._video_queue.popleft()
            if pkt is not None:
                stream_id, flags, codec, pts_ms, payload = pkt
                self._video_seq += 1
                total = VIDEO_HEADER.size + len(payload)
                writer.write(HEADER.pack(self._video_seq, b"v", total))
                writer.write(VIDEO_HEADER.pack(stream_id, flags, codec, pts_ms))
                writer.write(payload)
                await writer.drain()
                continue
            self._aux_ready.clear()
            if not self.clips.empty():
                continue
            with self._video_lock:
                if self._video_queue:
                    continue
            await self._aux_ready.wait()

    async def _read_aux(self, reader):
        last_clip = 0
        last_video = 0
        while True:
            seq, kind, length = HEADER.unpack(await reader.readexactly(HEADER.size))
            if kind == b"v":
                if seq <= last_video or not VIDEO_HEADER.size < length <= MAX_VIDEO_PACKET:
                    raise ValueError("Invalid video frame")
                last_video = seq
                raw = await reader.readexactly(length)
                stream_id, flags, codec, pts_ms = VIDEO_HEADER.unpack_from(raw, 0)
                if codec != VIDEO_CODEC_H264:
                    raise ValueError("Unsupported video codec")
                sink = self._video_sink
                if sink is not None:
                    sink(stream_id, flags, pts_ms, raw[VIDEO_HEADER.size:])
                continue
            if seq <= last_clip or not 0 < length <= MAX_CLIP:
                raise ValueError("Invalid clipboard frame")
            last_clip = seq
            data = await reader.readexactly(length)
            name, value = await asyncio.to_thread(decode_clip, kind, data)
            self.report("clip", (seq, name, value, length))
