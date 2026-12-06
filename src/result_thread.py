import time
import logging
import numpy as np
import sounddevice as sd
import tempfile
import wave
import webrtcvad
from PyQt5.QtCore import QThread, QMutex, pyqtSignal
from collections import deque
from threading import Event

from transcription import transcribe
from utils import ConfigManager
from media_controller import MediaController


def _get_fallback_input_devices(preferred):
    """Build list of input device indices to try. None = system default (try first when in fallback)."""
    devices_to_try = []
    if preferred is not None:
        devices_to_try.append(preferred)
    try:
        default_in = sd.default.device[0]
        if default_in is not None and default_in >= 0 and default_in not in devices_to_try:
            devices_to_try.append(default_in)
    except Exception:
        pass
    try:
        n = len(sd.query_devices())
        for i in range(n):
            if i in devices_to_try:
                continue
            try:
                d = sd.query_devices(i)
                if d.get('max_input_channels', 0) > 0:
                    devices_to_try.append(i)
            except Exception:
                pass
    except Exception:
        pass
    if None not in devices_to_try:
        devices_to_try.append(None)
    return devices_to_try


def _get_fallback_only_devices():
    """After refresh: try None first (system default), then default index, then others."""
    out = [None]
    try:
        default_in = sd.default.device[0]
        if default_in is not None and default_in >= 0:
            out.append(default_in)
    except Exception:
        pass
    try:
        n = len(sd.query_devices())
        for i in range(n):
            if i in out:
                continue
            try:
                d = sd.query_devices(i)
                if d.get('max_input_channels', 0) > 0:
                    out.append(i)
            except Exception:
                pass
    except Exception:
        pass
    return out


def _get_fallback_after_refresh():
    """Liste d’indices à essayer après rafraîchissement PortAudio (sans None, plus sûr sous Windows)."""
    out = []
    try:
        default_in = sd.default.device[0]
        if default_in is not None and default_in >= 0:
            out.append(default_in)
    except Exception:
        pass
    try:
        n = len(sd.query_devices())
        for i in range(n):
            if i in out:
                continue
            try:
                d = sd.query_devices(i)
                if d.get('max_input_channels', 0) > 0:
                    out.append(i)
            except Exception:
                pass
    except Exception:
        pass
    return out


def _get_openable_input_devices(sample_rate=16000):
    """Return list of device indices we can actually open (no None: after refresh, None -> -1 and crashes on Windows)."""
    candidates = []
    try:
        default_in = sd.default.device[0]
        if default_in is not None and default_in >= 0:
            candidates.append(default_in)
    except Exception:
        pass
    try:
        n = len(sd.query_devices())
        for i in range(n):
            if i in candidates:
                continue
            try:
                d = sd.query_devices(i)
                if d.get('max_input_channels', 0) > 0:
                    candidates.append(i)
            except Exception:
                pass
    except Exception:
        pass
    openable = []
    for dev in candidates:
        try:
            with sd.InputStream(device=dev, channels=1, samplerate=sample_rate, blocksize=1024):
                pass
            openable.append(dev)
        except Exception:
            pass
    return openable


