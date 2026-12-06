"""In-process PyAudio capture with bounded PortAudio teardown; runs inside the audio helper."""

from __future__ import annotations

import ctypes
import threading
import time
from typing import Any

import pyaudio

from .audio_format import CHANNELS, SAMPLE_RATE
from .capture import CaptureMeter, CaptureSnapshot
from .logger_config import logger

FRAMES_PER_BUFFER = 512


def lid_closed() -> bool:
    """True while a laptop lid is shut. Apple silicon disconnects the built-in
    microphone in hardware then, so it enumerates but only delivers silence."""
    try:
        iokit = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/IOKit.framework/IOKit")
        cf = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        iokit.IOServiceMatching.restype = ctypes.c_void_p
        iokit.IOServiceMatching.argtypes = [ctypes.c_char_p]
        iokit.IOServiceGetMatchingService.restype = ctypes.c_uint32
        iokit.IOServiceGetMatchingService.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        iokit.IORegistryEntryCreateCFProperty.restype = ctypes.c_void_p
        iokit.IORegistryEntryCreateCFProperty.argtypes = [
            ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
        ]
        iokit.IOObjectRelease.argtypes = [ctypes.c_uint32]
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFGetTypeID.restype = ctypes.c_ulong
        cf.CFGetTypeID.argtypes = [ctypes.c_void_p]
        cf.CFBooleanGetTypeID.restype = ctypes.c_ulong
        cf.CFBooleanGetValue.restype = ctypes.c_bool
        cf.CFBooleanGetValue.argtypes = [ctypes.c_void_p]
        cf.CFRelease.argtypes = [ctypes.c_void_p]

        # IOServiceGetMatchingService consumes the matching dictionary.
        service = iokit.IOServiceGetMatchingService(0, iokit.IOServiceMatching(b"IOPMrootDomain"))
        if not service:
            return False
        key = cf.CFStringCreateWithCString(None, b"AppleClamshellState", 0x08000100)  # UTF-8
        try:
            value = iokit.IORegistryEntryCreateCFProperty(service, key, None, 0)
        finally:
            cf.CFRelease(key)
            iokit.IOObjectRelease(service)
        if not value:
            return False  # Desktops have no clamshell state.
        try:
            return cf.CFGetTypeID(value) == cf.CFBooleanGetTypeID() and bool(cf.CFBooleanGetValue(value))
        finally:
            cf.CFRelease(value)
    except Exception as exc:
        # An unreadable lid state is treated as open: the preference for the
        # built-in microphone then behaves as it did before lids were checked.
        logger.debug(f"Lid state unavailable: {exc}")
        return False


def _english_builtin(name: str) -> bool:
    """Whether `name` is the Mac's own microphone as an English macOS names it."""
    lowered = name.lower()
    return (("macbook" in lowered or "imac" in lowered) and "microphone" in lowered) or lowered == "built-in microphone"


class _PropertyAddress(ctypes.Structure):
    """CoreAudio's AudioObjectPropertyAddress."""
    _fields_ = [("selector", ctypes.c_uint32), ("scope", ctypes.c_uint32), ("element", ctypes.c_uint32)]


def _four_char_code(value: str) -> int:
    return int.from_bytes(value.encode("ascii"), "big")


def _address(selector: str, scope: str = "glob") -> _PropertyAddress:
    """A property of an audio object's main element."""
    return _PropertyAddress(_four_char_code(selector), _four_char_code(scope), 0)


def _core_audio() -> Any:
    """CoreAudio's property functions, with their C signatures declared."""
    core_audio = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreAudio.framework/CoreAudio")
    address = ctypes.POINTER(_PropertyAddress)
    size = ctypes.POINTER(ctypes.c_uint32)
    core_audio.AudioObjectHasProperty.restype = ctypes.c_bool
    core_audio.AudioObjectHasProperty.argtypes = [ctypes.c_uint32, address]
    core_audio.AudioObjectGetPropertyDataSize.restype = ctypes.c_int32
    core_audio.AudioObjectGetPropertyDataSize.argtypes = [ctypes.c_uint32, address, ctypes.c_uint32, ctypes.c_void_p,
                                                          size]
    core_audio.AudioObjectGetPropertyData.restype = ctypes.c_int32
    core_audio.AudioObjectGetPropertyData.argtypes = [ctypes.c_uint32, address, ctypes.c_uint32, ctypes.c_void_p,
                                                      size, ctypes.c_void_p]
    core_audio.AudioObjectSetPropertyData.restype = ctypes.c_int32
    core_audio.AudioObjectSetPropertyData.argtypes = [ctypes.c_uint32, address, ctypes.c_uint32, ctypes.c_void_p,
                                                      ctypes.c_uint32, ctypes.c_void_p]
    return core_audio


