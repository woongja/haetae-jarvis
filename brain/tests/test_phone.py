"""Unit tests for brain/phone.py (no BlackHole, no calls, no Accessibility needed).

Run: cd openjarvis && uv run --no-dev python -m unittest discover -s ../brain/tests -v
"""

import sys
import threading
import time
import os
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np  # noqa: E402

os.environ["PHONE_LAUNCHD"] = "1"  # keep test log lines out of ~/.openjarvis/brain/phone.log
import phone  # noqa: E402
import tempfile  # noqa: E402
phone.LOG_PATH = Path(tempfile.mkdtemp(prefix="phone-log-test-")) / "phone.log"  # never the live log
import tasks as _tasks  # noqa: E402
_tasks.STORE = Path(tempfile.mkdtemp(prefix="tasks-store-test-"))  # real waiting tasks must not change greetings

ME = "+12025550178"


class CallerMatch(unittest.TestCase):
    def test_number_formats_match(self):
        for shown in ("+1 202-555-0178", "202 555-0178", "2025550178", "+12025550178",
                      "‭+1 202 555 0178‬", "(202) 555-0178"):
            self.assertTrue(phone.caller_allowed([shown], ME, []), shown)

    def test_number_negatives(self):
        for shown in ("+1 202-1234-5679", "010 9999-5678", "1234-5678", "345678", "", "+1 202 555 0100"):
            self.assertFalse(phone.caller_allowed([shown], ME, []), shown)

    def test_empty_config_rejects(self):
        self.assertFalse(phone.caller_allowed(["010 1234-5678", "예시"], "", []))

    def test_label_exact_only(self):
        labels = ["예시", "me@example.com"]
        self.assertTrue(phone.caller_allowed(["FaceTime 음성 통화", "예시"], ME, labels))
        self.assertTrue(phone.caller_allowed(["예시님"], ME, labels))
        self.assertTrue(phone.caller_allowed(["ME@example.com"], ME, labels))
        self.assertFalse(phone.caller_allowed(["예시 친구"], ME, labels))
        self.assertFalse(phone.caller_allowed(["김예시"], ME, labels))
        self.assertFalse(phone.caller_allowed(["you@example.com"], ME, labels))

    def test_e164(self):
        self.assertTrue(phone.valid_e164(ME))
        for bad in ("01012345678", "+1 202 555 0178", "", "+0123456789"):
            self.assertFalse(phone.valid_e164(bad), bad)

    def test_redact(self):
        s = phone.redact("call from +1 202-555-0178 and me@example.com, 예시")
        self.assertNotIn("1234", s)
        self.assertNotIn("example", s)
        self.assertIn("<num…78>", s)
        self.assertIn("예시", s)
        self.assertIn("cpython-3.12.13-macos", phone.redact("/x/cpython-3.12.13-macos/bin"))
        self.assertIn("0:07", phone.redact("FaceTime 음성 통화 – 0:07"))


def node(p, r="AXStaticText", n="", d="", t="", v="", a=None):
    return {"p": p, "r": r, "sr": "", "n": n, "d": d, "t": t, "v": v, "a": a or []}


class Banner(unittest.TestCase):
    def test_audio_banner_with_buttons(self):
        nodes = [node([0], "AXWindow"), node([0, 0], v="예시"), node([0, 1], v="FaceTime 음성 통화"),
                 node([0, 2], "AXButton", d="거절"), node([0, 3], "AXButton", d="수락")]
        info = phone.classify_banner(nodes)
        self.assertEqual(info["kind"], "audio")
        self.assertEqual(info["accept"], ([0, 3], ""))
        self.assertEqual(info["decline"], ([0, 2], ""))

    def test_custom_actions_banner(self):
        acts = ["AXPress|누르기", "Name:거절|거절", "Name:수락|수락"]
        nodes = [node([0, 0, 0], "AXGroup", d="FaceTime, 예시, FaceTime 음성 통화", a=acts)]
        info = phone.classify_banner(nodes)
        self.assertEqual(info["accept"], ([0, 0, 0], "수락"))
        self.assertEqual(info["decline"], ([0, 0, 0], "거절"))

    def test_video_banner(self):
        nodes = [node([0, 0], v="FaceTime 영상 통화"), node([0, 1], "AXButton", n="Decline"),
                 node([0, 2], "AXButton", n="Accept")]
        self.assertEqual(phone.classify_banner(nodes)["kind"], "video")

    def test_non_call_notification(self):
        nodes = [node([0, 0], v="메시지"), node([0, 1], "AXButton", n="닫기")]
        self.assertIsNone(phone.classify_banner(nodes))
        nodes = [node([0, 0], v="FaceTime"), node([0, 1], v="부재중 통화")]
        self.assertIsNone(phone.classify_banner(nodes))

    def test_call_state(self):
        ringing = {"FaceTime": {"nodes": [node([0, 0], v="FaceTime 음성 통화…"),
                                          node([0, 1], "AXButton", d="통화 종료")]}}
        connected = {"FaceTime": {"nodes": [node([0, 0], v="FaceTime 음성 통화 – 0:07"),
                                            node([0, 1], "AXButton", d="종료")]}}
        none = {"FaceTime": {"nodes": [node([0, 0], v="최근 통화")]}, "NotificationCenter": {"nodes": []}}
        self.assertEqual(phone.call_state_from(ringing), "ringing")
        self.assertEqual(phone.call_state_from(connected), "connected")
        self.assertEqual(phone.call_state_from(none), "none")


