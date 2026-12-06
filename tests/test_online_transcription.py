"""The online recognizer against a stand-in for NanoGPT on this machine: nothing leaves it, and no key is real."""

import email
import http.client
import http.server
import json
import select
import socket
import stat
import threading
import time

import numpy as np
import pytest

from parakeet_dictation import online_transcription as online
from parakeet_dictation.audio_format import BYTES_PER_SECOND

SPEECH = np.random.default_rng(7).integers(-3000, 3000, 16000 * 2, dtype="<i2").tobytes()   # Two seconds of noise.


class Service:
    """A local HTTP server that records each request and answers as `answers` says, in order.
    An answer is (status, body), or a callable given the request handler."""

    def __init__(self):
        self.requests = []
        self.answers = []
        self.connections = 0
        self.sockets = []
        service = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self):
                service.connections += 1
                service.sockets.append(self.request)
                super().setup()

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                service.requests.append((self.path, dict(self.headers), body))
                answer = service.answers.pop(0) if service.answers else (200, {"text": "Words"})
                if callable(answer):
                    answer(self)
                    return
                status, payload = answer
                data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()   # Quick to shut down.

    def connect(self, timeout):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=timeout)
        connection.connect()
        return connection

    def form(self, index=-1):
        """The fields of a recorded request's form: text ones as strings, the file as bytes."""
        _path, headers, body = self.requests[index]
        message = email.message_from_bytes(b"Content-Type: " + headers["Content-Type"].encode() + b"\r\n\r\n" + body)
        return {part.get_param("name", header="content-disposition"): part.get_payload(decode=True)
                for part in message.get_payload()}

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def service():
    service = Service()
    yield service
    service.close()


def transcriber(tmp_path, service, key="sk-test-key"):
    recognizer = online.OnlineTranscriber(tmp_path / online.KEY_FILE, "9.9.9", open_connection=service.connect)
    if key is not None:
        recognizer.save_key(key)
    return recognizer


def heard(recognizer, pcm=SPEECH, vocabulary=(), label_speakers=False, cancelled=None):
    return recognizer.transcribe_pcm(pcm, list(vocabulary), label_speakers, cancelled or threading.Event())


# -- Decisions --

def test_a_recording_is_uploaded_at_the_best_bitrate_that_fits_one_request():
    assert online.upload_kbps(5) == 64
    assert online.upload_kbps(487) == 64 and online.upload_kbps(488) == 32          # About eight minutes.
    assert online.upload_kbps(975) == 32 and online.upload_kbps(976) == 16          # About sixteen.
    assert online.upload_kbps(online.longest_seconds()) == 16
    assert 32 * 60 < online.longest_seconds() < 33 * 60
    with pytest.raises(ValueError, match="fits no request"):                          # parts() cuts it first.
        online.upload_kbps(online.longest_seconds() + 1)


def noise(seconds, quiet=()):
    """Noise of this length with a second of silence starting at each of `quiet`."""
    samples = np.random.default_rng(3).integers(-3000, 3000, int(16000 * seconds), dtype="<i2")
    for start in quiet:
        samples[int(16000 * start):int(16000 * (start + 1))] = 0
    return samples.tobytes()


def test_a_recording_that_fits_one_request_is_not_cut():
    pcm = noise(120)
    assert online.parts(pcm, 120) == [pcm]                                           # To the last second that fits.
    assert len(online.parts(noise(121), 120)) == 2
    whole = bytes(int(online.longest_seconds()) * BYTES_PER_SECOND)
    assert online.parts(whole, online.longest_seconds()) == [whole]


def test_a_longer_recording_is_cut_into_the_fewest_parts_where_it_is_quietest():
    pcm = noise(200, quiet=(60, 140))        # Even cuts would fall at 66.7 and 133.3 s.
    pieces = online.parts(pcm, 120)
    assert b"".join(pieces) == pcm           # Nothing lost, nothing twice.
    lengths = [len(piece) / BYTES_PER_SECOND for piece in pieces]
    assert len(pieces) == 3 and max(lengths) <= 120
    assert 60 < lengths[0] < 61 and 140 < lengths[0] + lengths[1] < 141
    assert all(len(piece) % 2 == 0 for piece in pieces)


