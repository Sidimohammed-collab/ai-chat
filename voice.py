import queue
import sys
import torch
import sounddevice as sd
import numpy as np
import tempfile
import requests
import json
from scipy.io.wavfile import write
from faster_whisper import WhisperModel
from melo.api import TTS
import re
import threading
import time
# =====================
# CONFIG
# =====================
SAMPLE_RATE = 16000
CHUNK_DURATION = 5
MODEL_SIZE = "base"          # was "small": base is 2-3x faster on CPU
OLLAMA_MODEL = "qwen3:1.7b"
MAX_HISTORY_TURNS = 10       # keep memory bounded (user+assistant pairs)
MAX_RECORD_SECONDS = 15      # safety cap for a single utterance

SYSTEM_PROMPT = {
    "role": "system",
    "content": (
        "You are a helpful voice assistant. Your replies are spoken aloud. "
        "Give complete and accurate answers, as long as the question needs; "
        "if the user asks you to list or count something, do it fully. "
        "Speak in plain sentences: never use markdown, bullet points, "
        "asterisks or emojis."
    )
}
conversation = [SYSTEM_PROMPT]

print("Loading Whisper model...")
stt_model = WhisperModel(MODEL_SIZE, device="cpu", compute_type="int8")
print("STT model loaded.")

# print("Loading Silero VAD...")
# vad_model, utils = torch.hub.load(
#     repo_or_dir='snakers4/silero-vad',
#     model='silero_vad',
#     trust_repo=True
# )

# (get_speech_timestamps,
#  save_audio,
#  read_audio,
#  VADIterator,
#  collect_chunks) = utils

# print("VAD loaded.")
#
#
import webrtcvad
import collections
import struct

# VAD configuration
vad = webrtcvad.Vad(1)  # 0-3 (higher = more aggressive)
FRAME_DURATION = 30  # ms
FRAME_SIZE = int(SAMPLE_RATE * FRAME_DURATION / 1000)


def record_with_vad():
    print("\nListening... Speak now.")

    ring_buffer = collections.deque(maxlen=10)
    triggered = False
    voiced_frames = []

    stream = sd.InputStream(
        samplerate=SAMPLE_RATE,
        channels=1,
        dtype='int16',
        blocksize=FRAME_SIZE
    )

    stream.start()

    max_frames = int(MAX_RECORD_SECONDS * 1000 / FRAME_DURATION)

    while True:
        frame, _ = stream.read(FRAME_SIZE)

        if triggered and len(voiced_frames) >= max_frames:
            print("Max length reached. Processing...")
            break

        pcm_data = frame.tobytes()

        is_speech = vad.is_speech(pcm_data, SAMPLE_RATE)

        if not triggered:
            ring_buffer.append((pcm_data, is_speech))
            num_voiced = len([f for f, speech in ring_buffer if speech])

            if num_voiced > 0.6 * ring_buffer.maxlen:
                triggered = True
                print("Speech detected.")
                voiced_frames.extend([f for f, s in ring_buffer])
                ring_buffer.clear()
        else:
            voiced_frames.append(pcm_data)
            ring_buffer.append((pcm_data, is_speech))

            num_unvoiced = len([f for f, speech in ring_buffer if not speech])

            if num_unvoiced > 0.8 * ring_buffer.maxlen:
                print("Silence detected. Processing...")
                break

    stream.stop()
    stream.close()

    audio_data = b"".join(voiced_frames)

    # Convert bytes back to numpy
    audio_np = np.frombuffer(audio_data, dtype=np.int16)

    return audio_np.reshape(-1, 1)


# #================================
#        Generic TTS
#================================

# from TTS.api import TTS
# import sounddevice as sd


# print("Loading TTS model...")
# tts = TTS(model_name="tts_models/en/ljspeech/vits", progress_bar=False)
# print("TTS loaded.")


#  =======================
#           melo tts
# =========================
device = "auto"

model = TTS(language='EN', device=device)
speaker_ids = model.hps.data.spk2id


print("Melo loaded.")

# Warm-up: MeloTTS lazily loads BERT on its first sentence (~3 s).
# Do it now, silently, so the first real reply is not delayed.
print("Warming up TTS...")
model.tts_to_file("Hello there.", speaker_ids['EN-US'], None, speed=1.0, quiet=True)
print("TTS ready.")

# =====================
# RECORD AUDIO (BLOCKING)
# =====================






def record_audio():
    print("\nListening... Speak now.")
    audio = sd.rec(int(CHUNK_DURATION * SAMPLE_RATE),
                   samplerate=SAMPLE_RATE,
                   channels=1)
    sd.wait()
    return audio





# =====================
# TRANSCRIBE
# =====================
def transcribe_audio(audio_data):
    # Transcribe straight from memory: no temp WAV is written to disk (fixes M1)
    audio_f32 = audio_data.flatten().astype(np.float32) / 32768.0
    segments, _ = stt_model.transcribe(audio_f32, language="en", beam_size=1)

    text = ""
    for segment in segments:
        text += segment.text.strip() + " "

    return text.strip()