class Menu(unittest.TestCase):
    FLAT = [
        {"i": 0, "name": "카메라", "enabled": False, "mark": ""},
        {"i": 1, "name": "FaceTime HD 카메라", "enabled": True, "mark": "✓"},
        {"i": 2, "name": "", "enabled": False, "mark": ""},
        {"i": 3, "name": "마이크", "enabled": False, "mark": ""},
        {"i": 4, "name": "시스템 설정값 사용", "enabled": True, "mark": "✓"},
        {"i": 5, "name": "MacBook Air 마이크", "enabled": True, "mark": ""},
        {"i": 6, "name": "BlackHole 2ch", "enabled": True, "mark": ""},
        {"i": 7, "name": "BlackHole 16ch", "enabled": True, "mark": ""},
        {"i": 8, "name": "출력", "enabled": False, "mark": ""},
        {"i": 9, "name": "시스템 설정값 사용", "enabled": True, "mark": "✓"},
        {"i": 10, "name": "MacBook Air 스피커", "enabled": True, "mark": ""},
        {"i": 11, "name": "BlackHole 2ch", "enabled": True, "mark": ""},
        {"i": 12, "name": "BlackHole 16ch", "enabled": True, "mark": ""},
    ]

    def test_flat_sections(self):
        self.assertEqual(phone.plan_menu_click(self.FLAT, phone.SEC_MIC, ("BlackHole 2ch",)), [6])
        self.assertEqual(phone.plan_menu_click(self.FLAT, phone.SEC_OUT, ("BlackHole 16ch",)), [12])
        self.assertEqual(phone.plan_menu_click(self.FLAT, phone.SEC_MIC, phone.USE_SYSTEM), [4])
        self.assertEqual(phone.plan_menu_click(self.FLAT, phone.SEC_OUT, phone.USE_SYSTEM), [9])
        self.assertTrue(phone.menu_marked(self.FLAT, [9]))
        self.assertFalse(phone.menu_marked(self.FLAT, [12]))

    def test_submenus(self):
        items = [{"i": 0, "name": "Microphone", "enabled": True, "mark": "",
                  "sub": [{"i": 0, "name": "Use System Setting", "mark": "✓"},
                          {"i": 1, "name": "BlackHole 2ch", "mark": ""}]},
                 {"i": 1, "name": "Output", "enabled": True, "mark": "",
                  "sub": [{"i": 0, "name": "Use System Setting", "mark": ""},
                          {"i": 1, "name": "BlackHole 16ch", "mark": "✓"}]}]
        self.assertEqual(phone.plan_menu_click(items, phone.SEC_MIC, ("BlackHole 2ch",)), [0, 1])
        self.assertEqual(phone.plan_menu_click(items, phone.SEC_OUT, ("BlackHole 16ch",)), [1, 1])
        self.assertTrue(phone.menu_marked(items, [1, 1]))
        self.assertFalse(phone.menu_marked(items, [0, 1]))

    def test_missing_device(self):
        flat = [x for x in self.FLAT if x["name"] != "BlackHole 2ch"]
        self.assertIsNone(phone.plan_menu_click(flat, phone.SEC_MIC, ("BlackHole 2ch",)))


class Devices(unittest.TestCase):
    LIST = [
        {"name": "‘웅’s i-phone’ 마이크", "max_input_channels": 1, "max_output_channels": 0},
        {"name": "MacBook Air 마이크", "max_input_channels": 1, "max_output_channels": 0},
        {"name": "MacBook Air 스피커", "max_input_channels": 0, "max_output_channels": 2},
        {"name": "BlackHole 2ch", "max_input_channels": 2, "max_output_channels": 2},
        {"name": "BlackHole 16ch", "max_input_channels": 16, "max_output_channels": 16},
    ]

    def test_exact(self):
        self.assertEqual(phone.find_device(self.LIST, "BlackHole 2ch", "output"), 3)
        self.assertEqual(phone.find_device(self.LIST, "BlackHole 16ch", "input"), 4)

    def test_absent_or_renamed(self):
        current = self.LIST[:3]  # this Mac today: no BlackHole
        with self.assertRaises(phone.DeviceMissing):
            phone.find_device(current, "BlackHole 2ch", "output")
        renamed = current + [{"name": "BlackHole 2ch (old)", "max_input_channels": 2, "max_output_channels": 2}]
        with self.assertRaises(phone.DeviceMissing):
            phone.find_device(renamed, "BlackHole 2ch", "output")
        with self.assertRaises(phone.DeviceMissing):
            phone.find_device(self.LIST, "마이크", "input")  # never a substring

    def test_direction(self):
        with self.assertRaises(phone.DeviceMissing):
            phone.find_device(self.LIST, "MacBook Air 스피커", "input")


