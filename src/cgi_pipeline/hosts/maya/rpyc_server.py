# cgi_pipeline/hosts/maya/rpyc_server.py
# ── RPyC 服务端：运行在 Maya 进程内部的后台线程 ──
#
# 设计目标：
# 1. 零日志污染：客户端断连是管线的正常行为，不应在 Maya Script Editor 产生任何报错
# 2. 两层防御：Service 层 (on_disconnect) + Server 层 (_authenticate_and_serve_client)
#
# 根因分析（完整 EOFError 路径）：
# ┌─ 路径A：客户端正常使用后断开 ──────────────────────────────────────────┐
# │  conn.close() → 服务端 on_disconnect → EOFError（被 Service 层静默）  │
# └──────────────────────────────────────────────────────────────────────────┘
# ┌─ 路径B：客户端在握手阶段就断开（ping 失败后重连/Worker shutdown）──────┐
# │  connect() → 服务端 _serve_client → _install(conn, conn.root)         │
# │  → sync_request(HANDLE_GETROOT) → 客户端已断 → EOFError              │
# │  → _authenticate_and_serve_client 的 except 块打印 + raise            │
# │  → threading 模块捕获并再次打印完整 traceback（双重污染）             │
# └──────────────────────────────────────────────────────────────────────────┘
#
# 解决方案：
# Service 层：覆写 on_disconnect，吃掉路径 A
# Server 层：覆写 _authenticate_and_serve_client，吃掉路径 B（不 raise）

# ══════════════════════════════════════════════════════════════
# Load the bridge packages from their own package files. Maya's search path,
# including Autodesk's USD and native extensions, stays in its original order.
from importlib.util import spec_from_file_location
import errno
import logging
import socket
import sys
import threading

_CGI_BRIDGE_PACKAGE_FILES = {}


class _BridgePackageFinder:
    def find_spec(self, fullname, path=None, target=None):
        if fullname in _CGI_BRIDGE_PACKAGE_FILES:
            return spec_from_file_location(fullname, _CGI_BRIDGE_PACKAGE_FILES[fullname])


_bridge_finder = _BridgePackageFinder()
sys.meta_path.insert(0, _bridge_finder)
try:
    import plumbum  # Load the top-level dependency while the finder is installed.
    import rpyc
    from rpyc.utils.authenticators import AuthenticationError
    from rpyc.utils.server import ThreadedServer
finally:
    sys.meta_path.remove(_bridge_finder)


def _server_logger(port, level=logging.WARNING):
    """Keep routine RPyC connection chatter out of the host's root logger."""
    logger = logging.getLogger('cgi_pipeline.maya.rpyc.{}'.format(port))
    logger.setLevel(level)
    return logger


def _is_disconnect(error):
    if isinstance(error, (EOFError, ConnectionError)):
        return True
    return isinstance(error, OSError) and error.errno in {
        errno.ECONNRESET, errno.ECONNABORTED, errno.EPIPE, errno.ENOTCONN,
    }


class _GracefulClassicService(rpyc.classic.ClassicService):
    """
    路径 A 防御：覆写 on_disconnect，静默处理客户端正常断开。
    """
    def on_disconnect(self, conn):
        """客户端断开连接时的回调 — 管线正常行为，无需任何报错"""
        pass


class _SilentThreadedServer(ThreadedServer):
    """
    路径 B 防御：覆写 _authenticate_and_serve_client。
    
    原版 RPyC 的行为是：
        except Exception:
            self.logger.exception("client connection terminated abruptly")
            raise  ← 这个 raise 导致 threading 模块再打一次 traceback
    
    我们的版本：
    - 对 EOFError / ConnectionError 类异常：静默处理（客户端断连是正常行为）
    - 对其他异常（如编码错误、认证错误）：保留原始日志以便排查真正的 bug
    """
    def _authenticate_and_serve_client(self, sock):
        sock2 = sock
        try:
            if self.authenticator:
                try:
                    sock2, credentials = self.authenticator(sock)
                except AuthenticationError:
                    self.logger.warning("authentication failed, rejecting connection")
                    return
                else:
                    self.logger.debug("authenticated successfully")
            else:
                credentials = None
            self._serve_client(sock2, credentials)
        except Exception as error:
            if not _is_disconnect(error):
                self.logger.exception("client connection terminated with unexpected error")
        finally:
            try:
                if sock2 is not sock:
                    self._close_client_socket(sock2)
                self._close_client_socket(sock)
            finally:
                self.clients.discard(sock)

    def _close_client_socket(self, sock):
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            self.logger.exception("failed to close client socket")


def _start_rpyc_server(port=18812, log_level=logging.WARNING):
    """在 Maya 的后台线程中启动一个纯粹的 RPyC 服务"""
    existing_servers = getattr(sys, '_cgi_rpyc_servers', {})
    if not isinstance(existing_servers, dict):
        existing_servers = {}
    logger = _server_logger(port, log_level)
    if port in existing_servers:
        server = existing_servers[port]
        server.logger = logger
        server.protocol_config['logger'] = logger
        server.registrar.logger = logger
        return server

    server = _SilentThreadedServer(
        _GracefulClassicService, 
        hostname='127.0.0.1',
        port=port,
        logger=logger,
        protocol_config={
            'allow_all_attrs': True, 
            'allow_getattr': True, 
            'allow_setattr': True,
            'allow_delattr': True,
            'allow_builtins': True,
            'allow_dict': True,
            'sync_request_timeout': 3600  # 给重度 Pipeline 任务留出 1 小时超时
        }
    )
    existing_servers[port] = server
    sys._cgi_rpyc_servers = existing_servers
    # 兼容旧探针：不要再用这个单值标记阻止其他 foreground 端口启动。
    sys._cgi_rpyc_server = server

    def run_server():
        try:
            server.start()
        except Exception:
            logger.exception("Maya RPyC server stopped unexpectedly")

    t = threading.Thread(target=run_server, name="CGI_RPyC_Server")
    t.daemon = True
    t.start()
    
    logger.debug("Maya RPyC server started on port %s", port)
    return server
