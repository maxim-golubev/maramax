"""Speech recognition by ElevenLabs Scribe, through NanoGPT's API with the user's own key."""

from __future__ import annotations

import http.client
import io
import json
import os
import queue
import socket
import ssl
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path

import numpy as np
import soundfile

from .audio_format import SAMPLE_RATE, whole_samples
from .audio_format import seconds as pcm_seconds
from .logger_config import logger

# The API key's file in the app's data directory.
KEY_FILE = "nanogpt-api-key"
HOST = "api.nano-gpt.com"
ENDPOINT = "/api/v1/audio/transcriptions"
# The newest Scribe for recorded audio that NanoGPT lists (its catalogue:
# GET /api/v1/models?output_modalities=transcription). It answers in the same
# request; NanoGPT's older Scribe models hand back a job to poll instead.
MODEL = "elevenlabs/scribe-v3"
# The other recognizers are told English too (Parakeet v2 knows nothing else).
LANGUAGE = "en"
# NanoGPT refuses a request body over 4 MiB (HTTP 413). The rest of the form
# is a few hundred bytes, or a few kilobytes with every key term.
MAX_UPLOAD_BYTES = 3_900_000
# MP3 bitrates for the upload, best first: a recording gets the first that
# fits the request. Scribe returned the same words for test speech at each.
# Encoding costs about 1 ms per second of audio, where Opus costs 20 ms.
UPLOAD_KBPS = (64, 32, 16)
# A recording too long for one request goes in parts, each cut at the quietest
# moment within this span around an even split, so that no word is cut in two.
CUT_SEARCH_SECONDS = 30.0
_CUT_WINDOW_SECONDS = 0.25
# libsndfile takes a "compression level" from 0 to 1 and spreads it evenly
# over the bitrates MPEG-2 Layer III allows at 16 kHz, from the highest down
# to the lowest; tests/test_online_transcription.py measures what comes out.
_HIGHEST_KBPS, _LOWEST_KBPS = 160, 8
# What NanoGPT accepts as key terms for Scribe v3 (its catalogue again).
MAX_KEYTERMS = 100
KEYTERM_MAX_CHARACTERS = 49
KEYTERM_MAX_WORDS = 5
_KEYTERM_FORBIDDEN = frozenset("<>{}[]\\")
# Measured through NanoGPT in December 2026: about 0.4 s to connect, then
# 5-11 s for a few seconds of speech, 10-14 s for three minutes and 20 s for
# half an hour, whatever the upload's size. Past these the Mac's own models
# are the quicker answer: the longest request (32.5 minutes) gets three and a half minutes.
CONNECT_SECONDS = 4.0
ANSWER_SECONDS = 15.0
ANSWER_SECONDS_PER_AUDIO_SECOND = 0.1
# A connection opened ahead is used only while it is this fresh: one idle for
# longer may have been dropped along the way without the far end saying so.
PREPARED_SECONDS = 240.0
_POLL_SECONDS = 0.05


class OnlineUnavailable(Exception):
    """The service gave no transcript. The message says why, worded to follow "Transcribed on this Mac — "."""


class Interrupted(Exception):
    """The caller's cancel event was set before the service answered."""


def longest_seconds() -> float:
    """The longest recording that fits one request."""
    return MAX_UPLOAD_BYTES / (UPLOAD_KBPS[-1] * 125)


def upload_kbps(audio_seconds: float) -> int:
    """The best bitrate at which a recording this long fits one request (parts() cuts a longer one first)."""
    for kbps in UPLOAD_KBPS:
        if audio_seconds * kbps * 125 <= MAX_UPLOAD_BYTES:
            return kbps
    raise ValueError(f"{audio_seconds:.0f} s of audio fits no request: the longest is {longest_seconds():.0f} s")