class Resample(unittest.TestCase):
    def sine(self, rate, f=440.0, secs=1.0):
        t = np.arange(int(rate * secs)) / rate
        return (10000 * np.sin(2 * np.pi * f * t)).astype(np.float32)

    def test_up_and_down(self):
        for src, dst in ((24000, 48000), (24000, 44100), (48000, 16000), (44100, 16000)):
            x = self.sine(src)
            y = phone.resample(x, src, dst)
            self.assertAlmostEqual(len(y) / len(x), dst / src, delta=0.002)
            self.assertLessEqual(np.abs(y).max(), 10000.5)
            self.assertAlmostEqual(phone.dominant_freq(y, dst), 440.0, delta=3.0)

    def test_streaming_matches_oneshot(self):
        x = self.sine(24000)
        one = phone.resample(x, 24000, 48000)
        rs = phone.LinearResampler(24000, 48000)
        parts = [rs.process(x[i:i + 1000]) for i in range(0, len(x), 1000)]
        y = np.concatenate(parts)
        n = min(len(y), len(one))
        self.assertLess(abs(len(y) - len(one)), 3)
        self.assertLess(np.abs(y[:n] - one[:n]).max(), 1.0)


class FakeStream:
    def __init__(self, **kw):
        self.kw, self.data, self.latency = kw, bytearray(), 0.01

    def start(self):
        pass

    def write(self, b):
        self.data += b


class Output(unittest.TestCase):
    def test_resampled_stereo_out(self):
        import sounddevice as sd
        orig = sd.RawOutputStream
        sd.RawOutputStream = lambda **kw: FakeStream(**kw)
        try:
            out = phone.ResampledOut(device=7, rate=48000, channels=2)
            pre = len(out.stream.data)
            x = (10000 * np.sin(2 * np.pi * 300 * np.arange(24000) / 24000)).astype("<i2")
            for i in range(0, len(x), 777):  # odd chunk sizes, like the TTS stream
                out.write(x[i:i + 777].tobytes())
        finally:
            sd.RawOutputStream = orig
        self.assertEqual(out.stream.kw["device"], 7)
        self.assertEqual(out.stream.kw["samplerate"], 48000)
        self.assertEqual(pre, int(48000 * 0.3) * 4)  # 0.3 s stereo int16 pre-roll (greeting not clipped)
        y = np.frombuffer(bytes(out.stream.data[pre:]), dtype="<i2").reshape(-1, 2)
        self.assertTrue((y[:, 0] == y[:, 1]).all())
        self.assertAlmostEqual(len(y) / 48000, 1.0, delta=0.01)
        self.assertAlmostEqual(phone.dominant_freq(y[:, 0], 48000), 300, delta=3)


def quiet_call_signal(rate=48000, peak_block_rms=400.0, floor_rms=6.0):
    """Synthetic syllables at low call volume with deterministic noise."""
    rng = np.random.default_rng(0)
    t = np.arange(int(rate * 1.5)) / rate
    x = np.sin(2 * np.pi * 300 * t) * (np.sin(2 * np.pi * 4 * t) > 0)
    blk = int(rate * 0.05)
    rms = [np.sqrt(np.mean(x[i:i + blk] ** 2)) for i in range(0, len(x) - blk, blk)]
    x = x * (peak_block_rms / max(rms))
    noise = lambda n: rng.normal(0, floor_rms, n)
    sig = np.concatenate([noise(int(rate * 0.8)), x + noise(len(x)), noise(int(rate * 2.0))])
    return sig.astype(np.float32)


class FakeInputStream:
    def __init__(self, signal, **kw):
        self.sig, self.kw = signal, kw

    def __enter__(self):
        blk, ch = self.kw["blocksize"], self.kw["channels"]

        def run():
            for i in range(0, len(self.sig) - blk, blk):
                d = np.clip(self.sig[i:i + blk], -32768, 32767).astype("<i2").reshape(-1, 1)
                self.kw["callback"](np.repeat(d, ch, axis=1), blk, None, None)
        self.th = threading.Thread(target=run, daemon=True)
        self.th.start()
        return self

    def __exit__(self, *a):
        return False