def test_an_hour_goes_in_two_requests_and_silence_is_cut_evenly():
    hour = bytes(3600 * BYTES_PER_SECOND)
    pieces = online.parts(hour, online.longest_seconds())
    assert len(pieces) == 2 and b"".join(pieces) == hour
    assert all(len(piece) / BYTES_PER_SECOND <= online.longest_seconds() for piece in pieces)
    assert len(online.parts(bytes(65 * 60 * BYTES_PER_SECOND), online.longest_seconds())) == 3


def test_parts_too_short_to_look_around_for_a_quiet_cut_are_refused():
    with pytest.raises(ValueError, match="leave no room"):
        online.parts(noise(90), 2.5 * online.CUT_SEARCH_SECONDS - 1)
    # From there on no two cuts can cross, however the quiet falls: nothing is lost or sent twice.
    shortest = 2.5 * online.CUT_SEARCH_SECONDS
    for seconds in (76, 121, 136, 151, 200):
        quiet_late_then_early = noise(seconds, quiet=(seconds / 3 + 13, 2 * seconds / 3 - 14))
        pieces = online.parts(quiet_late_then_early, shortest)
        assert b"".join(pieces) == quiet_late_then_early and all(pieces)
        assert max(len(piece) for piece in pieces) <= shortest * BYTES_PER_SECOND


def test_parts_are_joined_in_order_and_a_labelled_transcript_says_where_speaker_numbers_start_again():
    assert online.joined(["Only."], True) == "Only."
    assert online.joined(["One.", "", "Three."], False) == "One.\n\nThree."      # A silent part leaves no gap.
    assert online.joined(["Speaker 1: A.", "Speaker 1: B.", ""], True) == (
        "Speaker 1: A.\n\n[Part 2 of 3: speaker numbers start again]\n\nSpeaker 1: B.")
    assert online.joined(["", "Speaker 1: B."], True) == "Speaker 1: B."        # Nothing before Part 2 to restart.
    assert online.joined(["", ""], True) == ""


def test_the_encoder_makes_mp3_of_the_bitrate_asked_for():
    minute = np.random.default_rng(1).integers(-3000, 3000, 16000 * 60, dtype="<i2").tobytes()
    for kbps in online.UPLOAD_KBPS:
        audio = online.encoded(minute, kbps)
        assert audio[0] == 0xFF and audio[1] & 0xE0 == 0xE0                          # An MPEG audio frame.
        assert abs(len(audio) - 60 * kbps * 125) < 0.02 * 60 * kbps * 125, (kbps, len(audio))
        # So the longest recording upload_kbps() sends at this bitrate, with
        # every key term beside it, stays inside the 4 MiB NanoGPT takes.
        longest_at_this_bitrate = online.MAX_UPLOAD_BYTES / (kbps * 125)
        assert len(audio) / 60 * longest_at_this_bitrate < 4 * 1024 * 1024 - 20_000


def test_a_longer_recording_gets_longer_to_be_answered():
    assert online.answer_seconds(0) == online.ANSWER_SECONDS
    assert online.answer_seconds(300) == online.ANSWER_SECONDS + 30
    assert online.answer_seconds(online.longest_seconds()) < 4 * 60        # A stalled service does not hold a file for long.


def test_only_words_the_service_accepts_become_key_terms():
    long_name = "x" * (online.KEYTERM_MAX_CHARACTERS + 1)
    assert online.keyterms(["Maramax", "  Lyra  Cairos ", "Maramax", "", long_name, "one two three four five six",
                            "a<b", "C++"]) == ["Maramax", "Lyra Cairos", "C++"]
    many = [f"Name{number}" for number in range(online.MAX_KEYTERMS + 20)]
    assert online.keyterms(many) == many[:online.MAX_KEYTERMS]


@pytest.mark.parametrize("text, key", [
    ("  sk-nano-abc123  \n", "sk-nano-abc123"), ("", None), ("   ", None), ("two words", None),
    ("ключ", None), ("tab\tinside", None), ("line\nbreak", None),
])
def test_only_something_that_can_be_sent_as_a_header_is_taken_for_a_key(text, key):
    assert online.usable_key(text) == key


