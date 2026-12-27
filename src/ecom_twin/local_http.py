"""本机页面用的 HTTP 服务（控制台、配置页、桌面小人）。"""
import socketserver
from http.server import ThreadingHTTPServer


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self) -> None:
        """标准库绑定端口时会反查本机域名（getfqdn），有的网络下要卡二三十秒，页面和小人迟迟出不来。这里用不到域名。"""
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]