class AdaptiveVAD(unittest.TestCase):
    def listen_with(self, sig, **kw):
        import sounddevice as sd
        orig = sd.InputStream
        sd.InputStream = lambda **k: FakeInputStream(sig, **k)
        try:
            ears = phone.DeviceEars(device=0, rate=48000, channels=2, vad_rms=None, **kw)
            return ears, ears.listen()
        finally:
            sd.InputStream = orig

    def test_quiet_speech_detected(self):
        ears, wav = self.listen_with(quiet_call_signal(), window_s=3.0)
        self.assertIsNotNone(wav, ears.last_stats)
        self.assertTrue(ears.last_stats["speech"])
        self.assertLessEqual(ears.last_stats["threshold"], 120)
        import io
        import wave
        with wave.open(io.BytesIO(wav)) as w:
            x = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
            self.assertEqual(w.getframerate(), 16000)
        self.assertGreater(np.abs(x).max(), 15000)  # normalized for whisper

    def test_speculative_decode_overlaps_silence_wait(self):
        import sounddevice as sd
        sig = quiet_call_signal()
        orig = sd.InputStream
        sd.InputStream = lambda **k: FakeInputStream(sig, **k)
        calls = []

        def slow_stt(wav):
            calls.append(len(wav))
            time.sleep(0.3)
            return "지금 몇 시야?"
        try:
            ears = phone.DeviceEars(device=0, rate=48000, channels=2, vad_rms=None, window_s=3.0)
            ears.transcribe = slow_stt
            heard = ears.listen()
        finally:
            sd.InputStream = orig
        self.assertIsInstance(heard, phone.Heard)
        self.assertEqual(heard.text(), "지금 몇 시야?")
        self.assertEqual(len(calls), 1)

    def test_noise_only_is_not_speech(self):
        rng = np.random.default_rng(1)
        ears, wav = self.listen_with(rng.normal(0, 6, 48000 * 3).astype(np.float32), window_s=2.0)
        self.assertIsNone(wav)
        self.assertFalse(ears.last_stats["speech"])

    def test_old_fixed_threshold_missed_it(self):
        sig = quiet_call_signal()
        import sounddevice as sd
        orig = sd.InputStream
        sd.InputStream = lambda **k: FakeInputStream(sig, **k)
        try:
            ears = phone.DeviceEars(device=0, rate=48000, channels=2, vad_rms=450.0, window_s=3.0)
            self.assertIsNone(ears.listen())  # what call 2 did (fixed threshold above the speech)
        finally:
            sd.InputStream = orig


class FakeMouth:
    def __init__(self, speak_s=0.2):
        self.said, self.speak_s = [], speak_s
        self.idle = threading.Event()
        self.idle.set()

    def say(self, text):
        self.said.append(text)
        self.idle.clear()
        threading.Timer(self.speak_s, self.idle.set).start()

    def wait(self, timeout=120):
        self.idle.wait(timeout)


class FakeEars:
    def __init__(self, mouth, items):
        self.mouth, self.items, self.calls, self.overlap = mouth, list(items), 0, 0

    def listen(self, should_stop=lambda: False):
        self.calls += 1
        if not self.mouth.idle.is_set():
            self.overlap += 1  # would hear itself
        return self.items.pop(0) if self.items else None


def fake_brain(text, mouth, console, external=False):
    fake_brain.calls.append((text, external))
    mouth.say(f"답: {text}")
    return {"text": f"답: {text}"}


class Loop(unittest.TestCase):
    def setUp(self):
        fake_brain.calls = []

    def run_loop(self, call, items, idle=60.0):
        mouth = FakeMouth()
        ears = FakeEars(mouth, items)
        why = phone.conversation(call, ears, mouth, lambda w: w.decode(), None, greeting="안녕",
                                 brain_fn=fake_brain, idle_hangup_s=idle, greeting_delay_s=0.05,
                                 echo_tail_s=0.01)
        return why, mouth, ears

    def test_bye_ends_and_hangs_up(self):
        call = phone.MockCall(["connected"])
        why, mouth, ears = self.run_loop(call, [b"\xec\xa7\x80\xea\xb8\x88 \xeb\xaa\x87 \xec\x8b\x9c\xec\x95\xbc", "그만 끊어".encode()])
        self.assertEqual(why, "bye")
        self.assertTrue(call.hung_up)
        self.assertEqual(mouth.said[0], "안녕")
        self.assertEqual(fake_brain.calls, [("지금 몇 시야", False)])  # normal user turn
        self.assertEqual(ears.overlap, 0)  # half-duplex: never listening while speaking
        self.assertEqual(mouth.said[-1], phone.BYE_REPLY)

    def test_remote_hangup(self):
        call = phone.MockCall(["connected", "connected", "none"])
        why, _, _ = self.run_loop(call, ["하나".encode(), "둘".encode(), "셋".encode()])
        self.assertEqual(why, "remote")
        self.assertFalse(call.hung_up)

    def test_idle_hangup(self):
        call = phone.MockCall(["connected"])
        why, mouth, _ = self.run_loop(call, [], idle=0.2)
        self.assertEqual(why, "idle")
        self.assertTrue(call.hung_up)
        self.assertEqual(mouth.said[-1], phone.IDLE_BYE)

    def test_junk_and_empty_ignored(self):
        call = phone.MockCall(["connected"])
        why, _, _ = self.run_loop(call, [b"", "시청해 주셔서 감사합니다".encode(), "잘 가".encode()])
        self.assertEqual(why, "bye")
        self.assertEqual(fake_brain.calls, [])

    def test_brain_down(self):
        def down(*a, **k):
            return None
        call = phone.MockCall(["connected"])
        mouth = FakeMouth(0.05)
        ears = FakeEars(mouth, ["날씨".encode(), "끊을게".encode()])
        phone.conversation(call, ears, mouth, lambda w: w.decode(), None, greeting="g", brain_fn=down,
                           greeting_delay_s=0, echo_tail_s=0)
        self.assertIn(phone.BRAIN_DOWN, mouth.said)

    def test_greeting_delay(self):
        call = phone.MockCall(["none"])
        mouth = FakeMouth(0.01)
        t = time.time()
        phone.conversation(call, FakeEars(mouth, []), mouth, lambda w: "", None, greeting="g",
                           brain_fn=fake_brain, greeting_delay_s=0.3, echo_tail_s=0)
        self.assertGreaterEqual(time.time() - t, 0.3)

    def test_bye_words(self):
        for s in ("이제 끊어", "잘 가", "잘가요", "끊을게요", "바이바이"):
            self.assertTrue(phone.is_bye(s), s)
        for s in ("오늘 날씨 어때", "가방 챙겨", "잘 했어"):
            self.assertFalse(phone.is_bye(s), s)