def _audio_device_ids(core_audio: Any) -> list[int]:
    """Every audio device CoreAudio lists now (kAudioHardwarePropertyDevices
    of kAudioObjectSystemObject, 1)."""
    size = ctypes.c_uint32(0)
    status = core_audio.AudioObjectGetPropertyDataSize(1, ctypes.byref(_address("dev#")), 0, None, ctypes.byref(size))
    devices = (ctypes.c_uint32 * (size.value // 4))()
    if status != 0 or core_audio.AudioObjectGetPropertyData(
            1, ctypes.byref(_address("dev#")), 0, None, ctypes.byref(size), devices) != 0:
        raise OSError(f"the device list could not be read ({status})")
    return list(devices)


def default_input_device() -> int | None:
    """CoreAudio's identifier of the system default input as it is now, or
    None when it cannot be read. PortAudio cannot tell: it fixes its device
    list, default included, when it initializes."""
    try:
        # kAudioHardwarePropertyDefaultInputDevice of kAudioObjectSystemObject.
        device = ctypes.c_uint32(0)
        size = ctypes.c_uint32(ctypes.sizeof(device))
        status = _core_audio().AudioObjectGetPropertyData(
            1, ctypes.byref(_address("dIn ")), 0, None, ctypes.byref(size), ctypes.byref(device))
        if status != 0:
            raise OSError(f"AudioObjectGetPropertyData returned {status}")
        return device.value
    except Exception as exc:
        # Unknown compares equal to unknown, so a kept-warm stream is then
        # reused as it was before the default was checked.
        logger.warning(f"Default input device unavailable: {exc}")
        return None


_BLUETOOTH_TRANSPORTS = {_four_char_code("blue"), _four_char_code("blea")}


def _device_string(core_audio: Any, cf: Any, device: int, selector: str) -> str | None:
    """Read a CFString property that CoreAudio hands over to the caller."""
    value = ctypes.c_void_p()
    size = ctypes.c_uint32(ctypes.sizeof(value))
    status = core_audio.AudioObjectGetPropertyData(
        device, ctypes.byref(_address(selector)), 0, None, ctypes.byref(size), ctypes.byref(value))
    if status != 0 or not value.value:
        raise OSError(f"AudioObjectGetPropertyData({selector!r}) returned {status}")
    try:
        text = ctypes.create_string_buffer(1024)
        return text.value.decode("utf-8") if cf.CFStringGetCString(value, text, len(text), 0x08000100) else None
    finally:
        cf.CFRelease(value)


def bluetooth_companions(devices: list[tuple[int, bool, bool, str, str]]) -> dict[str, str]:
    """Pair each Bluetooth input's name with its own headset's output name.

    macOS exposes a Bluetooth headset as two CoreAudio devices sharing a
    hardware UID prefix (`<address>:input` and `<address>:output`).
    """
    inputs: dict[str, str] = {}
    outputs: dict[str, str] = {}
    for transport, has_input, has_output, name, uid in devices:
        if transport not in _BLUETOOTH_TRANSPORTS or not name or not uid:
            continue
        if has_input:
            inputs[uid.removesuffix(":input")] = name
        if has_output:
            outputs[uid.removesuffix(":output")] = name
    return {input_name: outputs[key] for key, input_name in inputs.items() if key in outputs}


def builtin_input_names() -> set[str] | None:
    """The names of the Mac's own microphones as CoreAudio lists them (its
    transport type is built-in), in whatever language macOS is set to; None
    when CoreAudio cannot be read."""
    try:
        core_audio = _core_audio()
        cf = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        cf.CFStringGetCString.restype = ctypes.c_bool
        cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
        cf.CFRelease.argtypes = [ctypes.c_void_p]

        names = set()
        for device in _audio_device_ids(core_audio):
            transport = ctypes.c_uint32(0)
            streams = ctypes.c_uint32(0)     # kAudioDevicePropertyStreams, input scope: bytes of stream ids
            size = ctypes.c_uint32(ctypes.sizeof(transport))
            try:
                status = core_audio.AudioObjectGetPropertyData(
                    device, ctypes.byref(_address("tran")), 0, None, ctypes.byref(size), ctypes.byref(transport))
                if status != 0:
                    raise OSError(f"AudioObjectGetPropertyData('tran') returned {status}")
                core_audio.AudioObjectGetPropertyDataSize(
                    device, ctypes.byref(_address("stm#", "inpt")), 0, None, ctypes.byref(streams))
                if transport.value != _four_char_code("bltn") or not streams.value:
                    continue
                name = _device_string(core_audio, cf, device, "lnam")
            except OSError as exc:
                logger.debug(f"Skipped audio device {device}: {exc}")  # Gone meanwhile, or not a device at all.
                continue
            if name is not None:
                names.add(name)
        return names
    except Exception as exc:
        # The English names are looked for instead (_find_builtin_index).
        logger.warning(f"Built-in microphones unavailable from CoreAudio: {exc}")
        return None


def bluetooth_companion_outputs() -> dict[str, str]:
    """For each Bluetooth input device, the name of its headset's output device."""
    try:
        core_audio = _core_audio()
        cf = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        cf.CFStringGetCString.restype = ctypes.c_bool
        cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
        cf.CFRelease.argtypes = [ctypes.c_void_p]

        devices: list[tuple[int, bool, bool, str, str]] = []
        for device in _audio_device_ids(core_audio):
            transport = ctypes.c_uint32(0)
            in_streams = ctypes.c_uint32(0)
            out_streams = ctypes.c_uint32(0)
            size = ctypes.c_uint32(ctypes.sizeof(transport))
            try:
                status = core_audio.AudioObjectGetPropertyData(
                    device, ctypes.byref(_address("tran")), 0, None, ctypes.byref(size), ctypes.byref(transport))
                if status != 0:
                    raise OSError(f"AudioObjectGetPropertyData('tran') returned {status}")
                if transport.value not in _BLUETOOTH_TRANSPORTS:
                    continue
                core_audio.AudioObjectGetPropertyDataSize(
                    device, ctypes.byref(_address("stm#", "inpt")), 0, None, ctypes.byref(in_streams))
                core_audio.AudioObjectGetPropertyDataSize(
                    device, ctypes.byref(_address("stm#", "outp")), 0, None, ctypes.byref(out_streams))
                name = _device_string(core_audio, cf, device, "lnam")
                uid = _device_string(core_audio, cf, device, "uid ")
            except OSError as exc:
                logger.debug(f"Skipped audio device {device}: {exc}")
                continue
            if name is not None and uid is not None:
                devices.append((transport.value, bool(in_streams.value), bool(out_streams.value), name, uid))
        return bluetooth_companions(devices)
    except Exception as exc:
        # Never lose audio: without the companion output stream, capture still
        # works whenever CoreAudio feeds the Bluetooth downlink on its own.
        logger.warning(f"Bluetooth companion outputs unavailable from CoreAudio: {exc}")
        return {}


def bypass_device_noise_suppression() -> None:
    """Asks CoreAudio to give this process every input without the processing
    macOS adds on its own: for AirPods, the hosted "airpods noise suppression"
    DSP, which cuts quiet speech to near-silence. The request is per process,
    so it is made before each open; devices that connected since the last open
    are covered too."""
    try:
        core_audio = _core_audio()
        cf = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        # Input scope: the offloads a device offers ('dsOa', a dictionary keyed
        # by offload name) and the ones this process skips ('dsOb', same shape).
        available = _address("dsOa", "inpt")
        bypassed = _address("dsOb", "inpt")
        for device in _audio_device_ids(core_audio):
            if not (core_audio.AudioObjectHasProperty(device, ctypes.byref(available))
                    and core_audio.AudioObjectHasProperty(device, ctypes.byref(bypassed))):
                continue
            offloads = ctypes.c_void_p()  # A CFDictionary this call hands over.
            size = ctypes.c_uint32(ctypes.sizeof(offloads))
            status = core_audio.AudioObjectGetPropertyData(
                device, ctypes.byref(available), 0, None, ctypes.byref(size), ctypes.byref(offloads))
            if status != 0 or not offloads.value:
                logger.warning(f"Audio device {device} did not list its offloads ({status})")
                continue
            try:
                status = core_audio.AudioObjectSetPropertyData(
                    device, ctypes.byref(bypassed), 0, None, ctypes.sizeof(offloads), ctypes.byref(offloads))
                if status != 0:
                    logger.warning(f"Audio device {device} refused the noise suppression bypass ({status})")
            finally:
                cf.CFRelease(offloads)
    except Exception as exc:
        # Never lose audio: without the bypass the recording still works, only
        # with macOS's own noise suppression on the AirPods.
        logger.warning(f"Noise suppression bypass unavailable: {exc}")


class AudioRecorder:
    def __init__(self, device_name: str | None = None, prefer_builtin: bool = True):
        # None records from Automatic; a name is resolved strictly.
        self.device_name = device_name
        self.prefer_builtin = prefer_builtin
        # Even PortAudio initialization can block during a route change.
        # Defer it to the first background enumeration or capture request.
        self.audio: Any = None
        self.frames: list[bytes] = []
        self.recording = False
        self.last_error: Exception | None = None
        # Incremented per start() and reopen(); a stream whose generation
        # is stale can no longer write into the recording.
        self.start_generation = 0
        self._recording_thread: threading.Thread | None = None
        self._stream: Any = None
        self._output_stream: Any = None
        self._state_lock = threading.Lock()
        self._stream_lock = threading.Lock()
        # Serializes use of the PyAudio instance (open/enumerate/reinit) so a
        # background device refresh can't tear it down mid-open.
        self._audio_lock = threading.Lock()
        self._cleaned_up = False
        self._released_cleanly = False
        self.meter = CaptureMeter()
        # A wedged close leaked a PortAudio session: this process's device
        # list is frozen from then on (see cleanup()).
        self.session_abandoned = False

    def _reinit_audio(self) -> None:
        # Callers must hold _audio_lock. Close any live stream first:
        # Pa_Terminate() frees open streams behind the back of whoever
        # later calls close() on them (malloc abort / double free).
        if not self._close_stream(timeout=2.0):
            # A wedged Pa_StopStream (Bluetooth route change) still holds the
            # stream lock. Terminating PortAudio now would free that stream
            # under the stuck call and abort the process — abandon the old
            # session instead (leaks a handle, but stays alive and usable).
            self._abandon_stream_session()
            return
        try:
            if self.audio is not None:
                self.audio.terminate()
        except Exception as exc:
            # Nothing to recover: the replacement instance below is what matters.
            logger.warning(f"PortAudio did not terminate cleanly: {exc}")
        self.audio = pyaudio.PyAudio()

    def list_input_devices(self) -> list[str] | None:
        """The input devices' names in PortAudio's order, or None when the
        audio session is busy (callers should keep their current list rather
        than show an empty one)."""
        if not self._audio_lock.acquire(timeout=3.0):
            logger.warning("Audio session busy; skipping device enumeration")
            return None
        try:
            if not self.is_recording():
                self._reinit_audio()

            names: list[str] = []
            for i in range(self.audio.get_device_count()):
                try:
                    info = self.audio.get_device_info_by_index(i)
                except (IOError, OSError):
                    continue  # A device that vanished mid-enumeration.
                if info.get("maxInputChannels", 0) > 0:
                    names.append(str(info["name"]))
            return names
        finally:
            self._audio_lock.release()

    def _resolve_device_index(self) -> int | None:
        if self.device_name is None:
            return self._find_builtin_index() if self.prefer_builtin else None
        for i in range(self.audio.get_device_count()):
            try:
                info = self.audio.get_device_info_by_index(i)
            except (IOError, OSError):
                continue
            if info["name"] == self.device_name and info.get("maxInputChannels", 0) > 0:
                return i
        # A locked device disappearing must not silently choose another mic.
        raise OSError(f"Selected microphone disconnected: {self.device_name}")

    def capture_snapshot(self) -> CaptureSnapshot:
        return self.meter.snapshot()

    def automatic_device_name(self) -> str | None:
        """The input Automatic mode would open right now, for display."""
        if not self._audio_lock.acquire(timeout=3.0):
            return None
        try:
            if self.audio is None:
                return None
            index = self._find_builtin_index() if self.prefer_builtin else None
            if index is None:
                index = int(self.audio.get_default_input_device_info()["index"])
            return str(self.audio.get_device_info_by_index(index)["name"])
        except (IOError, OSError, KeyError, ValueError):
            return None  # No usable input right now; the picker shows plain "Automatic".
        finally:
            self._audio_lock.release()

    def _find_builtin_index(self) -> int | None:
        """Prefer the Mac’s input without changing the system's output or
        opening a Bluetooth headset microphone unless explicitly selected."""
        if lid_closed():
            # The built-in microphone is cut off in hardware; preferring it
            # would record silence. Fall through to the system default.
            return None
        builtin = builtin_input_names()
        for i in range(self.audio.get_device_count()):
            try:
                info = self.audio.get_device_info_by_index(i)
            except (IOError, OSError):
                continue
            name = str(info.get("name", ""))
            if info.get("maxInputChannels", 0) > 0 and (name in builtin if builtin is not None else _english_builtin(name)):
                return i
        return None

    def start(self) -> bool:
        with self._state_lock:
            if self._cleaned_up or self.recording:
                return False

            self.frames = []
            self.recording = True
            self.last_error = None
            self.start_generation += 1

        self.meter = CaptureMeter()

        # Rebuild the audio session at each start (~40 ms): PortAudio
        # snapshots the device list at init, so a reused session silently
        # records from a stale default device after AirPods reconnect.
        # The lock acquire is bounded; native calls themselves may still
        # wedge, which is why this runs in a process the app can replace.
        if not self._audio_lock.acquire(timeout=5.0):
            exc: Exception = TimeoutError("audio session busy")
            logger.error("Microphone start failed: audio session lock timeout")
            with self._state_lock:
                self.recording = False
                self.last_error = exc
            return False
        try:
            self._reinit_audio()
            self._open_stream()
        except Exception as exc:
            logger.error(f"Microphone start failed: {exc}")
            with self._state_lock:
                self.recording = False
                self.last_error = exc
            self._close_stream(timeout=2.0)
            return False
        finally:
            self._audio_lock.release()

        self.meter.mark_open()
        self._start_record_loop()
        return True

    def _start_record_loop(self) -> None:
        thread = threading.Thread(
            target=self._record_loop,
            args=(self._stream, self._output_stream, self.start_generation),
            daemon=True,
        )
        with self._state_lock:
            self._recording_thread = thread
        thread.start()

    def reopen(self) -> bool:
        """Continue the current recording on whichever input is available
        now (the device vanished or stopped delivering). Captured audio and
        measurements carry over; an explicitly selected microphone that is
        gone still fails rather than silently switching."""
        with self._state_lock:
            if self._cleaned_up or not self.recording:
                return False
            previous = self._recording_thread
            self._recording_thread = None
            # Retires the old callback and record loop; they keep only
            # their own stream reference.
            self.start_generation += 1
        if previous is not None:
            previous.join(timeout=2.0)

        if not self._audio_lock.acquire(timeout=5.0):
            logger.error("Microphone could not be reopened: audio session lock timeout")
            with self._state_lock:
                self.last_error = TimeoutError("audio session busy")
            return False
        try:
            self._reinit_audio()
            if self.session_abandoned:
                # The old session could not be shut down, so PortAudio kept
                # its device list: it still names the device that vanished.
                raise OSError("the audio session could not be rebuilt after the device stopped responding")
            self._open_stream()
        except Exception as exc:
            logger.error(f"Microphone could not be reopened: {exc}")
            with self._state_lock:
                self.last_error = exc
            self._close_stream(timeout=2.0)
            return False
        finally:
            self._audio_lock.release()

        self._start_record_loop()
        return True

    def rearm(self) -> bool:
        """Begin a new recording on a stream that was kept open. The buffer
        is emptied and the meter restarted in place, because the live
        callback holds both objects."""
        with self._state_lock:
            if self._cleaned_up or not self.recording or self._stream is None:
                return False
            self.last_error = None
        del self.frames[:]
        self.meter.restart()
        return True

    def stream_active(self) -> bool:
        stream = self._stream
        try:
            return stream is not None and bool(stream.is_active())
        except Exception:
            return False  # A stream that cannot answer is not usable.

    def stop(self) -> bytes:
        with self._state_lock:
            if not self.recording:
                return b""
            self.recording = False
            thread = self._recording_thread
            self._recording_thread = None

        if thread is not None:
            thread.join(timeout=5.0)
            if thread.is_alive():
                # The recording thread is stuck inside PortAudio. Force a
                # close on a sacrificial thread: PortAudio calls cannot be
                # interrupted, so even the forced close may wedge, and it
                # must not take this caller down with it. The captured
                # frames are safe in memory regardless.
                logger.warning("Recording thread did not stop in time, forcing stream close")
                closed: list[bool] = []
                closer = threading.Thread(
                    target=lambda: closed.append(self._close_stream(timeout=2.0)),
                    daemon=True,
                )
                closer.start()
                closer.join(timeout=6.0)
                if not closed or not closed[0]:
                    logger.error("Audio stream wedged; abandoning audio session")
                    self._abandon_stream_session()

        audio_data = b"".join(self.frames)
        self.frames = []
        return audio_data

    def is_recording(self) -> bool:
        with self._state_lock:
            return self.recording

    def cleanup(self) -> bool:
        """Release the device. False when PortAudio could not be shut down
        completely: it then stays initialized in this process with its
        device list frozen, so the process must not record again."""
        with self._state_lock:
            if self._cleaned_up:
                return self._released_cleanly
            self._cleaned_up = True

        if self.is_recording():
            self.stop()

        # Bounded everywhere: quitting must never hang on a wedged stream.
        # If the close failed, a stream is still open (possibly mid-wedge) —
        # terminating would free it under the stuck call and abort the
        # process; leaking at exit is the safe choice.
        if self._close_stream(timeout=2.0) and self._audio_lock.acquire(timeout=3.0):
            try:
                if self.audio is not None:
                    self.audio.terminate()
                self._released_cleanly = not self.session_abandoned
            except Exception as exc:
                logger.warning(f"PortAudio did not terminate cleanly: {exc}")
            finally:
                self._audio_lock.release()
        return self._released_cleanly

    def _abandon_stream_session(self) -> None:
        """A wedged holder owns the current stream lock and may never
        release it. Give future streams a fresh lock, drop the zombie
        stream reference (retrying its close would wedge the caller too),
        and retire the whole PyAudio session WITHOUT terminating it —
        Pa_Terminate would free the wedged stream under the stuck call and
        abort the process. The old session leaks; the replacement works.
        The zombie thread keeps the old lock and only ever touches its own
        local stream reference."""
        logger.warning("Abandoning wedged audio session")
        self.session_abandoned = True
        self._stream_lock = threading.Lock()
        with self._stream_lock:
            self._stream = None
            self._output_stream = None
        self.audio = pyaudio.PyAudio()

    def _find_output_device(self, name: str) -> tuple[int, int] | None:
        """PortAudio's (device index, sample rate) for a named output, if present."""
        for i in range(self.audio.get_device_count()):
            try:
                device = self.audio.get_device_info_by_index(i)
            except (IOError, OSError):
                continue
            if device.get("name") == name and device.get("maxOutputChannels", 0) > 0:
                rate = device.get("defaultSampleRate")
                return i, (int(rate) if isinstance(rate, (int, float)) and rate > 0 else SAMPLE_RATE)
        return None

    def _open_stream(self) -> None:
        device_index = self._resolve_device_index()
        if device_index is None:
            device_index = int(self.audio.get_default_input_device_info()["index"])
        device_info = self.audio.get_device_info_by_index(device_index)
        input_name = str(device_info["name"])
        self.meter.device_name = input_name
        companion_name = bluetooth_companion_outputs().get(input_name)
        companion = self._find_output_device(companion_name) if companion_name is not None else None

        # Captured, not read from self: if this stream is ever abandoned
        # (wedged close) and later comes back to life, its callback must not
        # write into a newer recording's buffers or vouch for its mic.
        generation = self.start_generation
        frames = self.frames
        meter = self.meter

        def callback(in_data, frame_count, time_info, status_flags):
            del frame_count, time_info

            if self.start_generation == generation and self.is_recording():
                frames.append(in_data)
                meter.feed(in_data, overflow=bool(status_flags & pyaudio.paInputOverflow))
                return (None, pyaudio.paContinue)

            return (None, pyaudio.paComplete)

        def silence(in_data, frame_count, time_info, status_flags):
            del in_data, time_info, status_flags
            flag = (pyaudio.paContinue if self.start_generation == generation and self.is_recording()
                    else pyaudio.paComplete)
            return (bytes(frame_count * CHANNELS * 2), flag)

        bypass_device_noise_suppression()
        with self._stream_lock:
            # PyAudio starts an input stream on open. Avoid a second start
            # during Bluetooth route negotiation.
            self._stream = self.audio.open(
                format=pyaudio.paInt16,
                channels=CHANNELS,
                rate=SAMPLE_RATE,
                input=True,
                frames_per_buffer=FRAMES_PER_BUFFER,
                stream_callback=callback,
                input_device_index=device_index,
            )
            self._output_stream = None
            if companion is not None:
                output_index, output_rate = companion
                try:
                    # AirPods on macOS 27 drop their HFP voice link ~3 s after
                    # connect if CoreAudio sends zero downlink packets (which
                    # happens when A2DP teardown races HFP startup). Keeping a
                    # silent output stream open forces CoreAudio to feed the
                    # Bluetooth downlink for the whole capture.
                    self._output_stream = self.audio.open(
                        format=pyaudio.paInt16,
                        channels=CHANNELS,
                        rate=output_rate,
                        output=True,
                        frames_per_buffer=FRAMES_PER_BUFFER,
                        stream_callback=silence,
                        output_device_index=output_index,
                    )
                except Exception as exc:
                    # Never lose audio: the input stream is already open, and on
                    # most opens CoreAudio feeds the Bluetooth downlink itself.
                    logger.warning(f"Bluetooth companion output {companion_name} unavailable: {exc}")

    def _record_loop(self, stream, output_stream, generation: int) -> None:
        # These references are captured BEFORE the thread is started. A loop
        # delayed by scheduling/driver locks cannot adopt a newer recording.
        if stream is None:
            return
        try:
            while stream.is_active():
                if generation != self.start_generation or not self.is_recording():
                    break
                time.sleep(0.01)
        except Exception as exc:
            logger.error(f"Microphone stream error: {exc}")
            with self._state_lock:
                if generation == self.start_generation:
                    self.last_error = exc
        finally:
            self._close_stream(expected=(stream, output_stream))

    def _close_stream(self, timeout: float | None = None,
                      expected: tuple[Any, Any] | None = None) -> bool:
        # stop+close stay inside the lock: if another thread terminates the
        # audio session while we're between the two calls, PortAudio frees
        # the stream under us and close() aborts the process.
        # A wedged Pa_StopStream can hold this lock indefinitely — callers
        # that must not block pass a timeout (bounds the acquire only; the
        # Pa calls themselves cannot be interrupted) and abandon the stream
        # when it can't be acquired.
        # `expected` (the record loop's own streams) prevents a slow closer
        # from tearing down a *newer* recording's stream: on mismatch it
        # closes only its own handles.
        lock = self._stream_lock
        if timeout is None:
            lock.acquire()
        elif not lock.acquire(timeout=timeout):
            return False
        try:
            if expected is not None and self._stream is not expected[0]:
                # Our stream was already replaced or abandoned; its session
                # is never terminated, so closing the local handles is safe.
                stream, output_stream = expected
            else:
                stream, output_stream = self._stream, self._output_stream
                self._stream = None
                self._output_stream = None

            # Close companion output before input (reverse of open order) so
            # Bluetooth tears down HFP once rather than switching output back
            # to A2DP while input is still open.
            for active in (output_stream, stream):
                if active is None:
                    continue
                # A stream whose device vanished raises from both calls; either
                # way it is no longer ours to use, which is all that is wanted.
                try:
                    active.stop_stream()
                except Exception as exc:
                    logger.debug(f"stop_stream on a dying stream: {exc}")

                try:
                    active.close()
                except Exception as exc:
                    logger.debug(f"close on a dying stream: {exc}")
            return True
        finally:
            lock.release()
