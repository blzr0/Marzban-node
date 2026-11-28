import atexit
import json
import re
import socket
import subprocess
import threading
import time
from collections import deque
from contextlib import contextmanager

from config import DEBUG, SSL_CERT_FILE, SSL_KEY_FILE, XRAY_API_HOST, XRAY_API_PORT, INBOUNDS
from logger import logger


class XRayConfig(dict):
    """
    Loads Xray config json
    config must contain an inbound with the API_INBOUND tag name which handles API requests
    """

    def __init__(self, config: str, peer_ip: str):
        config = json.loads(config)

        self.api_host = XRAY_API_HOST
        self.api_port = XRAY_API_PORT
        self.ssl_cert = SSL_CERT_FILE
        self.ssl_key = SSL_KEY_FILE
        self.peer_ip = peer_ip

        super().__init__(config)
        self._apply_api()

    def to_json(self, **json_kwargs):
        return json.dumps(self, **json_kwargs)

    def _apply_api(self):
        for inbound in self.get('inbounds', []).copy():
            if inbound.get('protocol') == 'dokodemo-door' and inbound.get('tag') == 'API_INBOUND':
                self['inbounds'].remove(inbound)
                
            elif INBOUNDS and inbound.get('tag') not in INBOUNDS:
                self['inbounds'].remove(inbound)

        for rule in self.get('routing', {}).get("rules", []):
            api_tag = self.get('api', {}).get('tag')
            if api_tag and rule.get('outboundTag') == api_tag:
                self['routing']['rules'].remove(rule)

        self["api"] = {
            "services": [
                "HandlerService",
                "StatsService",
                "LoggerService"
            ],
            "tag": "API"
        }
        self["stats"] = {}
        inbound = {
            "listen": self.api_host,
            "port": self.api_port,
            "protocol": "dokodemo-door",
            "settings": {
                "address": "127.0.0.1"
            },
            "streamSettings": {
                "security": "tls",
                "tlsSettings": {
                    "certificates": [
                        {
                            "certificateFile": self.ssl_cert,
                            "keyFile": self.ssl_key
                        }
                    ]
                }
            },
            "tag": "API_INBOUND"
        }
        try:
            self["inbounds"].insert(0, inbound)
        except KeyError:
            self["inbounds"] = []
            self["inbounds"].insert(0, inbound)

        rule = {
            "inboundTag": [
                "API_INBOUND"
            ],
            "source": [
                "127.0.0.1",
                self.peer_ip
            ],
            "outboundTag": "API",
            "type": "field"
        }
        try:
            self["routing"]["rules"].insert(0, rule)
        except KeyError:
            self["routing"] = {"rules": []}
            self["routing"]["rules"].insert(0, rule)