class FakeAX:
    """Replaces phone.ax: serves a scripted 비디오 menu and records acting commands."""

    def __init__(self, menus):
        self.menus = list(menus)
        self.acts = []

    def __call__(self, *args, timeout=20.0):
        if args[0] == "menu":
            m = self.menus.pop(0) if len(self.menus) > 1 else self.menus[0]
            return {"ok": True, "items": m}
        self.acts.append(args)
        return {"ok": True}


def menu(mic_bh=False, out_bh=False, enabled=True):
    def it(i, name, mark=False, en=enabled):
        return {"i": i, "name": name, "enabled": en, "mark": "✓" if mark else ""}
    return [it(0, "소리 끔"), it(1, "마이크", en=False), it(2, "시스템 설정값 사용", not mic_bh),
            it(3, "BlackHole 2ch", mic_bh), it(4, "출력", en=False), it(5, "시스템 설정값 사용", not out_bh),
            it(6, "BlackHole 16ch", out_bh)]


class Routing(unittest.TestCase):
    """FakeAX only: the native AX menu functions are blocked so tests can never read or press
    the real FaceTime menu (they did once, 2026-12-05 18:04; state was left on BlackHole)."""

    def setUp(self):
        import axnative
        self.orig = (phone.ax, phone.ensure_facetime_running, phone.time.sleep,
                     axnative.menu_items, axnative.menu_press, phone.hide_facetime)
        phone.ensure_facetime_running = lambda: None
        phone.time.sleep = lambda s: None
        axnative.menu_items = lambda *a, **k: None
        axnative.menu_press = lambda *a, **k: False  # never the real FaceTime

    def tearDown(self):
        import axnative
        (phone.ax, phone.ensure_facetime_running, phone.time.sleep,
         axnative.menu_items, axnative.menu_press, phone.hide_facetime) = self.orig

    def test_waits_for_enabled_then_clicks_and_verifies(self):
        fake = FakeAX([menu(enabled=False), menu(), menu(mic_bh=True), menu(mic_bh=True),
                       menu(mic_bh=True, out_bh=True)])
        phone.ax = fake
        self.assertTrue(phone.set_routing(True, wait_enabled_s=5))
        clicks = [a for a in fake.acts if a[0] == "menuclick"]
        self.assertEqual([c[3] for c in clicks], ["[3]", "[6]"])

    def test_disabled_outside_call_fails_closed(self):
        fake = FakeAX([menu(enabled=False)])
        phone.ax = fake
        self.assertFalse(phone.set_routing(True, wait_enabled_s=0))
        self.assertFalse([a for a in fake.acts if a[0] == "menuclick"])

    def test_click_not_verified(self):
        phone.ax = FakeAX([menu()])  # mark never appears
        self.assertFalse(phone.set_routing(True, wait_enabled_s=0))

    def test_restore(self):
        fake = FakeAX([menu(True, True), menu(False, True), menu(False, True), menu(False, False)])
        phone.ax = fake
        self.assertTrue(phone.set_routing(False, wait_enabled_s=0))
        self.assertEqual([c[3] for c in fake.acts if c[0] == "menuclick"], ["[2]", "[5]"])


class Mute(Routing):
    def test_mute_verified_by_menu_mark(self):
        def m(mark):
            x = menu()
            x[0]["mark"] = "✓" if mark else ""
            return x
        fake = FakeAX([m(False), m(True)])
        phone.ax = fake
        self.assertTrue(phone.set_mute(True))
        self.assertEqual([a[3] for a in fake.acts if a[0] == "menuclick"], ["[0]"])

    def test_unmute_not_verified_fails(self):
        x = menu()
        x[0]["mark"] = "✓"  # stays muted whatever we click
        phone.ax = FakeAX([x])
        self.assertFalse(phone.set_mute(False))

    def test_route_call_fails_when_still_muted(self):
        saved = phone.set_routing
        phone.set_routing = lambda on, **k: True
        x = menu()
        x[0]["mark"] = "✓"
        phone.ax = FakeAX([x])
        try:
            self.assertFalse(phone.route_call(None))
        finally:
            phone.set_routing = saved


