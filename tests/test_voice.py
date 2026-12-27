"""按住说话：模型下载核对、动作排队、没权限和没听清时的提示。不开麦克风，不下载真模型。"""

import hashlib
import io
import tarfile
import threading

import pytest

import ecom_twin.voice as voice
from ecom_twin.voice import MIN_SECONDS, NO_MIC, NOT_HEARD, RATE, VoiceError, VoiceSession, download_model, model_ready

TALK = b"\x01\x02" * RATE           # 一秒有声音的录音


class FakeRecorder:
    def __init__(self, pcm=TALK, error=None):
        self.pcm, self.error, self.log = pcm, error, []

    def start(self):
        self.log.append("start")
        if self.error:
            raise self.error

    def stop(self):
        self.log.append("stop")
        return self.pcm


def session(recorder=None, recognize=lambda _pcm: "查一下库存", **kw):
    events = []
    kw = {"has_deps": lambda: True, "has_model": lambda: True, **kw}
    return VoiceSession(events.append, recorder or FakeRecorder(), recognize, **kw), events


def bundle(tmp_path, names):
    path = tmp_path / "m.tar.bz2"
    with tarfile.open(path, "w:bz2") as tar:
        for name in names:
            info = tarfile.TarInfo(name)
            info.size = 3
            tar.addfile(info, io.BytesIO(b"abc"))
    return path.as_uri(), hashlib.sha256(path.read_bytes()).hexdigest()


def test_hold_and_release_gives_text():
    s, events = session()
    s.listen()
    s.finish().result(5)
    assert events == [{"state": "listening"}, {"state": "text", "text": "查一下库存"}]


def test_missing_parts_are_reported_without_opening_the_microphone():
    for kw, state in (({"has_deps": lambda: False}, "missing"), ({"has_model": lambda: False}, "need-model")):
        recorder = FakeRecorder(b"")
        s, events = session(recorder, **kw)
        s.listen().result(5)
        assert events == [{"state": state}] and recorder.log == []


def test_cancel_drops_the_recording():
    recorder = FakeRecorder()
    s, events = session(recorder)
    s.listen()
    s.cancel().result(5)
    assert events == [{"state": "listening"}] and recorder.log == ["start", "stop"]


@pytest.mark.parametrize("pcm,heard,expected", [
    (b"\0\0" * RATE, "不该送去听写", NO_MIC),
    (b"\x01\x02" * int(RATE * MIN_SECONDS / 2), "太短了", NOT_HEARD),
    (TALK, "。", NOT_HEARD),
    (TALK, "", NOT_HEARD),
])
def test_unusable_recordings_explain_themselves(pcm, heard, expected):
    s, events = session(FakeRecorder(pcm), lambda _pcm: heard)
    s.finish().result(5)
    assert events == [{"state": "error", "text": expected}]


def test_errors_reach_the_page_and_do_not_stop_the_queue():
    def broken(_pcm):
        raise RuntimeError("模型坏了")
    s, events = session(FakeRecorder(error=VoiceError("打不开麦克风")), broken)
    s.listen()
    s.finish()
    s.cancel().result(5)
    assert events == [{"state": "error", "text": "打不开麦克风"}, {"state": "error", "text": "语音出错了：RuntimeError"}]


def test_download_reports_progress_and_runs_once():
    gate = threading.Event()

    def download(progress):
        progress(50)
        gate.wait(5)
    s, events = session(download=download)
    thread = s.download()
    assert s.download() is None                      # 正在下，再点一次不重复下
    gate.set()
    thread.join(5)
    assert [e["state"] for e in events] == ["downloading", "downloading", "ready"]


def test_model_is_verified_before_install(tmp_path):
    target = tmp_path / "models" / "m"
    url, digest = bundle(tmp_path, ["x/model.int8.onnx", "x/tokens.txt", "x/../../evil.sh", "x/test.wav"])
    with pytest.raises(VoiceError, match="校验"):
        download_model(url=url, sha256="0" * 64, directory=target)
    assert not target.exists()
    seen = []
    download_model(seen.append, url=url, sha256=digest, directory=target)
    assert model_ready(target) and seen[-1] == 100
    assert sorted(p.name for p in target.iterdir()) == ["model.int8.onnx", "tokens.txt"]
    assert [p.name for p in target.parent.iterdir()] == ["m"]      # 临时文件不留


def test_incomplete_or_unreachable_model_is_not_installed(tmp_path):
    target = tmp_path / "models" / "m"
    url, digest = bundle(tmp_path, ["x/tokens.txt"])
    with pytest.raises(VoiceError, match="不全"):
        download_model(url=url, sha256=digest, directory=target)
    with pytest.raises(VoiceError, match="网络"):
        download_model(url=(tmp_path / "none").as_uri(), directory=target)
    assert not model_ready(target)


def test_recording_is_kept_in_memory_and_capped(monkeypatch):
    sounddevice = pytest.importorskip("sounddevice")
    made = {}

    class Stream:
        def __init__(self, callback, **kw):
            made.update(kw, callback=callback)

        def start(self): ...
        def stop(self): ...
        def close(self): ...
    monkeypatch.setattr(sounddevice, "RawInputStream", Stream)
    monkeypatch.setattr(voice, "MAX_SECONDS", 1)
    r = voice.Recorder()
    r.start()
    for _ in range(5):
        made["callback"](b"\x01\x02" * RATE, RATE, None, None)
    assert made["samplerate"] == RATE and made["dtype"] == "int16"
    assert r.stop() == b"\x01\x02" * RATE and r.stop() == b""
