"""按住小人说话：在本机录音、听写。录音只在内存里，不落盘、不出这台电脑。

- 听写用 SenseVoice（sherpa-onnx 运行），中英文都认。模型 160 多 MB，不随仓库发，用户点了才下载，下载后核对 SHA-256
- 念回复用的是 macOS 自带的声音，在 pet.html 里，不经过这里
- 三个依赖（sherpa-onnx、sounddevice、numpy）都在可选依赖 pet 里，没装时小人仍能打字对话
"""
from __future__ import annotations

import hashlib
import importlib.util
import shutil
import ssl
import tarfile
import tempfile
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from .paths import TOOLS_DIR

RATE = 16000                    # 模型要的采样率，录音直接按这个录
MIN_SECONDS, MAX_SECONDS = 0.4, 60
MODEL_NAME = "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2025-09-09"
MODEL_URL = f"https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/{MODEL_NAME}.tar.bz2"
MODEL_SHA256 = "7305f7905bfcf77fa0b39388a313f3da35c68d971661a65475b56fb2162c8e63"
MODEL_DIR = TOOLS_DIR / "voice" / MODEL_NAME
MODEL_FILES = ("model.int8.onnx", "tokens.txt")

NOT_HEARD = "没听清，按住再说一遍"
NO_MIC = "麦克风没有声音。到系统设置的隐私与安全性里，允许启动小人的那个程序使用麦克风"


class VoiceError(Exception):
    pass


def installed() -> bool:
    return all(importlib.util.find_spec(name) for name in ("sherpa_onnx", "sounddevice", "numpy"))


def model_ready(directory: Path | None = None) -> bool:
    return all(((directory or MODEL_DIR) / name).is_file() for name in MODEL_FILES)


def _certificates() -> ssl.SSLContext:
    """python.org 装的 Python 默认没有根证书，HTTPS 会校验失败；这时用 macOS 自带的那份，校验照做。"""
    context = ssl.create_default_context()
    system = Path("/etc/ssl/cert.pem")
    if not context.cert_store_stats()["x509_ca"] and system.is_file():
        context.load_verify_locations(system)
    return context


def download_model(progress: Callable[[int], None] = lambda _p: None, url: str = MODEL_URL,
                   sha256: str = MODEL_SHA256, directory: Path | None = None) -> None:
    """下载、核对、只解出要用的两个文件。先放临时目录，全好了再挪过去，中断不会留下半个模型。"""
    directory = directory or MODEL_DIR
    directory.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory.parent) as tmp:
        archive, out = Path(tmp) / "model.tar.bz2", Path(tmp) / "model"
        digest, done, last = hashlib.sha256(), 0, -1
        try:
            with urllib.request.urlopen(url, timeout=60, context=_certificates()) as response, archive.open("wb") as stream:
                total = int(response.headers.get("Content-Length") or 0)
                while chunk := response.read(1 << 18):
                    stream.write(chunk)
                    digest.update(chunk)
                    done += len(chunk)
                    percent = done * 100 // total if total else 0
                    if percent != last:
                        last = percent
                        progress(percent)
        except OSError as e:
            raise VoiceError("语音模型没下完，检查网络后再点一次") from e
        if digest.hexdigest() != sha256:
            raise VoiceError("语音模型校验不通过，没有安装，请再点一次重新下载")
        out.mkdir()
        with tarfile.open(archive, "r:bz2") as bundle:
            for member in bundle:
                name = Path(member.name).name
                if member.isfile() and name in MODEL_FILES:
                    with bundle.extractfile(member) as source, (out / name).open("wb") as target:
                        shutil.copyfileobj(source, target)
        if not model_ready(out):
            raise VoiceError("语音模型的文件不全，没有安装")
        shutil.rmtree(directory, ignore_errors=True)
        out.rename(directory)