class ResultThread(QThread):
    """
    A thread class for handling audio recording, transcription, and result processing.

    This class manages the entire process of:
    1. Recording audio from the microphone
    2. Detecting speech and silence
    3. Saving the recorded audio as numpy array
    4. Transcribing the audio
    5. Emitting the transcription result

    Signals:
        statusSignal: Emits the current status of the thread (e.g., 'recording', 'transcribing', 'idle')
        resultSignal: Emits the transcription result
    """

    statusSignal = pyqtSignal(str, bool)
    resultSignal = pyqtSignal(str)
    last_audio_signal = pyqtSignal(object)

    def __init__(self, local_model=None, use_llm=False, initial_audio=None):
        """
        Initialize the ResultThread.

        :param local_model: Local transcription model (if applicable)
        :param use_llm: Boolean indicating whether to use LLM mode
        :param initial_audio: Optional numpy array to re-transcribe instead of recording (double-tap resend)
        """
        super().__init__()
        self.local_model = local_model
        self.use_llm = use_llm
        self.initial_audio = initial_audio
        self.is_recording = False
        self.is_running = True
        self.sample_rate = None
        self.mutex = QMutex()
        self.stop_event = Event()
        self.media_controller = MediaController()
        self.last_audio_time = time.time()
        self.is_transcribing = False  # New flag to track transcription state

    def stop_recording(self):
        """Stop the current recording session."""
        self.mutex.lock()
        self.is_recording = False
        self.mutex.unlock()

    def stop(self):
        """Stop the entire thread execution."""
        self.mutex.lock()
        self.is_running = False
        self.mutex.unlock()
        self.statusSignal.emit('idle', False)
        self.wait()

    def run(self):
        """Main execution method for the thread."""
        try:
            if not self.is_running:
                return

            if self.initial_audio is not None:
                # Re-send path: no recording, just re-transcribe last audio
                audio_data = self.initial_audio
                self.last_audio_signal.emit(audio_data)
                self.is_transcribing = True
                self.statusSignal.emit('resending', self.use_llm)
                ConfigManager.console_print('Re-sending last audio for transcription...')
            else:
                # Normal path: record then transcribe
                if ConfigManager.get_config_value('misc', 'pause_media_during_recording'):
                    self.media_controller.pause_media()
                    self.media_controller.was_playing = True

                self.mutex.lock()
                self.is_recording = True
                self.mutex.unlock()

                self.statusSignal.emit('recording', self.use_llm)
                ConfigManager.console_print('Recording...')
                audio_data = self._record_audio()

                if not self.is_running:
                    return

                if audio_data is None or len(audio_data) == 0:
                    self.statusSignal.emit('idle', self.use_llm)
                    return

                self.last_audio_signal.emit(audio_data)
                self.is_transcribing = True  # Set transcribing flag
                self.statusSignal.emit('transcribing', self.use_llm)
                ConfigManager.console_print('Transcribing...')

            if not self.is_running:
                return

            # Time the transcription process
            start_time = time.time()
            result = transcribe(audio_data, self.local_model)
            end_time = time.time()

            transcription_time = end_time - start_time
            ConfigManager.console_print(f'Transcription completed in {transcription_time:.2f} seconds. Post-processed line: {result}')

            if not self.is_running:
                return

            self.statusSignal.emit('idle', self.use_llm)
            # Keep last_audio available for unlimited re-sends (normal or resend)
            self.last_audio_signal.emit(audio_data)
            self.resultSignal.emit(result)

            # Reset transcribing flag and update last_audio_time after successful transcription
            self.is_transcribing = False
            self.last_audio_time = time.time()

            # Only resume media if we paused it (normal recording path)
            if self.initial_audio is None and ConfigManager.get_config_value('misc', 'pause_media_during_recording'):
                self.media_controller.resume_media()

        except Exception as e:
            ConfigManager.console_print(f"Error in ResultThread: {str(e)}")
            logging.getLogger(__name__).exception("Error in ResultThread")
            self.statusSignal.emit('error', self.use_llm)
            self.resultSignal.emit('')
        finally:
            self.is_transcribing = False  # Ensure flag is reset

    def _record_audio(self):
        """
        Record audio from the microphone and save it to a temporary file.

        :return: numpy array of audio data, or None if the recording is too short
        """
        recording_options = ConfigManager.get_config_section('recording_options')
        self.sample_rate = recording_options.get('sample_rate') or 16000
        frame_duration_ms = 30
        frame_size = int(self.sample_rate * (frame_duration_ms / 1000.0))
        silence_duration_ms = recording_options.get('silence_duration') or 900
        silence_frames = int(silence_duration_ms / frame_duration_ms)
        continuous_timeout = ConfigManager.get_config_value('recording_options', 'continuous_timeout')
        recording_mode = recording_options.get('recording_mode') or 'continuous'

        initial_frames_to_skip = int(0.15 * self.sample_rate / frame_size)

        vad = None
        speech_detected = False
        silent_frame_count = 0
        if recording_mode in ('voice_activity_detection', 'continuous'):
            vad = webrtcvad.Vad(2)

        audio_buffer = deque(maxlen=frame_size)
        recording = []
        last_speech_time = time.time()  # Track when we last heard speech
        data_ready = Event()

        def audio_callback(indata, frames, time, status):
            if status:
                ConfigManager.console_print(f"Audio callback status: {status}")
            audio_buffer.extend(indata[:, 0])
            data_ready.set()

        preferred_device = recording_options.get('sound_device')

        def _try_record(device_to_use):
            nonlocal initial_frames_to_skip, last_speech_time, silent_frame_count, speech_detected
            with sd.InputStream(
                    samplerate=self.sample_rate,
                    channels=1,
                    dtype='int16',
                    blocksize=frame_size,
                    device=device_to_use,
                    callback=audio_callback,
            ):
                while self.is_running and self.is_recording:
                    data_ready.wait()
                    data_ready.clear()

                    if len(audio_buffer) < frame_size:
                        continue

                    frame = np.array(list(audio_buffer), dtype=np.int16)
                    audio_buffer.clear()
                    recording.extend(frame)

                    if initial_frames_to_skip > 0:
                        initial_frames_to_skip -= 1
                        continue

                    if recording_mode == 'voice_activity_detection' or recording_mode == 'continuous':
                        if vad and vad.is_speech(frame.tobytes(), self.sample_rate):
                            last_speech_time = time.time()
                            if recording_mode == 'continuous':
                                silent_frame_count = 0
                            if not speech_detected:
                                ConfigManager.console_print("Speech detected.")
                                speech_detected = True
                        else:
                            if recording_mode == 'continuous':
                                silent_frame_count += 1

                    if (recording_mode == 'continuous' and
                        continuous_timeout > 0 and
                        time.time() - last_speech_time > continuous_timeout):
                        ConfigManager.console_print(f"[DEBUG] No audio detected for {continuous_timeout} seconds. Stopping continuous recording.")
                        self.is_running = False
                        self.is_recording = False
                        self.statusSignal.emit('idle', False)
                        return 'timeout'

                    if recording_mode == 'voice_activity_detection' or recording_mode == 'continuous':
                        if speech_detected and silent_frame_count > silence_frames:
                            break

        last_error = None
        recording_done = False

        # Phase 1 : essayer le micro configuré (si défini)
        if preferred_device is not None:
            try:
                ret = _try_record(preferred_device)
                if ret == 'timeout':
                    return None
                recording_done = True
            except Exception as e:
                last_error = e
                ConfigManager.console_print(
                    "Micro configuré indisponible, rafraîchissement de la liste des périphériques…"
                )
                try:
                    sd._terminate()
                    sd._initialize()
                except Exception as ex:
                    ConfigManager.console_print(f"Rafraîchissement PortAudio: {ex}")
                # Réessayer d’abord le micro configuré (il peut être revenu au même index après rebranchement)
                try:
                    ret = _try_record(preferred_device)
                    if ret == 'timeout':
                        return None
                    recording_done = True
                    ConfigManager.console_print("Micro configuré à nouveau disponible.")
                except Exception as e2:
                    last_error = e2
                # Sinon utiliser un périphérique qu’on peut ouvrir (vraiment un autre device)
                if not recording_done:
                    devices_to_try = _get_openable_input_devices(self.sample_rate)
                    for device_to_use in devices_to_try:
                        try:
                            ret = _try_record(device_to_use)
                            if ret == 'timeout':
                                return None
                            recording_done = True
                            break
                        except Exception as e:
                            last_error = e
                            continue

        # Si pas de micro configuré, essayer défaut + tous les périphériques d’entrée
        if not recording_done and preferred_device is None:
            devices_to_try = _get_fallback_input_devices(None)
            for device_to_use in devices_to_try:
                try:
                    ret = _try_record(device_to_use)
                    if ret == 'timeout':
                        return None
                    recording_done = True
                    break
                except Exception as e:
                    last_error = e
                    continue

        if not recording_done:
            if last_error is not None:
                raise last_error
            raise RuntimeError("Aucun périphérique d'entrée audio disponible.")

        audio_data = np.array(recording, dtype=np.int16)
        duration = len(audio_data) / self.sample_rate

        ConfigManager.console_print(f'Recording finished. Size: {audio_data.size} samples, Duration: {duration:.2f} seconds')

        min_duration_ms = recording_options.get('min_duration') or 100
        if (duration * 1000) < min_duration_ms:
            ConfigManager.console_print(f'Discarded due to being too short.')
            return None

        return audio_data