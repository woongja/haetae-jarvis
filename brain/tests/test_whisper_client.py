"""whisper_client against a fake unix-socket HTTP server (no whisper.cpp needed)."""
import json
import os
import socketserver
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import whisper_client as W  # noqa: E402


class Handler(BaseHTTPRequestHandler):
    seen = {}

    def address_string(self):
        return "unix"

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        Handler.seen = {"path": self.path, "body": body}
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"text": " 지금 몇 시야?\n"}).encode())

    def log_message(self, *a):
        pass


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class Client(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir="/tmp")
        self.sock = Path(self.dir) / "w.sock"
        self.srv = Server(str(self.sock), Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        os.unlink(self.sock)

    def test_transcribe_and_fields(self):
        import io
        import wave
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(bytes(16000 * 2 * 2))  # 2 s
        self.assertTrue(W.available(self.sock))
        self.assertEqual(W.transcribe(buf.getvalue(), sock=self.sock), "지금 몇 시야?")
        body = Handler.seen["body"]
        self.assertEqual(Handler.seen["path"], "/inference")
        for field in (b'name="language"\r\n\r\nko', b'name="audio_ctx"\r\n\r\n768', b'name="no_timestamps"'):
            self.assertIn(field, body)

    def test_unavailable(self):
        missing = Path(self.dir) / "none.sock"
        self.assertFalse(W.available(missing))
        with self.assertRaises(W.WhisperUnavailable):
            W.transcribe(b"RIFF", sock=missing)


class AudioCtx(unittest.TestCase):
    def test_ctx(self):
        self.assertEqual(W.audio_ctx_for(1.0), 768)        # floor (15 s window)
        self.assertEqual(W.audio_ctx_for(20.0), 1150)      # (20 + 3) * 50
        self.assertEqual(W.audio_ctx_for(40.0), 1500)      # whisper maximum (30 s)
        self.assertEqual(W.wav_seconds(b"not a wav"), 30.0)


if __name__ == "__main__":
    unittest.main()