@pytest.mark.parametrize("status, body, said", [
    (401, {"error": {"message": "Incorrect API key."}}, "NanoGPT did not accept the API key"),
    (403, {}, "NanoGPT did not accept the API key"),
    (402, {"error": {"message": "Insufficient balance"}}, "the NanoGPT balance is used up"),
    (429, {}, "NanoGPT is taking no more requests for now"),
    (502, b"<html>Bad Gateway</html>", "NanoGPT answered with an error (502)"),
    (200, {"transcription": "Words"}, "NanoGPT sent an answer that could not be read"),
    (200, b"not json", "NanoGPT sent an answer that could not be read"),
    (200, [], "NanoGPT sent an answer that could not be read"),
])
def test_a_refusal_is_said_in_words_for_the_status_line(status, body, said):
    payload = body if isinstance(body, bytes) else json.dumps(body).encode()
    with pytest.raises(online.OnlineUnavailable, match=f"^{said.replace('(', '[(]').replace(')', '[)]')}$"):
        online.transcript(status, payload)


def test_the_transcript_is_the_answers_text_and_silence_is_no_text():
    assert online.transcript(200, b'{"text": " Hello there. ", "language": "en"}') == "Hello there."
    assert online.transcript(200, b'{"text": ""}') == ""


# -- The key --

def test_the_key_is_a_file_only_the_user_can_read(tmp_path, service):
    recognizer = transcriber(tmp_path, service, key=None)
    path = tmp_path / online.KEY_FILE
    assert not recognizer.has_key()
    recognizer.save_key("sk-first")
    assert recognizer.has_key() and path.read_text() == "sk-first\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    recognizer.save_key("sk-second")                                    # Replaced, not appended to.
    assert path.read_text() == "sk-second\n" and stat.S_IMODE(path.stat().st_mode) == 0o600
    assert [entry.name for entry in tmp_path.iterdir()] == [online.KEY_FILE]   # No temporary file left.
    recognizer.remove_key()
    recognizer.remove_key()                                             # Nothing there: nothing to do.
    assert not recognizer.has_key()


def test_a_temporary_file_left_behind_does_not_decide_who_can_read_the_key(tmp_path, service):
    recognizer = transcriber(tmp_path, service, key=None)
    left_behind = tmp_path / (online.KEY_FILE + ".tmp")
    left_behind.write_text("")
    left_behind.chmod(0o644)
    recognizer.save_key("sk-first")
    assert stat.S_IMODE((tmp_path / online.KEY_FILE).stat().st_mode) == 0o600
    # Nor does a link put in its place say where the key is written.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.write_text("untouched")
    left_behind.symlink_to(elsewhere)
    recognizer.save_key("sk-second")
    assert elsewhere.read_text() == "untouched" and (tmp_path / online.KEY_FILE).read_text() == "sk-second\n"
    assert not (tmp_path / online.KEY_FILE).is_symlink()


def test_a_key_file_that_holds_no_key_is_said_and_nothing_is_sent(tmp_path, service):
    recognizer = transcriber(tmp_path, service, key=None)
    for content in (b"", b"two words\n", b"\xff\xfe\x00"):
        (tmp_path / online.KEY_FILE).write_bytes(content)
        with pytest.raises(online.OnlineUnavailable, match="the saved NanoGPT API key could not be read"):
            heard(recognizer)
    (tmp_path / online.KEY_FILE).unlink()
    with pytest.raises(online.OnlineUnavailable, match="the saved NanoGPT API key could not be read"):
        heard(recognizer)
    assert service.requests == []


# -- A request --

def test_a_capture_is_sent_once_as_mp3_with_the_key_and_comes_back_as_text(tmp_path, service):
    service.answers = [(200, {"text": " He hoped there would be stew. ", "duration": 2.0})]
    assert heard(transcriber(tmp_path, service)) == "He hoped there would be stew."
    (path, headers, _body), = service.requests
    assert path == online.ENDPOINT
    assert headers["Authorization"] == "Bearer sk-test-key" and headers["User-Agent"] == "Maramax/9.9.9"
    form = service.form()
    assert {name: value.decode() for name, value in form.items() if name != "file"} == {
        "model": "elevenlabs/scribe-v3", "language": "en", "tag_audio_events": "false"}   # No sounds in brackets.
    assert form["file"] == online.encoded(SPEECH, 64)


