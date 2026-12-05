import sounddevice as sd
import numpy as np
import queue
import sys
from faster_whisper import WhisperModel
from scipy.io.wavfile import write
import tempfile
import threading

# Configuration
SAMPLE_RATE = 16000
CHUNK_DURATION = 5  # seconds
MODEL_SIZE = "base"  # small, base, medium

audio_queue = queue.Queue()

print("Loading Whisper model...")
model = WhisperModel(MODEL_SIZE, device="cpu")
print("Model loaded.")

def audio_callback(indata, frames, time, status):
    if status:
        print(status, file=sys.stderr)
    audio_queue.put(indata.copy())

def record_and_transcribe():
    while True:
        print("\nListening...")
        frames = []

        # Collect audio for CHUNK_DURATION seconds
        for _ in range(int(SAMPLE_RATE / 1024 * CHUNK_DURATION)):
            data = audio_queue.get()
            frames.append(data)

        audio_data = np.concatenate(frames, axis=0)

        # Save to temporary wav
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            write(f.name, SAMPLE_RATE, audio_data)
            segments, info = model.transcribe(f.name)

            print("Transcription:")
            for segment in segments:
                print(segment.text.strip())

# Start microphone stream
with sd.InputStream(
    samplerate=SAMPLE_RATE,
    channels=1,
    callback=audio_callback,
    blocksize=1024
):
    record_and_transcribe()

