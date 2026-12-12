# -*- coding: utf-8 -*-
"""
Voice Typer (অফলাইন) - কথা বললেই যেকোনো জায়গায় লেখা হয়ে যাবে (Windows 10/11)
English : Vosk (স্ট্রিমিং - কথা বলার সাথে সাথে শব্দ টাইপ হয়)
বাংলা   : Whisper (বাক্য শেষ হলে লেখা ওঠে)
শর্টকাট : F8 = শুরু/বন্ধ,  F9 = ভাষা বদল
"""
import collections
import ctypes
import json
import os
import queue
import re
import sys
import threading
import tkinter as tk
from ctypes import wintypes

# --noconsole exe-তে stdout/stderr থাকে না; ডাউনলোড বার ইত্যাদি ক্র্যাশ করে, তাই ঠিক করা
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")

import numpy as np
import sounddevice as sd

try:
    import keyboard
except Exception:
    keyboard = None
try:
    import winsound
except Exception:
    winsound = None

# ---------------- সেটিংস ----------------
HOTKEY_TOGGLE = "f8"
HOTKEY_LANG = "f9"
LANGUAGES = [("en", "English"), ("en-in", "English (IN accent)"), ("bn", "বাংলা")]

# ভাষা -> মডেলের তালিকা (প্রথম যেটা পাওয়া যায় সেটা ব্যবহার হয়)
VOSK_MODELS = {
    "en": ["vosk-model-en-us-0.22-lgraph", "vosk-model-small-en-us-0.15"],
    "en-in": ["vosk-model-small-en-in-0.4", "vosk-model-small-en-us-0.15"],
}
GAIN_TARGET_PEAK = 12000      # স্বয়ংক্রিয় ভলিউম বাড়ানোর লক্ষ্য
GAIN_MAX = 25.0               # সর্বোচ্চ কতগুণ বাড়াবে
WHISPER_NAME = "small"        # দ্রুত চাইলে "base", বেশি নির্ভুল চাইলে "medium"

SAMPLE_RATE = 16000
BLOCK = 1600                  # 0.1 সেকেন্ড
END_SILENCE_BLOCKS = 7        # বাংলায় 0.7 সেকেন্ড চুপ থাকলে বাক্য শেষ
MAX_BLOCKS = 150
MIN_VOICED_BLOCKS = 4
MIN_THRESHOLD = 80
MAX_THRESHOLD = 1500


def base_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


MODELS_DIR = os.path.join(base_dir(), "models")

# English: মুখে বললে চিহ্ন
EN_TWO = {"full stop": ".", "question mark": "?", "exclamation mark": "!",
          "new line": "\n", "new paragraph": "\n\n"}
EN_ONE = {"comma": ",", "colon": ":"}

# বাংলা: মুখে বললে চিহ্ন
BN_COMMANDS = [
    ("নতুন লাইন", "\n"), ("নিউ লাইন", "\n"), ("new line", "\n"),
    ("দাঁড়ি", "।"), ("দাড়ি", "।"),
    ("প্রশ্নবোধক চিহ্ন", "?"), ("question mark", "?"),
    ("কমা", ","), ("comma", ","),
]


# ---------------- যেকোনো অ্যাপে টাইপ (SendInput + Unicode) ----------------
ULONG_PTR = ctypes.c_size_t


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ULONG_PTR)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD),
                ("wParamH", wintypes.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
VK_RETURN = 0x0D
VK_BACK = 0x08


def _send(inputs):
    arr = (INPUT * len(inputs))(*inputs)
    ctypes.windll.user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))


def _key(vk=0, scan=0, flags=0):
    return INPUT(1, _INPUTUNION(ki=KEYBDINPUT(vk, scan, flags, 0, 0)))


def press_vk(vk):
    _send([_key(vk=vk), _key(vk=vk, flags=KEYEVENTF_KEYUP)])


def type_text(text):
    for ch in text:
        if ch == "\n":
            press_vk(VK_RETURN)
            continue
        data = ch.encode("utf-16-le")
        for i in range(0, len(data), 2):
            unit = int.from_bytes(data[i:i + 2], "little")
            _send([_key(scan=unit, flags=KEYEVENTF_UNICODE),
                   _key(scan=unit, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)])


def beep(freq):
    if winsound:
        threading.Thread(target=lambda: winsound.Beep(freq, 120), daemon=True).start()