def test_speakers_are_labelled_and_vocabulary_is_sent_only_when_asked(tmp_path, service):
    recognizer = transcriber(tmp_path, service)
    service.answers = [(200, {"text": "Speaker 1: Hello.\n\nSpeaker 2: Hi."})]
    assert heard(recognizer, vocabulary=["Maramax", "Lyra", "a{b"], label_speakers=True) == (
        "Speaker 1: Hello.\n\nSpeaker 2: Hi.")
    form = service.form()
    assert form["diarize"] == b"true" and json.loads(form["keyterms"]) == ["Maramax", "Lyra"]   # One field, as JSON.
    heard(recognizer, vocabulary=["a{b"])
    assert "diarize" not in service.form() and "keyterms" not in service.form()


@pytest.fixture
def short_requests(monkeypatch):
    """A request takes 90 s of audio at most, so a test need not encode half an hour to need a second one."""
    monkeypatch.setattr(online, "MAX_UPLOAD_BYTES", 90 * online.UPLOAD_KBPS[-1] * 125)


def test_a_recording_too_long_for_one_request_is_sent_in_parts(tmp_path, service, short_requests):
    recognizer = transcriber(tmp_path, service)
    pcm = noise(150)
    service.answers = [(200, {"text": "Speaker 1: One."}), (200, {"text": ""}), (200, {"text": "Speaker 1: Three."})]
    assert heard(recognizer, pcm=pcm, vocabulary=["Lyra"], label_speakers=True) == (
        "Speaker 1: One.\n\n[Part 3 of 3: speaker numbers start again]\n\nSpeaker 1: Three.")
    assert len(service.requests) == 3
    files = [service.form(index)["file"] for index in range(3)]
    assert all(len(file) <= online.MAX_UPLOAD_BYTES for file in files)
    # Each part at the best bitrate that fits it, which is not the whole recording's.
    assert files == [online.encoded(piece, online.upload_kbps(len(piece) / BYTES_PER_SECOND))
                     for piece in online.parts(pcm, 90)]
    assert all(json.loads(service.form(index)["keyterms"]) == ["Lyra"] for index in range(3))


def test_one_part_refused_means_no_transcript_from_the_service(tmp_path, service, short_requests):
    recognizer = transcriber(tmp_path, service)
    service.answers = [(200, {"text": "One."}), (500, {"error": {"message": "Upstream failed"}})]
    with pytest.raises(online.OnlineUnavailable, match=r"^NanoGPT answered with an error \(500\)$"):
        heard(recognizer, pcm=noise(150))
    assert len(service.requests) == 2        # The third part is not sent for a transcript with a hole in it.


def test_a_cancel_between_parts_sends_no_more(tmp_path, service, short_requests):
    recognizer = transcriber(tmp_path, service)
    cancelled = threading.Event()

    def answer_then_cancel(handler):
        cancelled.set()
        data = json.dumps({"text": "One."}).encode()
        handler.send_response(200)
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    service.answers = [answer_then_cancel]
    with pytest.raises(online.Interrupted):
        heard(recognizer, pcm=noise(150), cancelled=cancelled)
    assert len(service.requests) == 1


def test_a_refused_key_and_an_empty_balance_are_named(tmp_path, service):
    recognizer = transcriber(tmp_path, service)
    service.answers = [(401, {"error": {"message": "Incorrect API key.", "code": "invalid_api_key"}}),
                       (402, {"error": {"message": "Insufficient balance"}})]
    with pytest.raises(online.OnlineUnavailable, match="^NanoGPT did not accept the API key$"):
        heard(recognizer)
    with pytest.raises(online.OnlineUnavailable, match="^the NanoGPT balance is used up$"):
        heard(recognizer)


def test_a_service_that_cannot_be_reached_is_said(tmp_path, service):
    def refused(_timeout):
        raise ConnectionRefusedError(61, "Connection refused")

    recognizer = online.OnlineTranscriber(tmp_path / online.KEY_FILE, "9.9.9", open_connection=refused)
    recognizer.save_key("sk-test-key")
    recognizer.prepare()                                                # Fails quietly: the request says it.
    with pytest.raises(online.OnlineUnavailable, match="^NanoGPT could not be reached$"):
        heard(recognizer)


