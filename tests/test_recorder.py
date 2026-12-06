"""The recorder is exercised with a fake backend; no audio device is opened."""

import pytest

from parakeet_dictation import recorder as module


class FakeStream:
    def __init__(self, callback):
        self.callback = callback
        self.active = True

    def is_active(self):
        return self.active

    def stop_stream(self):
        self.active = False

    def close(self):
        self.active = False

    def start_stream(self):
        raise AssertionError("PyAudio already starts the stream on open")


class FakeAudio:
    devices = ["MacBook Pro Microphone", "AirPods"]
    opens = []

    def get_device_count(self):
        return len(self.devices)

    def get_device_info_by_index(self, index):
        return {"index": index, "name": self.devices[index], "maxInputChannels": 1}

    def get_default_input_device_info(self):
        return self.get_device_info_by_index(1)

    def open(self, **kwargs):
        self.opens.append(kwargs)
        return FakeStream(kwargs["stream_callback"])

    def terminate(self):
        pass


@pytest.fixture
def recorder(monkeypatch):
    monkeypatch.setattr(module.pyaudio, "PyAudio", FakeAudio)
    monkeypatch.setattr(FakeAudio, "opens", [])
    # The result must not depend on whether this Mac's lid happens to be shut.
    monkeypatch.setattr(module, "lid_closed", lambda: False)
    # Nor on which microphones this Mac has.
    monkeypatch.setattr(module, "builtin_input_names", lambda: {"MacBook Pro Microphone"})
    # And never asks this Mac's real audio devices for anything.
    monkeypatch.setattr(module, "bypass_device_noise_suppression", lambda: None)
    monkeypatch.setattr(module, "bluetooth_companion_outputs", dict)
    instance = module.AudioRecorder()
    yield instance
    instance.cleanup()


def test_automatic_prefers_mac_mic_without_changing_system_default(recorder):
    assert recorder.start()
    assert FakeAudio.opens[-1]["input_device_index"] == 0
    assert recorder.capture_snapshot().device_name == "MacBook Pro Microphone"
    assert recorder.audio.get_default_input_device_info()["name"] == "AirPods"


def test_explicit_airpods_choice_is_respected(recorder):
    recorder.device_name = "AirPods"
    assert recorder.start()
    assert FakeAudio.opens[-1]["input_device_index"] == 1


def test_noise_suppression_is_bypassed_before_every_open(recorder, monkeypatch):
    opens_seen = []
    monkeypatch.setattr(module, "bypass_device_noise_suppression", lambda: opens_seen.append(len(FakeAudio.opens)))
    recorder.device_name = "AirPods"
    assert recorder.start()
    assert opens_seen == [0]
    assert len(FakeAudio.opens) == 1


def test_missing_locked_mic_does_not_silently_switch(recorder):
    recorder.device_name = "Disconnected Headset"
    assert recorder.start() is False
    assert "disconnected" in str(recorder.last_error)
    assert FakeAudio.opens == []


def test_system_default_remains_an_option(recorder):
    recorder.prefer_builtin = False
    assert recorder.start()
    assert FakeAudio.opens[-1]["input_device_index"] == 1


def test_stop_returns_everything_the_stream_delivered(recorder):
    assert recorder.start()
    pcm = b"\x01\x02" * 16000
    recorder._stream.callback(pcm, 16000, {}, 0)
    assert recorder.stop() == pcm
    assert recorder.capture_snapshot().open_delay is not None


def test_zombie_callback_cannot_write_into_a_new_recording(recorder):
    assert recorder.start()
    old = recorder._stream
    recorder.stop()
    assert recorder.start()
    old.callback(b"\x01\x02" * 512, 512, {}, 0)
    assert recorder.frames == []
    assert recorder.capture_snapshot().callbacks == 0


def test_listing_names_every_input_in_portaudio_order(recorder):
    assert recorder.list_input_devices() == ["MacBook Pro Microphone", "AirPods"]


def test_constructing_and_closing_recorder_does_not_initialize_audio(monkeypatch):
    def unexpected():
        pytest.fail("No PortAudio initialization before a request")

    monkeypatch.setattr(module.pyaudio, "PyAudio", unexpected)
    recorder = module.AudioRecorder()
    assert recorder.cleanup()