def bn_postprocess(text):
    s = " " + text.strip() + " "
    for phrase, rep in BN_COMMANDS:
        s = re.sub(r"(?<=\s)" + re.escape(phrase) + r"(?=\s)", " " + rep + " ",
                   s, flags=re.IGNORECASE)
    s = re.sub(r"\s+([।,?.!])", r"\1", s)
    s = re.sub(r"[ \t]*\n[ \t]*", "\n", s)
    s = s.strip(" ")
    if not s:
        return ""
    return s if s.endswith("\n") else s + " "


class AutoGain:
    """ল্যাপটপের আস্তে মাইকের আওয়াজ স্বয়ংক্রিয়ভাবে বাড়িয়ে দেয়।"""

    def __init__(self):
        self.env = 400.0

    def process(self, block):
        peak = float(np.max(np.abs(block))) if block.size else 0.0
        self.env = max(peak, self.env * 0.995, 400.0)
        gain = min(GAIN_MAX, max(1.0, GAIN_TARGET_PEAK / self.env))
        return np.clip(block.astype(np.float32) * gain, -32768, 32767).astype(np.int16)


# ---------------- English: শব্দ ধরে ধরে সাথে সাথে টাইপ ----------------
class EnglishTyper:
    """Vosk-এর আংশিক ফলাফল থেকে শব্দ স্থির হলেই টাইপ করে।"""

    def __init__(self):
        self.pos = 0
        self.sentence_start = True
        self.last_space = False

    def reset_pos(self):
        self.pos = 0

    def _punct(self, p):
        if self.last_space:
            press_vk(VK_BACK)
            self.last_space = False
        if p.startswith("\n"):
            type_text(p)
            self.sentence_start = True
            return
        type_text(p + " ")
        self.last_space = True
        if p in ".?!":
            self.sentence_start = True

    def _word(self, w):
        lw = w.lower()
        if lw == "i" or lw.startswith("i'"):
            w = "I" + w[1:]
        elif self.sentence_start:
            w = w[:1].upper() + w[1:]
        type_text(w + " ")
        self.last_space = True
        self.sentence_start = False

    def feed(self, words, final):
        limit = len(words) if final else len(words) - 1
        while self.pos < limit:
            w = words[self.pos]
            if self.pos + 1 < len(words):
                two = (w + " " + words[self.pos + 1]).lower()
                if two in EN_TWO:
                    self._punct(EN_TWO[two])
                    self.pos += 2
                    continue
            if w.lower() in EN_ONE:
                self._punct(EN_ONE[w.lower()])
            else:
                self._word(w)
            self.pos += 1