class Recognizer:
    """模型第一次听写时才加载，之后留着，后面每句就快了。"""

    def __init__(self, directory: Path | None = None):
        self.directory, self._model = directory or MODEL_DIR, None

    def __call__(self, pcm: bytes) -> str:
        import numpy as np
        import sherpa_onnx
        if self._model is None:
            self._model = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=str(self.directory / "model.int8.onnx"), tokens=str(self.directory / "tokens.txt"),
                num_threads=2, use_itn=True)
        stream = self._model.create_stream()
        stream.accept_waveform(RATE, np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768)
        self._model.decode_stream(stream)
        return stream.result.text.strip()


class Recorder:
    """按下开始录，松开拿走。最长录一分钟，忘了松手也不会一直录下去。"""

    def __init__(self) -> None:
        self._stream, self._chunks, self._size = None, [], 0

    def start(self) -> None:
        import sounddevice
        self.stop()
        self._chunks, self._size = [], 0

        def keep(data: Any, _frames: int, _time: Any, _status: Any) -> None:
            if self._size < MAX_SECONDS * RATE * 2:
                self._chunks.append(bytes(data))
                self._size += len(data)
        try:
            self._stream = sounddevice.RawInputStream(samplerate=RATE, channels=1, dtype="int16", callback=keep)
            self._stream.start()
        except sounddevice.PortAudioError as e:
            self._stream = None
            raise VoiceError("打不开麦克风，检查有没有接好、是否允许使用") from e

    def stop(self) -> bytes:
        stream, self._stream = self._stream, None
        if stream is None:
            return b""
        stream.stop()
        stream.close()
        return b"".join(self._chunks)


class VoiceSession:
    """窗口和录音、听写之间的那一层。动作排成一队做，松手比开麦快时顺序也不会乱。

    emit 会在别的线程里被调用，内容是 {"state": ..., ...}：
    missing 没装组件 / need-model 没下模型 / downloading 带 percent / ready / listening / text 带 text / error 带 text
    """

    def __init__(self, emit: Callable[[dict], None], recorder: Any = None, recognize: Callable[[bytes], str] | None = None,
                 has_deps: Callable[[], bool] = installed, has_model: Callable[[], bool] = model_ready,
                 download: Callable[[Callable[[int], None]], None] = download_model):
        self.emit, self.recorder, self.recognize = emit, recorder or Recorder(), recognize or Recognizer()
        self.has_deps, self.has_model, self._download = has_deps, has_model, download
        self._queue = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pet-voice")
        self._downloading = threading.Lock()

    def _run(self, work: Callable[[], None]):
        def guarded() -> None:
            try:
                work()
            except VoiceError as e:
                self.emit({"state": "error", "text": str(e)})
            except Exception as e:  # noqa: BLE001 —— 后台线程里的错没人接，不说出来小人就会一直停在「在听」
                self.emit({"state": "error", "text": f"语音出错了：{type(e).__name__}"})
        return self._queue.submit(guarded)

    def listen(self):
        def work() -> None:
            if not self.has_deps():
                return self.emit({"state": "missing"})
            if not self.has_model():
                return self.emit({"state": "need-model"})
            self.recorder.start()
            self.emit({"state": "listening"})
        return self._run(work)

    def finish(self):
        def work() -> None:
            pcm = self.recorder.stop()
            if not pcm:
                return
            if not any(pcm):  # 没有权限时系统不报错，只给一段全是零的录音
                raise VoiceError(NO_MIC)
            text = self.recognize(pcm) if len(pcm) >= MIN_SECONDS * RATE * 2 else ""
            self.emit({"state": "text", "text": text} if text.strip("。，、？！,.?! ") else
                      {"state": "error", "text": NOT_HEARD})
        return self._run(work)

    def cancel(self):
        return self._run(lambda: self.recorder.stop() and None)

    def download(self) -> threading.Thread | None:
        if not self._downloading.acquire(blocking=False):
            return None  # 已经在下了

        def work() -> None:
            try:
                self.emit({"state": "downloading", "percent": 0})
                self._download(lambda percent: self.emit({"state": "downloading", "percent": percent}))
                self.emit({"state": "ready"})
            except Exception as e:  # noqa: BLE001
                self.emit({"state": "error", "text": str(e) if isinstance(e, VoiceError) else "语音模型没装上，请再点一次"})
            finally:
                self._downloading.release()
        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        return thread
