"""Fake mail server (port 2525) and web server (port 8080) on a sub node. Everything received is appended to
/var/log/sink.mail and /var/log/sink.hook. GET /ok answers 200, GET /broken 500."""
import http.server
import socketserver
import threading


class Mail(socketserver.StreamRequestHandler):
    def handle(self):
        def say(text):
            self.wfile.write(text.encode() + b"\r\n")
        say("220 sink")
        data, got = False, []
        for line in self.rfile:
            if data:
                if line == b".\r\n":
                    data = False
                    with open("/var/log/sink.mail", "ab") as f:
                        f.write(b"".join(got) + b"\n=====\n")
                    say("250 ok")
                else:
                    got.append(line)
                continue
            word = line[:4].upper()
            if word == b"DATA":
                data, got = True, []
                say("354 go on")
            elif word == b"QUIT":
                return say("221 bye")
            else:
                say("250 ok")


class Web(http.server.BaseHTTPRequestHandler):
    def answer(self, code):
        self.send_response(code)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def do_GET(self):
        self.answer(500 if self.path == "/broken" else 200)

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        with open("/var/log/sink.hook", "ab") as f:
            f.write(body + b"\n")
        self.answer(200)

    def log_message(self, *args):
        pass


class Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = daemon_threads = True


threading.Thread(target=Server(("", 2525), Mail).serve_forever, daemon=True).start()
Server(("", 8080), Web).serve_forever()