def test_an_answer_that_takes_too_long_is_given_up_on(tmp_path, service, monkeypatch):
    monkeypatch.setattr(online, "ANSWER_SECONDS", 0.3)
    monkeypatch.setattr(online, "ANSWER_SECONDS_PER_AUDIO_SECOND", 0.0)
    released = threading.Event()
    service.answers = [lambda handler: released.wait(5)]
    started = time.monotonic()
    with pytest.raises(online.OnlineUnavailable, match="^NanoGPT did not answer in time$"):
        heard(transcriber(tmp_path, service))
    assert time.monotonic() - started < 2
    released.set()


def test_cancelling_stops_the_wait_at_once(tmp_path, service):
    released = threading.Event()
    cancelled = threading.Event()

    def never(handler):
        cancelled.set()                                                 # Esc, once the request is with the service.
        released.wait(5)

    service.answers = [never]
    started = time.monotonic()
    with pytest.raises(online.Interrupted):
        heard(transcriber(tmp_path, service), cancelled=cancelled)
    assert time.monotonic() - started < 2
    released.set()


# -- The connection opened ahead --

def test_a_connection_opened_while_speaking_carries_the_request(tmp_path, service):
    recognizer = transcriber(tmp_path, service)
    recognizer.prepare()
    assert heard(recognizer) == "Words"
    assert service.connections == 1
    assert heard(recognizer) == "Words"                                  # Used once: the next one connects for itself.
    assert service.connections == 2


def test_a_second_connection_opened_ahead_replaces_the_first(tmp_path, service):
    opened = []

    def connect(timeout):
        opened.append(service.connect(timeout))
        return opened[-1]

    recognizer = online.OnlineTranscriber(tmp_path / online.KEY_FILE, "9.9.9", open_connection=connect)
    recognizer.save_key("sk-test-key")
    recognizer.prepare()
    recognizer.prepare()                                                # A dictation cancelled before it was used.
    assert opened[0].sock is None and opened[1].sock is not None
    recognizer.remove_key()                                             # Nothing will use it: closed.
    assert opened[1].sock is None


def test_a_connection_opened_long_ago_is_not_trusted(tmp_path, service):
    now = [0.0]
    recognizer = online.OnlineTranscriber(tmp_path / online.KEY_FILE, "9.9.9", open_connection=service.connect,
                                          clock=lambda: now[0])
    recognizer.save_key("sk-test-key")
    recognizer.prepare()
    now[0] = online.PREPARED_SECONDS + 1                                 # A long dictation.
    assert heard(recognizer) == "Words"
    assert service.connections == 2


def until(condition, seconds=2.0):
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.005)
    return condition()


def test_a_connection_the_far_end_closed_meanwhile_is_replaced_before_anything_is_sent(tmp_path, service):
    opened = []

    def connect(timeout):
        opened.append(service.connect(timeout))
        return opened[-1]

    recognizer = online.OnlineTranscriber(tmp_path / online.KEY_FILE, "9.9.9", open_connection=connect)
    recognizer.save_key("sk-test-key")
    recognizer.prepare()
    assert online._held_open(opened[0])                                 # Idle, and open at both ends.
    assert until(lambda: service.sockets)
    service.sockets[0].shutdown(socket.SHUT_RDWR)                       # As a server closes one it tired of.
    assert until(lambda: select.select([opened[0].sock], [], [], 0)[0])
    assert heard(recognizer) == "Words"
    assert len(opened) == 2 and len(service.requests) == 1


def test_a_request_the_service_received_is_never_sent_a_second_time(tmp_path, service):
    def hang_up(handler):
        handler.connection.shutdown(socket.SHUT_RDWR)                   # It has the recording, and drops the line.
        handler.close_connection = True

    recognizer = transcriber(tmp_path, service)
    recognizer.prepare()
    service.answers = [hang_up]
    with pytest.raises(online.OnlineUnavailable, match="^NanoGPT could not be reached$"):
        heard(recognizer)
    assert len(service.requests) == 1 and service.connections == 1      # Twice could be charged twice.


# -- Giving up before the request is sent --