# ---------------- ইঞ্জিন ----------------
class Dictation:
    def __init__(self, ui):
        self.ui = ui
        self.active = False
        self.rid = 0
        self.lang_index = 0
        self.jobs = queue.Queue()
        self._vosk = {}
        self._whisper = None
        self._lock = threading.Lock()
        threading.Thread(target=self._bn_worker, daemon=True).start()

    @property
    def lang(self):
        return LANGUAGES[self.lang_index][0]

    def alive(self, rid):
        return self.active and rid == self.rid

    def start(self):
        self.rid += 1
        rid = self.rid
        self.active = True
        target = self._run_bengali if self.lang == "bn" else self._run_english
        threading.Thread(target=target, args=(rid,), daemon=True).start()

    def stop(self):
        self.active = False

    def _fail(self, msg):
        self.active = False
        self.ui("state", "off")
        self.ui("status", msg)

    # ---- মডেল লোড ----
    def _get_vosk(self, lang):
        with self._lock:
            from vosk import Model, SetLogLevel
            SetLogLevel(-1)
            names = VOSK_MODELS[lang]
            for name in names:
                if name in self._vosk:
                    return self._vosk[name]
            self.ui("status", "English মডেল লোড হচ্ছে... (একটু সময় লাগবে)")
            for name in names:
                path = os.path.join(MODELS_DIR, name)
                if os.path.isdir(path):
                    self._vosk[name] = Model(path)
                    return self._vosk[name]
            name = names[-1]
            self._vosk[name] = Model(model_name=name)  # ফোল্ডারে না পেলে ডাউনলোড (নেট লাগবে)
            return self._vosk[name]

    def _get_whisper(self):
        with self._lock:
            if self._whisper is None:
                self.ui("status", "বাংলা মডেল লোড হচ্ছে... (একটু সময় লাগবে)")
                from faster_whisper import WhisperModel
                path = os.path.join(MODELS_DIR, "whisper-" + WHISPER_NAME)
                threads = os.cpu_count() or 4
                if os.path.isdir(path):
                    self._whisper = WhisperModel(path, device="cpu", compute_type="int8",
                                                 cpu_threads=threads)
                else:
                    self._whisper = WhisperModel(WHISPER_NAME, device="cpu", compute_type="int8",
                                                 cpu_threads=threads, download_root=MODELS_DIR)
            return self._whisper

    def _open_stream(self, q):
        def cb(indata, frames, t, status):
            q.put(indata.copy())
        stream = sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                                blocksize=BLOCK, callback=cb)
        stream.start()
        return stream

    # ---- English (স্ট্রিমিং) ----
    def _run_english(self, rid):
        try:
            from vosk import KaldiRecognizer
            model = self._get_vosk(self.lang)
            rec = KaldiRecognizer(model, SAMPLE_RATE)
        except Exception as e:
            self._fail("English মডেল লোড হয়নি: " + str(e)[:80])
            return
        q = queue.Queue()
        try:
            stream = self._open_stream(q)
        except Exception:
            self._fail("মাইক্রোফোন চালু করা যায়নি। মাইক্রোফোন চেক করো।")
            return
        typer = EnglishTyper()
        agc = AutoGain()
        self.ui("status", "শুনছি (English)... বলো")
        while self.alive(rid):
            try:
                block = q.get(timeout=0.3)
            except queue.Empty:
                continue
            if rec.AcceptWaveform(agc.process(block).tobytes()):
                text = json.loads(rec.Result()).get("text", "")
                typer.feed(text.split(), True)
                typer.reset_pos()
            else:
                part = json.loads(rec.PartialResult()).get("partial", "")
                if part:
                    typer.feed(part.split(), False)
        try:
            stream.stop()
            stream.close()
        except Exception:
            pass
        try:
            text = json.loads(rec.FinalResult()).get("text", "")
            typer.feed(text.split(), True)
        except Exception:
            pass

    # ---- বাংলা (বাক্য ধরে) ----
    def _run_bengali(self, rid):
        try:
            self._get_whisper()
        except Exception as e:
            self._fail("বাংলা মডেল লোড হয়নি: " + str(e)[:80])
            return
        q = queue.Queue()
        try:
            stream = self._open_stream(q)
        except Exception:
            self._fail("মাইক্রোফোন চালু করা যায়নি। মাইক্রোফোন চেক করো।")
            return
        self.ui("status", "শুনছি (বাংলা)... বলো, থামলে লেখা উঠবে")
        noise, pre, buf = [], collections.deque(maxlen=3), []
        speaking, silent, thr = False, 0, None
        while self.alive(rid):
            try:
                block = q.get(timeout=0.3)
            except queue.Empty:
                continue
            rms = float(np.sqrt(np.mean(block.astype(np.float32) ** 2)))
            if thr is None:
                noise.append(rms)
                if len(noise) >= 5:
                    thr = min(max(MIN_THRESHOLD, float(np.median(noise)) * 2.2), MAX_THRESHOLD)
                continue
            if rms > (thr * 0.6 if speaking else thr):
                if not speaking:
                    speaking = True
                    buf = list(pre)
                buf.append(block)
                silent = 0
            elif speaking:
                buf.append(block)
                silent += 1
                if silent >= END_SILENCE_BLOCKS:
                    self._finish(buf, silent)
                    buf, speaking, silent = [], False, 0
            else:
                pre.append(block)
            if speaking and len(buf) >= MAX_BLOCKS:
                self._finish(buf, silent)
                buf, speaking, silent = [], False, 0
        try:
            stream.stop()
            stream.close()
        except Exception:
            pass
        if speaking and buf:
            self._finish(buf, silent)

    def _finish(self, buf, silent):
        if len(buf) - silent < MIN_VOICED_BLOCKS:
            return
        self.ui("status", "বুঝছি...")
        self.jobs.put(np.concatenate(buf).flatten())

    def _bn_worker(self):
        while True:
            pcm = self.jobs.get()
            try:
                model = self._get_whisper()
                audio = pcm.astype(np.float32) / 32768.0
                peak = float(np.max(np.abs(audio))) if audio.size else 0.0
                if peak > 0:
                    audio = audio * min(0.9 / peak, 40.0)  # আস্তে বললেও ভলিউম বাড়িয়ে নেয়
                segments, _ = model.transcribe(audio, language="bn", beam_size=1,
                                               condition_on_previous_text=False)
                text = "".join(s.text for s in segments).strip()
            except Exception as e:
                self.ui("status", "সমস্যা: " + str(e)[:70])
                continue
            out = bn_postprocess(text)
            if out:
                type_text(out)
                self.ui("status", "লেখা হয়েছে: " + text)
            else:
                self.ui("status", "বুঝতে পারিনি, আবার বলো")


