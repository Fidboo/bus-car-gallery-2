"""Uploads that stop half-way must not be able to hang the whole site.

Before the fix, a few uploads whose data stopped arriving (laptop asleep,
Wi-Fi gone) kept all of gunicorn's threads waiting for ever, and every
visitor got a 502/524. This runs the real gunicorn server like on Fly."""
import os
import socket
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _get(port, path, timeout):
    s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    s.sendall(f"GET {path} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n".encode())
    line = s.recv(100).split(b"\r\n")[0].decode()
    s.close()
    return line


def test_stalled_uploads_are_dropped_and_the_site_keeps_answering(tmp_path):
    port = _free_port()
    env = dict(os.environ, GALLERY_DEV="1", DATA_DIR=str(tmp_path), AUTO_BACKUP="0", UPLOAD_IDLE_TIMEOUT="2")
    srv = subprocess.Popen([sys.executable, "-m", "gunicorn", "app:app", "-b", f"127.0.0.1:{port}",
                            "-w", "1", "--threads", "4"], cwd=ROOT, env=env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                _get(port, "/healthz", 2)
                break
            except OSError:
                time.sleep(0.2)
        stuck = []
        for _ in range(4):                               # as many as there are threads
            s = socket.create_connection(("127.0.0.1", port))
            s.sendall(b"POST /upload/file HTTP/1.1\r\nHost: x\r\nContent-Type: multipart/form-data; boundary=XX\r\n"
                      b"Content-Length: 5000000\r\n\r\n--XX\r\nContent-Disposition: form-data; name=\"photo\"; "
                      b"filename=\"a.jpg\"\r\n\r\n" + b"\xff" * 500)
            stuck.append(s)                              # ...and then nothing more arrives
        assert _get(port, "/healthz", 10) == "HTTP/1.1 200 OK"
        stuck[0].settimeout(5)
        assert stuck[0].recv(40).startswith(b"HTTP/1.1 408")    # the upload page is told it stopped

        # a slow upload that keeps sending is never cut off
        body = b"--XX\r\nContent-Disposition: form-data; name=\"title\"\r\n\r\nslow\r\n--XX--\r\n"
        s = socket.create_connection(("127.0.0.1", port), timeout=30)
        s.sendall(b"POST /upload/file HTTP/1.1\r\nHost: x\r\nContent-Type: multipart/form-data; boundary=XX\r\n"
                  b"Connection: close\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n")
        for i in range(0, len(body), 15):
            s.sendall(body[i:i + 15])
            time.sleep(0.8)                              # 4 s in all, longer than the 2 s limit
        assert not s.recv(40).startswith(b"HTTP/1.1 408")
    finally:
        srv.terminate()
        try:
            srv.wait(5)
        except subprocess.TimeoutExpired:
            srv.kill()