def test_a_cancel_while_the_upload_was_being_made_ready_sends_nothing(tmp_path, service):
    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(online.Interrupted):
        heard(transcriber(tmp_path, service), cancelled=cancelled)
    assert service.connections == 0


def test_a_cancel_while_connecting_sends_nothing_once_connected(tmp_path, service):
    cancelled = threading.Event()
    connected = threading.Event()

    def slow_to_connect(timeout):
        cancelled.set()                                                 # Esc during the handshake.
        time.sleep(0.6)
        connection = service.connect(timeout)
        connected.set()
        return connection

    recognizer = online.OnlineTranscriber(tmp_path / online.KEY_FILE, "9.9.9", open_connection=slow_to_connect)
    recognizer.save_key("sk-test-key")
    started = time.monotonic()
    with pytest.raises(online.Interrupted):
        heard(recognizer, cancelled=cancelled)
    assert time.monotonic() - started < 0.5                             # The wait ends at once...
    assert connected.wait(2)
    assert not until(lambda: service.requests, seconds=0.3)             # ...and the recording stays here.


def test_running_out_of_time_while_connecting_sends_nothing_afterwards(tmp_path, service, monkeypatch):
    monkeypatch.setattr(online, "ANSWER_SECONDS", 0.1)
    monkeypatch.setattr(online, "ANSWER_SECONDS_PER_AUDIO_SECOND", 0.0)
    connected = threading.Event()

    def slow_to_connect(timeout):
        time.sleep(0.4)                                                 # A name that takes long to look up.
        connection = service.connect(timeout)
        connected.set()
        return connection

    recognizer = online.OnlineTranscriber(tmp_path / online.KEY_FILE, "9.9.9", open_connection=slow_to_connect)
    recognizer.save_key("sk-test-key")
    with pytest.raises(online.OnlineUnavailable, match="^NanoGPT did not answer in time$"):
        heard(recognizer)
    assert connected.wait(2)
    assert not until(lambda: service.requests, seconds=0.3)


def test_no_connection_in_time_is_not_called_an_answer_that_was_late(tmp_path):
    def times_out(_timeout):
        raise TimeoutError("timed out")

    recognizer = online.OnlineTranscriber(tmp_path / online.KEY_FILE, "9.9.9", open_connection=times_out)
    recognizer.save_key("sk-test-key")
    with pytest.raises(online.OnlineUnavailable, match="^NanoGPT could not be reached$"):   # Nothing was sent.
        heard(recognizer)


def test_a_capture_with_no_audio_is_not_sent(tmp_path, service):
    assert heard(transcriber(tmp_path, service), pcm=b"") == ""
    assert heard(transcriber(tmp_path, service), pcm=b"\x07") == ""          # A trailing partial sample is no audio.
    assert service.connections == 0


def test_odd_length_pcm_is_trimmed_rather_than_failing_encoding(tmp_path, service):
    recognizer = transcriber(tmp_path, service)
    odd = SPEECH + b"\x07"
    assert online.parts(odd, online.longest_seconds()) == [SPEECH]
    assert online.encoded(odd, 64) == online.encoded(SPEECH, 64)
    assert heard(recognizer, pcm=odd) == "Words"


def test_a_soundfile_encoder_failure_becomes_online_unavailable(monkeypatch):
    import soundfile

    def broken(*_args, **_kwargs):
        raise soundfile.LibsndfileError(1, "encoder failed")

    monkeypatch.setattr(online.soundfile, "write", broken)
    with pytest.raises(online.OnlineUnavailable, match="^the audio could not be encoded for NanoGPT$"):
        online.encoded(SPEECH, 64)


def test_abandoning_a_tls_socket_shuts_down_the_os_socket_without_calling_subclass_shutdown():
    left, right = socket.socketpair()
    try:
        shut_down = []

        class SubSocket(socket.socket):
            # Models ssl.SSLSocket.shutdown(), which clears _sslobj before calling super().shutdown().
            def shutdown(self, how):
                shut_down.append("override")
                super().shutdown(how)

        wrapped = SubSocket(fileno=left.detach())
        try:
            online._abandon(http.client.HTTPConnection("127.0.0.1"))   # sock is None: no-op.
            conn = http.client.HTTPConnection("127.0.0.1")
            conn.sock = wrapped
            online._abandon(conn)
            assert shut_down == []                                      # Bypassed subclass shutdown().
            assert right.recv(1) == b""                                 # Underlying OS socket was shut down.
        finally:
            wrapped.close()
    finally:
        right.close()