# ---------------- ছোট ভাসমান উইন্ডো ----------------
class App:
    def __init__(self):
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
        self.cmds = queue.Queue()
        self.engine = Dictation(lambda k, t: self.cmds.put((k, t)))

        self.root = tk.Tk()
        self.root.title("Voice Typer")
        self.root.attributes("-topmost", True)
        self.root.resizable(False, False)
        w, h = 300, 150
        sw = self.root.winfo_screenwidth()
        self.root.geometry("%dx%d+%d+%d" % (w, h, sw - w - 30, 60))

        self.btn = tk.Button(self.root, text="শুরু করো (F8)", font=("Nirmala UI", 13, "bold"),
                             bg="#dddddd", height=2, command=self.toggle)
        self.btn.pack(fill="x", padx=8, pady=(8, 4))
        self.lang_btn = tk.Button(self.root, font=("Nirmala UI", 11), command=self.switch_lang)
        self.lang_btn.pack(fill="x", padx=8, pady=2)
        self.status = tk.Label(self.root, text="প্রস্তুত", font=("Nirmala UI", 10),
                               wraplength=280, justify="left", anchor="w")
        self.status.pack(fill="both", expand=True, padx=8, pady=(2, 6))
        self._update_lang_btn()

        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.update()
        self._no_activate()

        if keyboard:
            try:
                keyboard.add_hotkey(HOTKEY_TOGGLE, lambda: self.cmds.put(("toggle", "")))
                keyboard.add_hotkey(HOTKEY_LANG, lambda: self.cmds.put(("lang", "")))
            except Exception:
                pass
        self.root.after(100, self.poll)

    def _no_activate(self):
        """বাটনে ক্লিক করলেও অন্য উইন্ডো থেকে ফোকাস সরবে না।"""
        try:
            user32 = ctypes.windll.user32
            hwnd = user32.GetParent(self.root.winfo_id())
            style = user32.GetWindowLongW(hwnd, -20) | 0x08000000  # WS_EX_NOACTIVATE
            user32.SetWindowLongW(hwnd, -20, style)
            self.root.withdraw()
            self.root.deiconify()
        except Exception:
            pass

    def _update_lang_btn(self):
        self.lang_btn.config(text="ভাষা: %s (F9)" % LANGUAGES[self.engine.lang_index][1])

    def toggle(self):
        if self.engine.active:
            self.engine.stop()
            self.set_state("off")
            self.status.config(text="বন্ধ")
            beep(600)
        else:
            self.engine.start()
            self.set_state("on")
            beep(900)

    def switch_lang(self):
        self.engine.lang_index = (self.engine.lang_index + 1) % len(LANGUAGES)
        self._update_lang_btn()
        if self.engine.active:
            self.engine.start()  # নতুন ভাষায় আবার চালু (পুরোনোটা নিজে থেমে যায়)

    def set_state(self, state):
        if state == "on":
            self.btn.config(text="● শুনছি — বন্ধ করো (F8)", bg="#ff8a80")
        else:
            self.btn.config(text="শুরু করো (F8)", bg="#dddddd")

    def poll(self):
        try:
            while True:
                kind, text = self.cmds.get_nowait()
                if kind == "toggle":
                    self.toggle()
                elif kind == "lang":
                    self.switch_lang()
                elif kind == "status":
                    self.status.config(text=text)
                elif kind == "state":
                    self.set_state(text)
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

    def close(self):
        self.engine.stop()
        try:
            if keyboard:
                keyboard.unhook_all()
        except Exception:
            pass
        self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    App().run()