class BannerScope(unittest.TestCase):
    """Live layout 2026-12-05: a macOS login-item notification sat in the same stack."""

    def stack(self, caller):
        return [node([0], "AXWindow", n="Notification Center"),
                node([0, 0], "AXGroup", d="AXNotificationListItems"),
                node([0, 0, 0], "AXGroup", d="로그인 항목 앱 백그라운드 활동, 010 1234-5678 테스트"),
                node([0, 0, 1], "AXGroup", d="FACETIME_NOTIFICATION"),
                node([0, 0, 1, 0], "AXGenericElement", d="FaceTime 음성 통화"),
                node([0, 0, 1, 1], "AXGenericElement", d=caller),
                node([0, 0, 1, 2], "AXButton", d="거절"),
                node([0, 0, 1, 3], "AXButton", d="수락")]

    def test_other_notification_cannot_allow_stranger(self):
        info = phone.classify_banner(self.stack("010 9999-0000"))
        self.assertEqual(info["accept"], ([0, 0, 1, 3], ""))
        self.assertFalse(phone.caller_allowed(info["texts"], ME, []))
        self.assertNotIn("Notification Center", info["texts"])

    def test_user_allowed_in_stack(self):
        info = phone.classify_banner(self.stack("\u202a+1 202-555-0178\u202c"))
        self.assertTrue(phone.caller_allowed(info["texts"], ME, []))
        self.assertEqual(info["kind"], "audio")


class RoutingActivateRetry(Routing):
    def test_retry_with_activate_then_hide(self):
        fake = FakeAX([menu(), menu(), menu(mic_bh=True), menu(mic_bh=True), menu(mic_bh=True, out_bh=True)])
        phone.ax = fake
        self.assertTrue(phone.set_routing(True, wait_enabled_s=5))
        kinds = [a[0] for a in fake.acts]
        self.assertEqual(kinds[:3], ["menuclick", "activate", "menuclick"])  # 2nd try brings it forward
        self.assertEqual(kinds[-1], "hide")  # and hides FaceTime again


class AnswerFlow(unittest.TestCase):
    """handle_banner with every side effect mocked: order of actions on a real answer."""

    def setUp(self):
        self.saved = {k: getattr(phone, k) for k in ("ensure_facetime_running", "audio_stack", "fresh_banner",
                                                      "ax_press", "FaceTimeCall", "route_call", "conversation",
                                                      "hide_facetime")}
        self.env = dict(phone.os.environ)
        phone.os.environ["MY_PHONE_NUMBER"] = ME
        self.events = []
        ev = self.events
        nodes = [dict(n) for n in Watcher.BANNER]
        nodes[2]["v"] = "\u202a+1 202-555-0178\u202c"
        self.info = phone.classify_banner(nodes)

        class Call:
            def active(self_):
                return True

            def hangup(self_):
                ev.append("hangup")

            def stop(self_):
                ev.append("stop")

        phone.ensure_facetime_running = lambda: (ev.append("launch-facetime"), 1.2)[1]
        phone.audio_stack = lambda: (ev.append("audio"), (None, None, "mouth", "ears", "stt"))[1]
        phone.fresh_banner = lambda: (ev.append("re-snap"), ("NotificationCenter", self.info))[1]
        phone.ax_press = lambda proc, path, action="": ev.append(("press", proc, tuple(path)))
        phone.FaceTimeCall = Call
        phone.route_call = lambda call: (ev.append("route"), True)[1]
        phone.conversation = lambda *a, **k: (ev.append(("talk", k["greeting"])), "bye")[1]
        phone.hide_facetime = lambda: ev.append("hide")
        import callreq
        self.saved_pending = callreq.pending
        callreq.pending = lambda: []  # never the real queue

    def tearDown(self):
        import callreq
        callreq.pending = self.saved_pending
        for k, v in self.saved.items():
            setattr(phone, k, v)
        phone.os.environ.clear()
        phone.os.environ.update(self.env)

    def test_sequence(self):
        self.assertEqual(phone.handle_banner("NotificationCenter", self.info, dry_run=False), "answered")
        ev = self.events
        self.assertIn("launch-facetime", ev)
        self.assertLess(ev.index("re-snap"), ev.index(("press", "NotificationCenter", (0, 3))))
        self.assertLess(ev.index(("press", "NotificationCenter", (0, 3))), ev.index("route"))
        self.assertLess(ev.index("route"), ev.index(("talk", phone.GREETING_IN)))
        self.assertEqual(ev[-2:], ["stop", "hide"])

    def test_routing_failure_hangs_up_without_talking(self):
        phone.route_call = lambda call: (self.events.append("route"), False)[1]
        phone.handle_banner("NotificationCenter", self.info, dry_run=False)
        self.assertIn("hangup", self.events)
        self.assertFalse([e for e in self.events if isinstance(e, tuple) and e[0] == "talk"])

    def test_pending_call_requests_in_greeting(self):
        import callreq
        saved = (callreq.pending, callreq.mark_delivered)
        marked = []
        callreq.pending = lambda: [{"id": "a1", "reason": "회의 10분 전"}]
        callreq.mark_delivered = lambda ids: marked.append(ids)

        def talk(*a, **k):
            self.events.append(("talk", k["greeting"]))
            k["on_greeted"]()
            return "bye"
        phone.conversation = talk
        try:
            phone.handle_banner("NotificationCenter", self.info, dry_run=False)
        finally:
            callreq.pending, callreq.mark_delivered = saved
        greet = [e for e in self.events if isinstance(e, tuple) and e[0] == "talk"][0][1]
        self.assertIn("요청드린 용건이 있어요. 회의 10분 전.", greet)
        self.assertEqual(marked, [["a1"]])

    def test_outbound_call_refuses(self):
        self.assertEqual(phone.call_out(), 2)

    def test_banner_gone_before_accept(self):
        phone.fresh_banner = lambda: None
        self.assertEqual(phone.handle_banner("NotificationCenter", self.info, dry_run=False), "gone")
        self.assertFalse([e for e in self.events if isinstance(e, tuple) and e[0] == "press"])


