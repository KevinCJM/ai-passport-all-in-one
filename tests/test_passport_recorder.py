"""录音机: BLE audio reports decoded into WAV files on the computer, without radio hardware or a cloud."""
import os
import struct
import sys
import threading
import time
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import passport_recorder
from passport_recorder import Recorder, WavWriter, list_recordings, recordings_dir, safe_recording, wav_header


class RecorderTests(TestCase):
    def setUp(self):
        self.tmp = Path(tempfile())
        patcher = patch.dict(os.environ, {'PASSPORT_RECORDING_DIR': str(self.tmp), 'PASSPORT_WIFI_RECORDER': '0'})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.cleanup)
        self.calls = []
        self.pushed = []
        self.events = []
        self.services = SimpleNamespace(
            sim=SimpleNamespace(ble=self.ble, snapshot=lambda: {'ble_stack': True}, command=lambda name: None, transport='ble'),
            push=lambda payload, context=None: self.pushed.append(payload),
            requested_context=(57, 7))
        self.recorder = Recorder(self.services)
        self.recorder.context = (57, 7)
        self.addCleanup(self.recorder.close)

    def cleanup(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def ble(self, action, **data):
        self.calls.append((action, data))
        if action == 'status':
            return {'ok': True, 'result': {'connected': True}}
        if action == 'voice_events':
            if isinstance(self.events, Exception):
                raise self.events
            batch, self.events = self.events, []
            if isinstance(batch, Exception):
                raise batch
            return {'ok': True, 'result': {'connected': True, 'events': batch, 'dropped': 0}}
        return {'ok': True, 'result': {}}

    def packet(self, kind, sequence, payload=b'', generation=7, session=11):
        return {'report': 2, 'hex': (struct.pack('<BIIHB', kind, generation, session, sequence, len(payload)) + payload).ljust(176, b'\0').hex()}

    def start(self, session=11, encoding=0):
        self.recorder.handle(self.packet(1, 0, struct.pack('<IBBB', 16000, 16, 1, encoding), session=session))
        self.assertEqual(self.calls[-1], ('voice_ack', {'kind': 1, 'generation': 7, 'session': session}))
        self.recorder.handle(self.packet(5, 1, session=session))

    def saved_files(self):
        return sorted(recordings_dir().glob('*.wav'))

    def test_pcm_is_appended_to_a_wav_and_acknowledged(self):
        self.start()
        self.assertEqual(self.pushed[-1]['value'], 'rec')
        first = bytes(range(160))
        second = bytes(range(100))
        self.recorder.handle(self.packet(2, 2, first))
        self.recorder.handle(self.packet(2, 3, second))
        self.recorder.handle(self.packet(3, 4))
        self.assertEqual(self.calls[-1], ('voice_ack', {'kind': 2, 'generation': 7, 'session': 11}))
        self.assertEqual(self.pushed[-1]['value'], 'saved')
        self.assertTrue(self.pushed[-1]['lines'][0].startswith('录音-'))
        self.assertTrue(self.pushed[-1]['lines'][0].endswith('.wav'))
        files = self.saved_files()
        self.assertEqual(len(files), 1)
        with wave.open(str(files[0]), 'rb') as wav:
            self.assertEqual((wav.getnchannels(), wav.getsampwidth(), wav.getframerate()), (1, 2, 16000))
            self.assertEqual(wav.readframes(wav.getnframes()), first + second)
        row = list_recordings()[0]
        self.assertEqual(row['bytes'], len(first) + len(second))
        self.assertAlmostEqual(row['seconds'], (len(first) + len(second)) / 32000)
        self.assertIn('00:00', self.pushed[-1]['lines'][1])
        self.assertEqual(self.recorder.stats['saved'], 1)

    def test_adpcm_block_is_decoded(self):
        self.start(session=12, encoding=1)
        block = struct.pack('<hBH', 0, 0, 4) + bytes([0x00, 0x00])  # four silent samples
        self.assertEqual(len(block), 5 + (4 + 1) // 2)
        self.recorder.handle(self.packet(2, 2, block, session=12))
        self.recorder.finalize()
        files = self.saved_files()
        self.assertEqual(len(files), 1)
        with wave.open(str(files[0]), 'rb') as wav:
            self.assertEqual(wav.readframes(wav.getnframes()), bytes(8))

    def test_lost_report_is_a_gap_not_the_end(self):
        self.start()
        self.recorder.handle(self.packet(2, 2, b'\x01\x02' * 10))
        self.recorder.handle(self.packet(2, 4, b'\x03\x04' * 10))  # sequence 3 was lost on the link
        self.assertEqual(self.recorder.stats['sequence_errors'], 1)
        self.assertEqual(self.recorder.stats['gaps'], 1)
        self.assertEqual(self.recorder.current_seconds(), 40 / 32000)
        self.assertIsNone(self.recorder.last)  # still recording

    def test_cancel_saves_and_empty_recording_leaves_no_file(self):
        self.start()
        self.recorder.handle(self.packet(2, 2, b'\x05\x06' * 10))
        self.recorder.handle(self.packet(6, 3))
        self.assertEqual(self.pushed[-1]['value'], 'saved')
        self.assertEqual(len(self.saved_files()), 1)
        self.recorder.handle(self.packet(1, 0, struct.pack('<IBBB', 16000, 16, 1, 0), session=13))
        self.recorder.handle(self.packet(6, 1, session=13))
        self.assertEqual(len(self.saved_files()), 1, 'an empty recording is removed')
        self.assertEqual(self.pushed[-1]['value'], 'ready')

    def test_close_while_recording_keeps_the_file(self):
        self.start()
        self.recorder.handle(self.packet(2, 2, b'\x07\x08' * 10))
        self.recorder.close()
        self.assertEqual(len(self.saved_files()), 1)
        self.assertEqual(self.recorder.last['bytes'], 20)

    def test_dropped_link_saves_what_was_recorded(self):
        self.start()
        self.recorder.handle(self.packet(2, 2, b'\x09\x0a' * 10))
        self.recorder.finalize()
        # The link reports the loss and then disconnects: the file is kept and the page shows why.
        self.calls.clear()
        self.pushed.clear()
        recorder = Recorder(self.services)
        recorder.context = (57, 7)

        batches = [[self.packet(1, 0, struct.pack('<IBBB', 16000, 16, 1, 0)), self.packet(5, 1),
                    self.packet(2, 2, b'\x01\x02' * 10)], RuntimeError('BLE disconnected')]
        index = {'i': 0}

        def ble(action, **data):
            if action == 'status':
                return {'ok': True, 'result': {'connected': True}}
            if action == 'voice_events':
                item = batches[min(index['i'], len(batches) - 1)]
                index['i'] += 1
                if isinstance(item, Exception):
                    raise item
                return {'ok': True, 'result': {'connected': True, 'events': item, 'dropped': 0}}
            return {'ok': True, 'result': {}}

        self.services.sim.ble = ble
        recorder.open((57, 7))
        deadline = time.monotonic() + 3
        while recorder.thread is not None and recorder.thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertFalse(recorder.thread.is_alive())
        self.assertEqual(recorder.stats['error'], 'BLE disconnected')
        self.assertEqual(self.pushed[-1]['value'], 'saved')
        self.assertEqual(self.pushed[-1]['phase'], 'error')
        self.assertIn('已保存', self.pushed[-1]['state'])
        self.assertEqual(len(self.saved_files()), 2)

    def test_bad_report_does_not_end_the_recording(self):
        self.start()
        with self.assertRaises(ValueError):
            self.recorder.handle(self.packet(2, 2, b'\x01'))
        self.recorder.handle(self.packet(2, 2, b'\x01\x02' * 4))
        self.assertEqual(self.recorder.writer.data_bytes, 8)

    def test_listing_and_names(self):
        self.start()
        self.recorder.handle(self.packet(2, 2, b'\x01\x02' * 16))
        self.recorder.finalize()
        name = list_recordings()[0]['name']
        self.assertTrue(name.startswith('录音-') and name.endswith('.wav'))
        self.assertEqual(safe_recording(name).name, name)
        for bad in ('../x.wav', 'x.wav', 'a/b.wav', '', None):
            with self.assertRaises((ValueError, FileNotFoundError)):
                safe_recording(bad)
        self.assertEqual(passport_recorder.remove(name), {'removed': name})
        self.assertEqual(list_recordings(), [])

    def test_wav_header_and_writer_update_sizes(self):
        header = wav_header(32000)
        self.assertEqual(len(header), 44)
        self.assertEqual(header[:4], b'RIFF')
        self.assertEqual(struct.unpack_from('<I', header, 4)[0], 36 + 32000)
        self.assertEqual(header[36:40], b'data')
        writer = WavWriter(recordings_dir(), now=1700000000)
        writer.write(b'\x00\x01' * 500)
        writer.close()
        data = writer.path.read_bytes()
        self.assertEqual(struct.unpack_from('<I', data, 40)[0], 1000)
        again = WavWriter(recordings_dir(), now=1700000000)
        self.addCleanup(again.close)
        self.assertNotEqual(again.path, writer.path)
        self.assertEqual(passport_recorder.duration_text(3725), '1:02:05')
        self.assertEqual(passport_recorder.duration_text(65), '01:05')
        self.assertEqual(passport_recorder.size_text(115 * 1024 * 1024), '115.0 MB')

    def test_services_route_recorder_page(self):
        from passport_services import Services
        service = Services.__new__(Services)
        service.active = None; service.current_request = None; service.cloud = None
        service.dictation_ble = SimpleNamespace(close=Mock())
        service.recorder = SimpleNamespace(close=Mock(), open=Mock(), status=Mock(return_value={'value': 'ready', 'state': '蓝牙就绪', 'lines': []}))
        service.stop_media = Mock(); service.audio = SimpleNamespace(stop_microphone=Mock(), drain=Mock(), activate=Mock(), callback=None)
        service.sim = SimpleNamespace(physical_device=False)
        result = service.response({'app': 57, 'generation': 3, 'operation': 'enter', 'request': 1})
        self.assertEqual(result['value'], 'ready')
        service.recorder.open.assert_called_once_with((57, 3))
        self.assertEqual(service.active, (57, 3))
        service.response({'app': 4, 'generation': 4, 'operation': 'enter', 'request': 2})
        service.recorder.close.assert_called()


class WifiRecorderTests(TestCase):
    def setUp(self):
        import shutil
        self.tmp = Path(tempfile())
        patcher = patch.dict(os.environ, {'PASSPORT_RECORDING_DIR': str(self.tmp), 'PASSPORT_WIFI_RECORDER': '0'})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.calls, self.pushed = [], []
        self.services = SimpleNamespace(
            sim=SimpleNamespace(ble=lambda action, **data: (self.calls.append((action, data)) or {'ok': True, 'result': {}})),
            push=lambda payload, context=None: self.pushed.append(payload),
            requested_context=(57, 7))
        self.recorder = Recorder(self.services)
        self.recorder.context = (57, 7)
        self.addCleanup(self.recorder.close)

    @staticmethod
    def packet(kind, sequence, payload=b'', generation=7, session=11):
        return (struct.pack('<BIIHB', kind, generation, session, sequence, len(payload)) + payload).ljust(176, b'\0')

    def test_recordings_dir_is_relative_to_the_assistant_folder(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('PASSPORT_RECORDING_DIR', None)
            with patch.object(passport_recorder, 'app_folder', return_value=self.tmp / 'AI Passport Assistant'):
                folder = recordings_dir()
        self.assertEqual(folder, self.tmp / 'AI Passport Assistant' / 'recording')
        self.assertTrue(folder.is_dir())
        self.assertEqual((folder.parent.name, folder.name), ('AI Passport Assistant', 'recording'))

    def test_wifi_frames_write_one_wav_and_ble_duplicates_are_ignored(self):
        self.recorder.stats['transport'] = 'WiFi'
        start = self.packet(1, 0, struct.pack('<IBBB', 16000, 16, 1, 0))
        self.recorder.wifi_frame(start)
        self.recorder.wifi_frame(self.packet(5, 1))
        first = bytes(range(160))
        second = b'\xaa' * 40
        self.recorder.wifi_frame(self.packet(2, 2, first))
        # A late BLE copy of the report WiFi just delivered must not count as a gap or move the sequence on.
        self.recorder.handle({'report': 2, 'hex': self.packet(2, 2, second).hex()})
        self.assertEqual(self.recorder.stats['gaps'], 0)
        self.recorder.wifi_frame(self.packet(3, 3))
        files = list(recordings_dir().glob('*.wav'))
        self.assertEqual(len(files), 1)
        with wave.open(str(files[0]), 'rb') as wav:
            self.assertEqual(wav.readframes(wav.getnframes()), first)
        self.assertEqual(self.pushed[-1]['value'], 'saved')
        self.assertEqual(self.recorder.stats['gaps'], 0)

    def test_wifi_loss_falls_back_to_ble_without_breaking_the_file(self):
        self.recorder.stats['transport'] = 'WiFi'
        self.recorder.wifi_frame(self.packet(1, 0, struct.pack('<IBBB', 16000, 16, 1, 0)))
        self.recorder.wifi_frame(self.packet(2, 1, b'\x01' * 40))
        self.recorder.wifi_lost()
        self.assertEqual(self.recorder.stats['transport'], '蓝牙')
        self.recorder.handle({'report': 2, 'hex': self.packet(2, 2, b'\x02' * 40).hex()})
        self.recorder.handle({'report': 2, 'hex': self.packet(3, 3).hex()})
        files = list(recordings_dir().glob('*.wav'))
        self.assertEqual(len(files), 1)
        with wave.open(str(files[0]), 'rb') as wav:
            self.assertEqual(wav.readframes(wav.getnframes()), b'\x01' * 40 + b'\x02' * 40)

    def test_wifi_receiver_unframes_and_notifies_on_disconnect(self):
        import socket
        server = socket.socket()
        server.bind(('127.0.0.1', 0))
        server.listen(1)
        port = server.getsockname()[1]
        frames, lost = [], threading.Event()

        def client():
            conn, _ = server.accept()
            try:
                payload = b''.join(struct.pack('>H', len(p)) + p for p in (self.packet(1, 0), self.packet(2, 1)))
                conn.sendall(payload)
            finally:
                conn.close()
                server.close()

        threading.Thread(target=client, daemon=True).start()
        receiver = passport_recorder.WifiReceiver('127.0.0.1', frames.append, lost.set, port=port)
        self.addCleanup(receiver.close)
        self.assertTrue(lost.wait(3))
        self.assertEqual(len(frames), 2)
        self.assertEqual(frames[1][9:11], b'\x01\x00')


def tempfile():
    import tempfile as module
    return module.mkdtemp(prefix='passport-recorder-')