def parts(pcm: bytes, longest: float) -> list[bytes]:
    """The capture in pieces of at most `longest` seconds each, in order. One
    that fits is one piece. A longer one is cut evenly into as few as leave
    each cut room to move to the quietest moment within CUT_SEARCH_SECONDS
    around it."""
    pcm = whole_samples(pcm)
    samples = np.frombuffer(pcm, dtype="<i2")
    if len(samples) <= int(longest * SAMPLE_RATE):
        return [pcm]
    search = int(CUT_SEARCH_SECONDS * SAMPLE_RATE)
    window = int(_CUT_WINDOW_SECONDS * SAMPLE_RATE)
    planned = int(longest * SAMPLE_RATE) - search  # A cut may move half the span either way.
    if 2 * planned < 3 * search:
        # Shorter parts than this and two cuts' spans could overlap.
        raise ValueError(f"Parts of {longest} s leave no room to look {CUT_SEARCH_SECONDS} s around for a quiet cut")
    count = -(-len(samples) // planned)
    cuts = [0]
    for number in range(1, count):
        start = number * len(samples) // count - search // 2
        span = samples[start:start + search].astype(np.float64)
        loudness = (span[:len(span) // window * window].reshape(-1, window) ** 2).mean(axis=1)
        cuts.append(start + int(loudness.argmin()) * window + window // 2)
    cuts.append(len(samples))
    return [samples[first:last].tobytes() for first, last in zip(cuts, cuts[1:])]


def joined(heard: list[str], speakers_labelled: bool) -> str:
    """One transcript from what was heard in each part, in order. Speaker
    numbers are each part's own, so a labelled transcript says where they
    start again."""
    paragraphs: list[str] = []
    for number, text in enumerate(heard, 1):
        if not text:
            continue  # A part with no speech.
        if speakers_labelled and paragraphs:
            paragraphs.append(f"[Part {number} of {len(heard)}: speaker numbers start again]")
        paragraphs.append(text)
    return "\n\n".join(paragraphs)


def answer_seconds(audio_seconds: float) -> float:
    """How long the service gets to answer for a recording this long."""
    return ANSWER_SECONDS + ANSWER_SECONDS_PER_AUDIO_SECOND * audio_seconds


def keyterms(vocabulary: list[str]) -> list[str]:
    """The words of `vocabulary` the service accepts as key terms, each once, as many as it takes."""
    accepted: dict[str, None] = {}
    for entry in vocabulary:
        term = " ".join(entry.split())
        if (term and len(term) <= KEYTERM_MAX_CHARACTERS and len(term.split(" ")) <= KEYTERM_MAX_WORDS
                and not _KEYTERM_FORBIDDEN.intersection(term)):
            accepted.setdefault(term)
    return list(accepted)[:MAX_KEYTERMS]


# What Settings says when a pasted string fails usable_key().
KEY_PROBLEM = "That is not an API key. Paste it as NanoGPT shows it, without spaces."


def usable_key(text: str) -> str | None:
    """`text` as the API key it holds, or None when it cannot be one (a key is sent as a header value)."""
    key = text.strip()
    return key if key and key.isascii() and key.isprintable() and " " not in key else None


def encoded(pcm: bytes, kbps: int) -> bytes:
    """The capture as an MP3 file of `kbps`."""
    pcm = whole_samples(pcm)
    level = (_HIGHEST_KBPS - kbps) / (_HIGHEST_KBPS - _LOWEST_KBPS)
    buffer = io.BytesIO()
    try:
        soundfile.write(buffer, np.frombuffer(pcm, dtype="<i2"), SAMPLE_RATE, format="MP3", subtype="MPEG_LAYER_III",
                        compression_level=level, bitrate_mode="CONSTANT")
    except soundfile.SoundFileError as exc:
        logger.error(f"Could not encode {pcm_seconds(pcm):.1f} s of audio as {kbps} kbps MP3: {exc}")
        raise OnlineUnavailable("the audio could not be encoded for NanoGPT") from exc
    return buffer.getvalue()


def form(fields: dict[str, str], audio: bytes) -> tuple[bytes, str]:
    """A multipart form of `fields` and the audio file: its bytes and its Content-Type."""
    boundary = uuid.uuid4().hex
    parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
             for name, value in fields.items()]
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="audio.mp3"\r\n'
                 f"Content-Type: audio/mpeg\r\n\r\n".encode() + audio + f"\r\n--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def transcript(status: int, body: bytes) -> str:
    """What the service heard, from its answer; OnlineUnavailable when the answer is a refusal."""
    try:
        answer = json.loads(body)
    except ValueError:
        answer = None
    if status == 200:
        text = answer.get("text") if isinstance(answer, dict) else None
        if not isinstance(text, str):
            # Not the answer itself: in another shape it may still hold what was said.
            holds = sorted(answer) if isinstance(answer, dict) else type(answer).__name__
            logger.error(f"NanoGPT answered 200 without a transcript: {len(body)} bytes holding {holds}")
            raise OnlineUnavailable("NanoGPT sent an answer that could not be read")
        return text.strip()
    error = answer.get("error") if isinstance(answer, dict) else None
    said = error.get("message") if isinstance(error, dict) else None
    logger.error(f"NanoGPT refused a transcription with HTTP {status}: {str(said)[:300] if said else body[:300]!r}")
    if status in (401, 403):
        raise OnlineUnavailable("NanoGPT did not accept the API key")
    if status == 402:
        raise OnlineUnavailable("the NanoGPT balance is used up")
    if status == 429:
        raise OnlineUnavailable("NanoGPT is taking no more requests for now")
    raise OnlineUnavailable(f"NanoGPT answered with an error ({status})")


def _open_connection(timeout: float) -> http.client.HTTPConnection:
    connection = http.client.HTTPSConnection(HOST, timeout=timeout, context=ssl.create_default_context())
    connection.connect()
    return connection


class OnlineTranscriber:
    """A recording is one request, or one after another for its parts when
    it is too long for one. The API key is a file of its own, readable by
    the user alone: it is a secret, and settings.json is not one."""

    def __init__(self, key_path: Path, version: str,
                 open_connection: Callable[[float], http.client.HTTPConnection] = _open_connection,
                 clock: Callable[[], float] = time.monotonic):
        self._key_path = key_path
        self._agent = f"Maramax/{version}"
        self._open_connection = open_connection
        self._clock = clock
        self._lock = threading.Lock()
        self._prepared: tuple[http.client.HTTPConnection, float] | None = None
        self._problem = ""
        self._key_generation = 0  # Bumped when the key changes or the transcriber closes.
        self._closed = False

    # -- The key --

    def has_key(self) -> bool:
        return self._key_path.is_file()

    def save_key(self, key: str) -> None:
        """Keep `key` (one usable_key() returned) for every later request."""
        self._key_path.parent.mkdir(parents=True, exist_ok=True)
        temp = self._key_path.with_name(self._key_path.name + ".tmp")
        temp.unlink(missing_ok=True)  # One left by a save that was cut short, whatever its permissions.
        try:
            # Created unreadable to anyone else, rather than made so afterwards;
            # O_EXCL so that it is this file and nothing put there meanwhile.
            with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="ascii") as file:
                file.write(key + "\n")
                file.flush()
                os.fsync(file.fileno())
            temp.replace(self._key_path)
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
        with self._lock:
            self._key_generation += 1
            self._problem = ""  # Whatever the key before this one was refused for.

    def remove_key(self) -> None:
        self._key_path.unlink(missing_ok=True)
        with self._lock:
            self._key_generation += 1
            self._problem = ""
            prepared, self._prepared = self._prepared, None
        if prepared is not None:
            prepared[0].close()

    def close(self) -> None:
        """Close any prepared connection and keep none opened afterwards."""
        with self._lock:
            self._closed = True
            self._key_generation += 1
            prepared, self._prepared = self._prepared, None
        if prepared is not None:
            prepared[0].close()

    def note_problem(self, reason: str) -> None:
        """Record a fallback reason found outside OnlineUnavailable, so Settings agrees with the status line."""
        with self._lock:
            if self.has_key():
                self._problem = reason

    def problem(self) -> str:
        """Why the last recording sent got no transcript from the service; "" when it did, or since the key changed."""
        with self._lock:
            return self._problem

    def _key(self) -> str:
        try:
            key = usable_key(self._key_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError) as exc:
            logger.error(f"The NanoGPT API key in {self._key_path} could not be read: {exc}")
            raise OnlineUnavailable("the saved NanoGPT API key could not be read") from exc
        if key is None:
            logger.error(f"{self._key_path} does not hold an API key")
            raise OnlineUnavailable("the saved NanoGPT API key could not be read")
        return key

    # -- The connection --

    def prepare(self) -> None:
        """Connect now, while the user is still speaking, so the recording
        does not wait for the handshake. Runs on a thread of the caller's."""
        with self._lock:
            if self._closed:
                return
            generation = self._key_generation
        try:
            connection = self._open_connection(CONNECT_SECONDS)
        except (OSError, http.client.HTTPException) as exc:
            # Not a failure yet: transcribe_pcm() connects for itself and says so if it cannot.
            logger.warning(f"Could not connect to {HOST} ahead of the recording: {exc}")
            return
        earlier: http.client.HTTPConnection | None = None
        with self._lock:
            if self._closed or self._key_generation != generation or not self.has_key():
                earlier = connection
            else:
                if self._prepared is not None:
                    earlier = self._prepared[0]
                self._prepared = (connection, self._clock())
        if earlier is not None:
            earlier.close()

    def _take_prepared(self) -> http.client.HTTPConnection | None:
        with self._lock:
            prepared, self._prepared = self._prepared, None
        if prepared is None:
            return None
        connection, opened = prepared
        if self._clock() - opened > PREPARED_SECONDS:
            connection.close()
            return None
        return connection

    # -- Recognition --

    def transcribe_pcm(self, pcm: bytes, vocabulary: list[str], label_speakers: bool,
                       cancelled: threading.Event) -> str:
        """What Scribe hears in the capture; "" for no speech. With
        `label_speakers`, each speaker's turn is a paragraph starting
        "Speaker 1:". Raises OnlineUnavailable when the service cannot be
        used for this recording (for any part of it: the transcript is whole
        or it is not Scribe's), and Interrupted once `cancelled` is set."""
        if cancelled.is_set():
            raise Interrupted()
        pcm = whole_samples(pcm)
        if not pcm:
            return ""  # A file with no audio in it: nothing to send.
        with self._lock:
            generation = self._key_generation
        try:
            text = self._heard_in_parts(pcm, vocabulary, label_speakers, cancelled)
        except OnlineUnavailable as exc:
            with self._lock:
                if self._key_generation == generation:
                    self._problem = str(exc)
            raise
        with self._lock:
            if self._key_generation == generation:
                self._problem = ""
        return text

    def _heard_in_parts(self, pcm: bytes, vocabulary: list[str], label_speakers: bool,
                        cancelled: threading.Event) -> str:
        key = self._key()
        fields = {"model": MODEL, "language": LANGUAGE, "tag_audio_events": "false"}
        if label_speakers:
            fields["diarize"] = "true"
        terms = keyterms(vocabulary)
        if terms:
            fields["keyterms"] = json.dumps(terms)
        pieces = parts(pcm, longest_seconds())
        logger.info(f"Sending {pcm_seconds(pcm):.1f} s of audio to Scribe in {len(pieces)} request(s), "
                    f"{len(terms)} key terms")
        heard: list[str] = []
        for number, piece in enumerate(pieces, 1):
            if cancelled.is_set():
                raise Interrupted()
            try:
                heard.append(self._heard(piece, fields, key, cancelled))
            except OnlineUnavailable:
                if number > 1:
                    logger.error(f"Part {number} of {len(pieces)} failed; the {number - 1} already answered "
                                 "(and charged) are dropped")
                raise
        return joined(heard, label_speakers)

    def _heard(self, pcm: bytes, fields: dict[str, str], key: str, cancelled: threading.Event) -> str:
        """What Scribe hears in a capture that fits one request."""
        audio_seconds = pcm_seconds(pcm)
        kbps = upload_kbps(audio_seconds)
        body, content_type = form(fields, encoded(pcm, kbps))
        headers = {"Authorization": f"Bearer {key}", "Content-Type": content_type, "User-Agent": self._agent}
        started = self._clock()
        status, answer = self._answer(body, headers, answer_seconds(audio_seconds), cancelled)
        text = transcript(status, answer)
        logger.info(f"Scribe answered in {self._clock() - started:.1f} s for {audio_seconds:.1f} s of audio "
                    f"({len(body) // 1024} KB at {kbps} kbps)")
        return text

    def _answer(self, body: bytes, headers: dict[str, str], allowed: float,
                cancelled: threading.Event) -> tuple[int, bytes]:
        """The service's status and answer to one request. The exchange runs
        on a thread of its own, because a socket that is waiting can be
        neither cancelled nor held to a deadline for the whole exchange."""
        if cancelled.is_set():
            raise Interrupted()  # While the upload was being encoded: nothing is sent.
        outcome: queue.Queue[tuple[int, bytes] | Exception] = queue.Queue()
        connections: list[http.client.HTTPConnection] = []
        given_up = threading.Event()

        def exchange() -> None:
            try:
                outcome.put(self._exchange(body, headers, allowed, connections, given_up))
            except Exception as exc:  # Handed to the waiting thread, which reports it.
                outcome.put(exc)

        threading.Thread(target=exchange, daemon=True, name="online-transcription").start()
        deadline = self._clock() + allowed
        while True:
            try:
                result = outcome.get(timeout=_POLL_SECONDS)
            except queue.Empty:
                if not cancelled.is_set() and self._clock() < deadline:
                    continue
                # In this order: a connection the exchange has yet to list
                # finds `given_up` set before it sends, and one already
                # listed is shut down here.
                given_up.set()
                for connection in list(connections):
                    _abandon(connection)
                if cancelled.is_set():
                    raise Interrupted() from None
                logger.error(f"NanoGPT did not answer within {allowed:.0f} s")
                raise OnlineUnavailable("NanoGPT did not answer in time") from None
            if isinstance(result, TimeoutError):
                # The socket's own timeout, which is the same allowance, got there first.
                logger.error(f"NanoGPT did not answer within {allowed:.0f} s")
                raise OnlineUnavailable("NanoGPT did not answer in time") from result
            if isinstance(result, Exception):
                logger.error(f"The request to {HOST} failed: {type(result).__name__}: {result}")
                raise OnlineUnavailable("NanoGPT could not be reached") from result
            return result

    def _exchange(self, body: bytes, headers: dict[str, str], allowed: float,
                  connections: list[http.client.HTTPConnection], given_up: threading.Event) -> tuple[int, bytes]:
        """One request, sent once: after it has gone out, no failure says
        whether the service received it, and a second one could be a second
        charge. So a connection opened ahead is used only if the far end
        still holds it open, which is asked before anything is sent."""
        connection = self._take_prepared()
        if connection is not None and not _held_open(connection):
            logger.info("The connection opened ahead had been closed; connecting again")
            connection.close()
            connection = None
        if connection is None:
            try:
                connection = self._open_connection(CONNECT_SECONDS)
            except TimeoutError as exc:
                # Not the answer's deadline: nothing was sent.
                raise ConnectionError(f"no connection to {HOST} within {CONNECT_SECONDS:.0f} s") from exc
        connections.append(connection)
        if given_up.is_set():
            # Cancelled, or out of time, while this was connecting.
            connection.close()
            raise ConnectionError("given up before the request was sent")
        return _post(connection, body, headers, allowed)


def _held_open(connection: http.client.HTTPConnection) -> bool:
    """Whether the far end still holds an idle connection open. Asked by
    reading without waiting: an open one has nothing to read (a server says
    nothing before a request), a closed one has its end to read."""
    sock = connection.sock
    if sock is None:
        return False
    sock.settimeout(0)  # _post() sets the timeout it needs.
    try:
        sock.recv(1)
    except (BlockingIOError, ssl.SSLWantReadError):
        return True
    except OSError as exc:
        logger.info(f"The connection opened ahead is broken: {type(exc).__name__}: {exc}")
        return False
    return False  # Its end, or bytes nobody asked for.


def _post(connection: http.client.HTTPConnection, body: bytes, headers: dict[str, str],
          allowed: float) -> tuple[int, bytes]:
    try:
        connection.timeout = allowed  # For a connection that has yet to connect...
        if connection.sock is not None:
            connection.sock.settimeout(allowed)  # ...and for one that has.
        connection.request("POST", ENDPOINT, body=body, headers=headers)
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def _abandon(connection: http.client.HTTPConnection) -> None:
    """End an exchange nobody waits for any more: shutting the socket down
    wakes the thread blocked on it, which closing alone does not. Calls
    socket.socket.shutdown directly: SSLSocket.shutdown sets _sslobj = None
    first, which from another thread can race with sendall()."""
    sock = connection.sock
    if sock is not None:
        try:
            if isinstance(sock, socket.socket):
                socket.socket.shutdown(sock, socket.SHUT_RDWR)
            else:
                sock.shutdown(socket.SHUT_RDWR)
        except OSError as exc:
            # Already closed by the exchange itself, which is the aim.
            logger.debug(f"An abandoned connection was already closed: {exc}")