class Watcher(unittest.TestCase):
    BANNER = [node([0], "AXWindow"), node([0, 0], v="FaceTime 음성 통화"), node([0, 1], v="010 9999-0000"),
              node([0, 2], "AXButton", d="거절"), node([0, 3], "AXButton", d="수락")]

    def setUp(self):
        self.orig = (phone.ax, dict(phone.os.environ), phone.ax_press)
        self.fake = FakeAX([menu()])
        phone.ax = self.fake
        phone.ax_press = lambda proc, path, action="": self.fake.acts.append(("press", proc, path, action))
        phone.os.environ["MY_PHONE_NUMBER"] = ME
        phone.os.environ.pop("MY_CALLER_LABEL", None)
        phone.os.environ.pop("PHONE_DECLINE_OTHERS", None)

    def tearDown(self):
        phone.ax, phone.ax_press = self.orig[0], self.orig[2]
        phone.os.environ.clear()
        phone.os.environ.update(self.orig[1])

    def test_stranger_is_never_pressed(self):
        phone.handle_banner("NotificationCenter", phone.classify_banner(self.BANNER), dry_run=False)
        self.assertEqual(self.fake.acts, [])

    def test_stranger_declined_only_when_opted_in(self):
        phone.os.environ["PHONE_DECLINE_OTHERS"] = "1"
        phone.handle_banner("NotificationCenter", phone.classify_banner(self.BANNER), dry_run=False)
        self.assertEqual(self.fake.acts, [("press", "NotificationCenter", [0, 2], "")])

    def test_user_dry_run_presses_nothing(self):
        nodes = [dict(n) for n in self.BANNER]
        nodes[2]["v"] = "+1 202-555-0178"
        phone.handle_banner("NotificationCenter", phone.classify_banner(nodes), dry_run=True)
        self.assertEqual(self.fake.acts, [])

    def test_video_from_user_ignored(self):
        nodes = [dict(n) for n in self.BANNER]
        nodes[1]["v"] = "FaceTime 영상 통화"
        nodes[2]["v"] = "+12025550178"
        phone.handle_banner("NotificationCenter", phone.classify_banner(nodes), dry_run=False)
        self.assertEqual(self.fake.acts, [])


class EventLoop(unittest.TestCase):
    NODES = Watcher.BANNER

    def ev(self, ts):
        return {"ok": True, "ev": "nc", "ts": ts * 1000.0, "snap": {"nodes": self.NODES}}

    def test_stale_event_dropped(self):
        calls = []
        h = lambda *a: calls.append(a) or "answered"
        self.assertIsNone(phone.process_event(self.ev(100.0), {}, 106.0, False, handler=h))
        self.assertEqual(calls, [])
        self.assertEqual(phone.process_event(self.ev(100.0), {}, 101.0, False, handler=h), "answered")

    def test_same_ringing_banner_once(self):
        handled, calls = {}, []
        h = lambda *a: calls.append(a) or "ignored"
        phone.process_event(self.ev(10.0), handled, 10.5, False, handler=h)
        phone.process_event(self.ev(12.0), handled, 12.5, False, handler=h)
        self.assertEqual(len(calls), 1)

    def test_callback_after_answered_call_is_handled(self):
        handled, calls = {}, []
        h = lambda *a: calls.append(a) or "answered"
        phone.process_event(self.ev(10.0), handled, 10.5, False, handler=h)
        phone.process_event(self.ev(40.0), handled, 40.5, False, handler=h)  # user calls back
        self.assertEqual(len(calls), 2)

    def test_handler_error_does_not_crash(self):
        def boom(*a):
            raise phone.AXError("action not found")
        self.assertEqual(phone.process_event(self.ev(5.0), {}, 5.1, False, handler=boom), "error")

    def test_non_banner_and_errors_skipped(self):
        self.assertIsNone(phone.process_event({"ok": True, "ev": "beat", "ts": 0}, {}, 0, False))
        ev = {"ok": True, "ev": "nc", "ts": 1000.0, "snap": {"nodes": [node([0, 0], v="메시지")]}}
        self.assertIsNone(phone.process_event(ev, {}, 1.0, False))


