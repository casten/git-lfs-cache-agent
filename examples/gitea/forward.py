#!/usr/bin/env python3
"""Make the test Gitea reachable at http://127.0.0.1:3300 until interrupted.

`kubectl port-forward` would nearly do, but it exits ("lost connection to pod") when Gitea
resets a connection, which it can do when it answers an LFS upload without reading all of it.
Here every connection gets its own `kubectl exec ... nc`, so one cannot break the others.
"""

import os
import socket
import socketserver
import subprocess
import threading

COMMAND = ["kubectl", "-n", "lfs-transfer-agent-test"]
if os.environ.get("LFS_GITEA_CONTEXT"):
    COMMAND += ["--context", os.environ["LFS_GITEA_CONTEXT"]]
COMMAND += ["exec", "-i", "gitea", "--", "nc", "127.0.0.1", "3000"]


class Relay(socketserver.BaseRequestHandler):
    def handle(self):
        with subprocess.Popen(COMMAND, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as pod:
            sender = threading.Thread(target=self.send, args=(pod.stdin,), daemon=True)
            sender.start()
            try:
                while chunk := pod.stdout.read1(65536):
                    self.request.sendall(chunk)
                self.request.shutdown(socket.SHUT_WR)
            except OSError:
                pod.kill()
            sender.join(30)
            pod.kill()

    def send(self, pipe):
        """Client to pod. Keeps reading after the pod stops listening, so that the client
        gets the response instead of a reset."""
        listening = True
        try:
            while chunk := self.request.recv(65536):
                if listening:
                    try:
                        pipe.write(chunk)
                        pipe.flush()
                    except OSError:
                        listening = False
        except OSError:
            pass
        finally:
            try:
                pipe.close()
            except OSError:
                pass


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


if __name__ == "__main__":
    with Server(("127.0.0.1", 3300), Relay) as server:
        print("Gitea is at http://127.0.0.1:3300  (Ctrl-C to stop)", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