def test_saving_a_key_creates_its_parent_directory(tmp_path, service):
    path = tmp_path / "nested" / "dir" / online.KEY_FILE
    recognizer = online.OnlineTranscriber(path, "9.9.9", open_connection=service.connect)
    recognizer.save_key("sk-created")
    assert path.read_text() == "sk-created\n" and stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_failing_request_for_an_old_key_does_not_taint_a_newly_saved_key(tmp_path, service):
    recognizer = transcriber(tmp_path, service, key="sk-old")
    in_flight = threading.Event()
    release = threading.Event()

    def refuse_after_key_change(handler):
        in_flight.set()
        release.wait(2)
        data = json.dumps({"error": {"message": "Incorrect API key."}}).encode()
        handler.send_response(401)
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    service.answers = [refuse_after_key_change]
    failed = []
    worker = threading.Thread(target=lambda: failed.append(pytest.raises(online.OnlineUnavailable, heard, recognizer)))
    worker.start()
    assert in_flight.wait(2)
    recognizer.save_key("sk-new")                                       # Replaced while the old request is in flight.
    release.set()
    worker.join(2)
    assert len(failed) == 1
    assert recognizer.problem() == ""                                   # Not this key's trouble.


def test_prepare_does_not_keep_a_connection_after_remove_key_or_close(tmp_path, service):
    connecting = threading.Event()
    release = threading.Event()
    opened = []

    def slow_connect(timeout):
        connecting.set()
        release.wait(2)
        conn = service.connect(timeout)
        opened.append(conn)
        return conn

    recognizer = online.OnlineTranscriber(tmp_path / online.KEY_FILE, "9.9.9", open_connection=slow_connect)
    recognizer.save_key("sk-test")
    thread = threading.Thread(target=recognizer.prepare)
    thread.start()
    assert connecting.wait(2)
    recognizer.remove_key()                                             # Key removed mid-handshake.
    release.set()
    thread.join(2)
    assert opened[0].sock is None                                       # Closed immediately, never leaked.
    recognizer.save_key("sk-test")
    connecting.clear()
    release.set()
    recognizer.prepare()
    assert opened[1].sock is not None
    recognizer.close()
    assert opened[1].sock is None


def test_a_cancel_before_transcribe_pcm_never_reads_the_key_or_records_a_problem(tmp_path, service):
    recognizer = transcriber(tmp_path, service, key=None)               # No key on disk at all.
    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(online.Interrupted):
        heard(recognizer, cancelled=cancelled)
    assert recognizer.problem() == "" and service.connections == 0


# -- What the service's last trouble was --

def test_the_last_trouble_is_remembered_until_a_request_goes_through_or_the_key_changes(tmp_path, service):
    recognizer = transcriber(tmp_path, service)
    assert recognizer.problem() == ""
    service.answers = [(401, {"error": {"message": "Incorrect API key."}})]
    with pytest.raises(online.OnlineUnavailable):
        heard(recognizer)
    assert recognizer.problem() == "NanoGPT did not accept the API key"
    assert heard(recognizer) == "Words" and recognizer.problem() == ""
    service.answers = [(402, {"error": {"message": "Insufficient balance"}}),
                       (402, {"error": {"message": "Insufficient balance"}})]
    with pytest.raises(online.OnlineUnavailable):
        heard(recognizer)
    recognizer.save_key("sk-another-key")                               # Not this key's trouble.
    assert recognizer.problem() == ""
    with pytest.raises(online.OnlineUnavailable):
        heard(recognizer)
    recognizer.remove_key()
    assert recognizer.problem() == ""


def test_an_answer_in_a_shape_not_known_is_not_copied_into_the_log(monkeypatch):
    logged = []
    monkeypatch.setattr(online.logger, "error", logged.append)
    with pytest.raises(online.OnlineUnavailable, match="could not be read"):
        online.transcript(200, json.dumps({"transcription": "what was said in the meeting"}).encode())
    assert "transcription" in logged[0] and "what was said" not in logged[0]