class WatchLoop(unittest.TestCase):
    def test_survives_errors_and_logs(self):
        seq = [phone.AXError("boom"), RuntimeError("weird"),
               {"NotificationCenter": {"windows": 3, "nodes": [], "elapsed": 0.01}}]
        polls, logs = [], []
        orig = (phone.snap, phone.time.sleep, phone.log, phone.rotate_log)

        def fake_snap(*a, **k):
            polls.append(1)
            if len(polls) > 4:
                raise KeyboardInterrupt  # end the test
            x = seq[min(len(polls) - 1, len(seq) - 1)]
            if isinstance(x, Exception):
                raise x
            return x
        phone.snap, phone.time.sleep, phone.log, phone.rotate_log = fake_snap, lambda s: None, logs.append, lambda: None
        try:
            with self.assertRaises(KeyboardInterrupt):
                phone.watch(dry_run=True)
        finally:
            phone.snap, phone.time.sleep, phone.log, phone.rotate_log = orig
        self.assertEqual(len(polls), 5)  # kept polling after two errors
        self.assertTrue(any("watcher error #1" in m for m in logs))
        self.assertTrue(any("AX watcher running" in m for m in logs))

    def test_log_survives_closed_stdout(self):
        orig = sys.stdout
        class Broken:
            def write(self, *_):
                raise BrokenPipeError
            def flush(self):
                raise BrokenPipeError
        sys.stdout = Broken()
        try:
            phone.log("still alive")
        finally:
            sys.stdout = orig


@unittest.skipUnless(os.getenv("HAETAE_LIVE_AX") == "1" and phone.ax_trusted(), "opt-in live Accessibility test")
class NativeAX(unittest.TestCase):
    def test_notification_center_fast_and_bounded(self):
        import axnative
        t = time.time()
        r = axnative.snapshot("NotificationCenter", budget_s=5.0)
        self.assertLess(time.time() - t, 1.0)
        self.assertTrue(r["running"])
        r = axnative.snapshot("NotificationCenter", budget_s=0.0)  # budget is a hard stop
        self.assertFalse(r["complete"])
        self.assertEqual(r["nodes"], [])

    def test_missing_process_and_bad_path(self):
        import axnative
        self.assertFalse(axnative.snapshot("NoSuchProcessXYZ")["running"])
        self.assertFalse(axnative.press("NotificationCenter", [99, 0], "수락"))


class InCallLayout(unittest.TestCase):
    def setUp(self):
        nodes = [node([0], "AXWindow"), node([0, 0], "AXGroup", d="FaceTime 음성 통화, 0:25"),
                 node([0, 0, 0, 0, 0, 0, 0, 6], "AXButton", d="종료")]
        self.snaps = {"NotificationCenter": {"nodes": nodes}, "FaceTime": {"nodes": []}}

    def test_connected_with_end_button(self):
        self.assertEqual(phone.call_state_from(self.snaps), "connected")
        nodes = self.snaps["NotificationCenter"]["nodes"]
        self.assertEqual(phone.find_control(nodes, phone.END_WORDS), ([0, 0, 0, 0, 0, 0, 0, 6], ""))

    def test_hud_is_not_an_incoming_banner(self):
        self.assertIsNone(phone.classify_banner(self.snaps["NotificationCenter"]["nodes"]))

    def test_ringing_without_timer(self):
        import copy
        s = copy.deepcopy(self.snaps)
        for n in s["NotificationCenter"]["nodes"]:
            n["d"] = n["d"].replace(", 0:25", "")
        self.assertEqual(phone.call_state_from(s), "ringing")

    def test_ended_when_hud_gone(self):
        s = {"NotificationCenter": {"nodes": []}, "FaceTime": {"nodes": []}}
        self.assertEqual(phone.call_state_from(s), "none")

    def test_audio_banner_with_video_button_stays_audio(self):
        nodes = [dict(n) for n in self.snaps["NotificationCenter"]["nodes"]]
        nodes.append(node([0, 0, 0, 0, 0, 0, 0, 9], "AXButton", d="수락"))
        nodes.append(node([0, 0, 0, 0, 0, 0, 0, 10], "AXButton", d="거절"))
        self.assertEqual(phone.classify_banner(nodes)["kind"], "audio")


class CallState(unittest.TestCase):
    def test_debounced_remote_hangup(self):
        seq = ["connected", "none", "connected", "none", "none"]
        orig, orig_csf = phone.snap, phone.call_state_from
        phone.call_state_from = lambda snaps: snaps  # snap() below already returns a state
        try:
            phone.snap = lambda *a, **k: seq.pop(0) if len(seq) > 1 else seq[0]
            call = phone.FaceTimeCall.__new__(phone.FaceTimeCall)
            call._s, call._none_polls, call.seen_active = "none", 0, False
            call._fresh, call._stop = threading.Event(), threading.Event()
            got = []
            for _ in range(5):
                call._poll()
                got.append(call._s)
        finally:
            phone.snap, phone.call_state_from = orig, orig_csf
        self.assertEqual(got, ["connected", "connected", "connected", "connected", "none"])


if __name__ == "__main__":
    unittest.main()