def test_repeated_sessions_release_workers_and_streams(recorder):
    previous_callback = None
    for index in range(50):
        assert recorder.start()
        stream = recorder._stream
        worker = recorder._recording_thread
        pcm = (index + 1).to_bytes(2, "little") * 512
        if previous_callback is not None:
            previous_callback(b"\xff\x7f" * 512, 512, {}, 0)
        stream.callback(pcm, 512, {}, 0)
        assert recorder.stop() == pcm
        assert not worker.is_alive()
        assert not stream.active
        assert recorder._stream is None
        assert recorder.frames == []
        assert recorder.capture_snapshot().callbacks == 1
        assert not recorder.session_abandoned
        previous_callback = stream.callback


def test_reopen_continues_the_same_recording_on_the_new_default(recorder, monkeypatch):
    recorder.prefer_builtin = False
    assert recorder.start()
    first = recorder._stream
    first.callback(b"\x01\x00" * 8000, 512, {}, 0)
    monkeypatch.setattr(FakeAudio, "devices", ["MacBook Pro Microphone"])
    monkeypatch.setattr(FakeAudio, "get_default_input_device_info",
                        lambda self: self.get_device_info_by_index(0))
    assert recorder.reopen()
    assert recorder._stream is not first and not first.active
    assert recorder.capture_snapshot().device_name == "MacBook Pro Microphone"
    first.callback(b"\x09\x00" * 512, 512, {}, 0)  # The retired stream is ignored.
    recorder._stream.callback(b"\x02\x00" * 8000, 512, {}, 0)
    assert recorder.stop() == b"\x01\x00" * 8000 + b"\x02\x00" * 8000


def test_reopen_refuses_to_replace_a_locked_microphone(recorder, monkeypatch):
    recorder.device_name = "AirPods"
    assert recorder.start()
    recorder._stream.callback(b"\x01\x00" * 512, 512, {}, 0)
    monkeypatch.setattr(FakeAudio, "devices", ["MacBook Pro Microphone"])
    assert recorder.reopen() is False
    assert "disconnected" in str(recorder.last_error)
    assert recorder.stop() == b"\x01\x00" * 512


def test_the_macs_own_microphone_is_found_whatever_language_names_it(recorder, monkeypatch):
    monkeypatch.setattr(FakeAudio, "devices", ["AirPods", "MacBook Pro-Mikrofon"])
    monkeypatch.setattr(module, "builtin_input_names", lambda: {"MacBook Pro-Mikrofon"})
    assert recorder.start()
    assert FakeAudio.opens[-1]["input_device_index"] == 1
    recorder.stop()
    monkeypatch.setattr(module, "builtin_input_names", lambda: None)   # CoreAudio unreadable: the English names.
    monkeypatch.setattr(FakeAudio, "devices", ["AirPods", "MacBook Air Microphone"])
    assert recorder.start()
    assert FakeAudio.opens[-1]["input_device_index"] == 1


def test_closed_lid_does_not_prefer_the_switched_off_builtin_microphone(recorder, monkeypatch):
    monkeypatch.setattr(module, "lid_closed", lambda: True)
    assert recorder.start()
    assert FakeAudio.opens[-1]["input_device_index"] == 1
    assert recorder.automatic_device_name() == "AirPods"


def test_rearm_starts_a_fresh_recording_on_the_open_stream(recorder):
    assert recorder.start()
    stream = recorder._stream
    stream.callback(b"\x01\x00" * 512, 512, {}, 0)
    assert recorder.rearm()
    assert recorder._stream is stream and len(FakeAudio.opens) == 1
    assert recorder.capture_snapshot().nonzero_samples == 0  # Measured afresh, not carried over.
    stream.callback(b"\x02\x00" * 512, 512, {}, 0)
    assert recorder.stop() == b"\x02\x00" * 512
    assert recorder.rearm() is False


def test_wedged_close_reports_that_the_process_must_not_record_again(recorder):
    assert recorder.start()
    recorder._stream.callback(b"\x01\x00" * 512, 512, {}, 0)
    recorder.session_abandoned = True  # What a wedged Pa_StopStream leaves behind.
    assert recorder.cleanup() is False
    assert recorder.cleanup() is False


def test_reopen_after_an_abandoned_session_fails_with_the_reason(recorder):
    assert recorder.start()
    recorder.session_abandoned = True  # PortAudio's device list is frozen in this process.
    assert recorder.reopen() is False
    assert "could not be rebuilt" in str(recorder.last_error)