class XRayCore:
    def __init__(self,
                 executable_path: str = "/usr/bin/xray",
                 assets_path: str = "/usr/share/xray"):
        self.executable_path = executable_path
        self.assets_path = assets_path

        self.version = self.get_version()
        self.process = None
        self.restarting = False

        # in-memory snapshot of the config last handed to Xray - config is
        # only ever fed via stdin, never written to disk, so this is the only
        # place that remembers what's actually listening (used by get_status())
        self.inbounds = []
        self.start_time = None
        self.last_error = None
        self.last_restart_reason = None

        self._logs_buffer = deque(maxlen=100)
        self._temp_log_buffers = {}
        self._on_start_funcs = []
        self._on_stop_funcs = []
        self._env = {
            "XRAY_LOCATION_ASSET": assets_path
        }

        atexit.register(lambda: self.stop() if self.started else None)

    def get_version(self):
        cmd = [self.executable_path, "version"]
        output = subprocess.check_output(
            cmd, stderr=subprocess.STDOUT).decode('utf-8')
        m = re.match(r'^Xray (\d+\.\d+\.\d+)', output)
        if m:
            return m.groups()[0]

    def __capture_process_logs(self):
        # bound to this process, not self.process - otherwise a thread from
        # before a restart would carry on reading the new process's stdout
        process = self.process

        def capture_logs():
            last_log = ''
            for output in process.stdout:
                output = output.strip()
                if output:
                    last_log = output
                self._logs_buffer.append(output)
                for buf in list(self._temp_log_buffers.values()):
                    buf.append(output)
                if DEBUG:
                    logger.debug(output)

            code = process.wait()
            # still the current process - nobody stopped or replaced it, so
            # Xray died on its own (panic, OOM kill, ...)
            if self.process is process:
                self.last_error = f"Xray exited unexpectedly (code {code}): {last_log}"
                logger.error(self.last_error)

        threading.Thread(target=capture_logs, daemon=True).start()

    @contextmanager
    def get_logs(self):
        buf = deque(self._logs_buffer, maxlen=100)
        buf_id = id(buf)
        try:
            self._temp_log_buffers[buf_id] = buf
            yield buf
        except (EOFError, TimeoutError):
            pass
        finally:
            del self._temp_log_buffers[buf_id]
            del buf

    @property
    def started(self):
        if not self.process:
            return False

        if self.process.poll() is None:
            return True

        return False

    def start(self, config: XRayConfig):
        if self.started is True:
            raise RuntimeError("Xray is started already")

        if config.get('log', {}).get('logLevel') in ('none', 'error'):
            config['log']['logLevel'] = 'warning'

        cmd = [
            self.executable_path,
            "run",
            '-config',
            'stdin:'
        ]
        self.process = subprocess.Popen(
            cmd,
            env=self._env,
            stdin=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdout=subprocess.PIPE,
            universal_newlines=True
        )
        self.process.stdin.write(config.to_json())
        self.process.stdin.flush()
        self.process.stdin.close()

        self.inbounds = self._extract_inbounds(config)
        self.start_time = time.time()
        self.last_error = None

        self.__capture_process_logs()

        # execute on start functions
        for func in self._on_start_funcs:
            threading.Thread(target=func).start()

    def stop(self):
        if not self.started:
            return

        # detached first, so the log thread doesn't take this exit for a crash
        process, self.process = self.process, None
        process.terminate()
        # wait for Xray to release its ports before a restart binds them again
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        self.inbounds = []
        self.start_time = None
        logger.warning("Xray core stopped")

        # execute on stop functions
        for func in self._on_stop_funcs:
            threading.Thread(target=func).start()

    def restart(self, config: XRayConfig, reason: str = "manual"):
        if self.restarting is True:
            return

        self.restarting = True
        try:
            logger.warning("Restarting Xray core...")
            self.last_restart_reason = reason
            self.stop()
            self.start(config)
        finally:
            self.restarting = False

    def on_start(self, func: callable):
        self._on_start_funcs.append(func)
        return func

    def on_stop(self, func: callable):
        self._on_stop_funcs.append(func)
        return func

    @staticmethod
    def _extract_inbounds(config: XRayConfig) -> list:
        """Snapshot of what's actually being handed to Xray on this start,
        for get_status() - the API_INBOUND is internal plumbing, not
        something an admin cares about when diagnosing a node.
        """
        sockets = []
        for inbound in config.get('inbounds', []) or []:
            if inbound.get('tag') == 'API_INBOUND':
                continue
            network = (inbound.get('streamSettings') or {}).get('network')
            proto = 'udp' if network in ('hysteria', 'kcp') else 'tcp'
            sockets.append({
                "tag": inbound.get('tag'),
                "proto": proto,
                "port": inbound.get('port'),
            })
        return sockets

    def _check_api_reachable(self, timeout: float = 1.5) -> bool:
        """Cheap TCP-level reachability probe for Xray's API port. This
        isn't a real gRPC health check (no grpc/protobuf dependency in this
        project) - it just confirms something is accepting connections there.
        """
        host = XRAY_API_HOST if XRAY_API_HOST not in ("0.0.0.0", "") else "127.0.0.1"
        try:
            with socket.create_connection((host, XRAY_API_PORT), timeout=timeout):
                return True
        except OSError:
            return False

    def get_status(self) -> dict:
        running = self.started
        return {
            "xray_running": running,
            "xray_pid": self.process.pid if running else None,
            "xray_uptime_seconds": int(time.time() - self.start_time) if running and self.start_time else 0,
            "listening_sockets": self.inbounds if running else [],
            # TCP-level reachability only - not a real gRPC/StatsService call
            "xray_api_reachable": self._check_api_reachable() if running else False,
            "last_restart_reason": self.last_restart_reason,
            "last_error": self.last_error,
        }