def clean_for_speech(text):
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
    text = re.sub(r"[*_#`>]", "", text)               # markdown symbols
    text = re.sub(r"[\U00010000-\U0010FFFF]", "", text)  # emojis
    return text.strip()


# =====================
# STREAMING SPEECH PIPELINE
# sentences -> [synth thread] -> audio clips -> [player thread] -> speakers
# The next sentence is synthesized while the current one is playing.
# =====================
text_queue = queue.Queue()
audio_queue = queue.Queue()
timing = {}


def synth_worker():
    while True:
        sentence = text_queue.get()
        try:
            text = clean_for_speech(sentence)
            if text:
                # American accent; synthesized in memory (no output.wav)
                audio = model.tts_to_file(text, speaker_ids['EN-US'], None,
                                          speed=1.0, quiet=True)
                audio_queue.put(audio)
        except Exception as e:
            print(f"\n[TTS error] {e}")
        finally:
            text_queue.task_done()


def player_worker():
    while True:
        audio = audio_queue.get()
        try:
            if "first_audio" not in timing:
                timing["first_audio"] = time.perf_counter()
            sd.play(audio, model.hps.data.sampling_rate)
            sd.wait()
        finally:
            audio_queue.task_done()


threading.Thread(target=synth_worker, daemon=True).start()
threading.Thread(target=player_worker, daemon=True).start()

SENTENCE_END = re.compile(r"(?<=[.!?;:])\s+")
MIN_CHUNK_CHARS = 25   # avoid synthesizing tiny fragments one by one
MAX_CHUNK_CHARS = 100  # long sentence without a period: cut it at a comma


def wait_until_spoken():
    text_queue.join()
    audio_queue.join()




# =====================
# CALL OLLAMA (BLOCKING)
# =====================
def call_ollama(user_input):
    global conversation

    conversation.append({"role": "user", "content": user_input})

    try:
        response = requests.post(
            # 127.0.0.1, not "localhost": on Windows "localhost" tries IPv6 (::1)
            # first, where Ollama isn't listening, and wastes ~2 s per request
            "http://127.0.0.1:11434/api/chat",
            json={
                "model": OLLAMA_MODEL,
                "messages": conversation,
                "stream": True,
                "think": False,      # qwen3 hidden reasoning cost ~8 s per reply
            },
            stream=True,
            timeout=(5, 120),        # connect / read timeout (fixes L3)
        )
        response.raise_for_status()
    except requests.RequestException as e:
        print(f"\n[Ollama error] {e}")
        conversation.pop()
        return

    assistant_reply = ""
    pending = ""   # text received but not yet sent to TTS

    print("\nAssistant:", end=" ", flush=True)

    for line in response.iter_lines():
        if line:
            data = json.loads(line)
            token = data.get("message", {}).get("content", "")
            if token and "first_token" not in timing:
                timing["first_token"] = time.perf_counter()
            assistant_reply += token
            pending += token
            print(token, end="", flush=True)

            # Send every complete sentence to TTS as soon as it arrives
            parts = SENTENCE_END.split(pending)
            if len(parts) > 1:
                ready = " ".join(parts[:-1]).strip()
                if len(ready) >= MIN_CHUNK_CHARS:
                    text_queue.put(ready)
                    pending = parts[-1]

            # Long run-on text (lists, counting): cut at the last comma
            if len(pending) > MAX_CHUNK_CHARS:
                cut = pending.rfind(", ")
                if cut >= MIN_CHUNK_CHARS:
                    text_queue.put(pending[:cut + 1].strip())
                    pending = pending[cut + 2:]

    if pending.strip():
        text_queue.put(pending.strip())

    timing["llm_done"] = time.perf_counter()
    print("\n")

    conversation.append({"role": "assistant", "content": assistant_reply})

    # Keep history bounded (fixes L4)
    if len(conversation) > 1 + 2 * MAX_HISTORY_TURNS:
        conversation[:] = [SYSTEM_PROMPT] + conversation[-2 * MAX_HISTORY_TURNS:]



# =====================
# MAIN LOOP
# =====================
while True:
    audio = record_with_vad()
    timing.clear()
    t0 = time.perf_counter()
    user_text = transcribe_audio(audio)
    t_stt = time.perf_counter()

    if user_text:
        print("\nYou:", user_text)
        print("\n🔊 Speaking...")
        call_ollama(user_text)
        wait_until_spoken()   # don't listen while Boddi is talking
        t_end = time.perf_counter()

        def since(key):
            return f"{timing[key] - t0:.1f}s" if key in timing else "-"
        print(f"[timing] STT {t_stt - t0:.1f}s | first token {since('first_token')} | "
              f"first audio {since('first_audio')} | LLM done {since('llm_done')} | "
              f"total {t_end - t0:.1f}s")