def test_clean_shutdown_reports_portaudio_released(recorder):
    assert recorder.start()
    assert recorder.cleanup() is True


def test_bluetooth_companions_pairs_each_headset_by_hardware_uid():
    blue = module._four_char_code("blue")
    blea = module._four_char_code("blea")
    bltn = module._four_char_code("bltn")
    ccwd = module._four_char_code("ccwd")
    devices = [
        (bltn, True, False, "MacBook Pro Microphone", "BuiltInMicrophoneDevice"),
        (bltn, False, True, "MacBook Pro Speakers", "BuiltInSpeakerDevice"),
        (ccwd, True, False, "iPhone Microphone", "77309C0A:input"),
        (blue, True, False, "Maxim's AirPods Pro", "F0-04-E1-BC-48-99:input"),
        (blue, False, True, "Maxim's AirPods Pro", "F0-04-E1-BC-48-99:output"),
        (blea, True, False, "Travel Buds Mic", "AA-BB-CC-DD-EE-FF:input"),
        (blea, False, True, "Travel Buds Audio", "AA-BB-CC-DD-EE-FF:output"),
        (blue, True, False, "Mic Only Headset", "11-22-33-44-55-66:input"),
    ]
    assert module.bluetooth_companions(devices) == {
        "Maxim's AirPods Pro": "Maxim's AirPods Pro",
        "Travel Buds Mic": "Travel Buds Audio",
    }


def test_bluetooth_input_keeps_silent_companion_output_open_across_capture_and_rearm(recorder, monkeypatch):
    catalog = [
        {"index": 0, "name": "MacBook Pro Microphone", "maxInputChannels": 1, "maxOutputChannels": 0},
        {"index": 1, "name": "AirPods", "maxInputChannels": 1, "maxOutputChannels": 0, "defaultSampleRate": 24000.0},
        {"index": 2, "name": "AirPods", "maxInputChannels": 0, "maxOutputChannels": 2, "defaultSampleRate": 24000.0},
    ]
    monkeypatch.setattr(FakeAudio, "get_device_count", lambda self: len(catalog))
    monkeypatch.setattr(FakeAudio, "get_device_info_by_index", lambda self, i: catalog[i])
    monkeypatch.setattr(module, "bluetooth_companion_outputs", lambda: {"AirPods": "AirPods"})

    recorder.device_name = "AirPods"
    assert recorder.start()
    assert len(FakeAudio.opens) == 2
    in_open, out_open = FakeAudio.opens
    assert in_open["input"] is True and in_open["input_device_index"] == 1
    assert out_open["output"] is True and out_open["output_device_index"] == 2 and out_open["rate"] == 24000

    companion = recorder._output_stream
    assert companion is not None and companion.active
    assert companion.callback(None, 512, {}, 0) == (bytes(1024), module.pyaudio.paContinue)

    assert recorder.rearm()
    assert recorder._output_stream is companion and companion.active
    assert companion.callback(None, 256, {}, 0) == (bytes(512), module.pyaudio.paContinue)

    recorder.stop()
    assert not companion.active and recorder._output_stream is None
    assert companion.callback(None, 256, {}, 0) == (bytes(512), module.pyaudio.paComplete)


def test_unavailable_bluetooth_companion_output_never_blocks_recording(recorder, monkeypatch):
    catalog = [
        {"index": 0, "name": "AirPods", "maxInputChannels": 1, "maxOutputChannels": 0},
        {"index": 1, "name": "AirPods", "maxInputChannels": 0, "maxOutputChannels": 2},
    ]
    monkeypatch.setattr(FakeAudio, "get_device_count", lambda self: len(catalog))
    monkeypatch.setattr(FakeAudio, "get_device_info_by_index", lambda self, i: catalog[i])
    monkeypatch.setattr(module, "bluetooth_companion_outputs", lambda: {"AirPods": "AirPods"})

    original_open = FakeAudio.open

    def fail_on_output(self, **kwargs):
        if kwargs.get("output"):
            raise OSError("Companion output busy")
        return original_open(self, **kwargs)

    monkeypatch.setattr(FakeAudio, "open", fail_on_output)
    recorder.device_name = "AirPods"
    assert recorder.start()
    assert recorder._output_stream is None
    recorder._stream.callback(b"\x03\x00" * 512, 512, {}, 0)
    assert recorder.stop() == b"\x03\x00" * 512
