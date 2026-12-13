#!/usr/bin/env python3
"""NUGO: microphone -> CLOVA STT -> Gemini chat -> ElevenLabs TTS -> reSpeaker."""
from pathlib import Path
import os
import shutil
import subprocess
import sys
import time

import requests
from dotenv import load_dotenv
from google import genai
from google.genai import types

sys.stdout.reconfigure(line_buffering=True)  # SSH 실행 시에도 출력이 바로 보이도록

ASSISTANT_DIR = Path.home() / "assistant"
ENV_FILE = Path.home() / ".config" / "assistant" / "clova.env"
INPUT_WAV = ASSISTANT_DIR / "voice_input.wav"
TTS_MP3 = ASSISTANT_DIR / "voice_reply.mp3"
TTS_WAV = ASSISTANT_DIR / "voice_reply.wav"
AUDIO_DEVICE = "plughw:CARD=seeed2micvoicec,DEV=0"  # ReSpeaker (번호 대신 이름으로 지정)
STT_URL = "https://naveropenapi.apigw.ntruss.com/recog/v1/stt?lang=Kor"
MODEL_NAME = "gemini-3.8-flash"
RECORD_SECONDS = 5
GEMINI_RETRY_DELAYS = (2, 4, 8)  # 503/429 같은 일시적 오류일 때 재시도 대기 시간(초)
GEMINI_TIMEOUT_MS = 30000  # 응답이 없을 때 무한정 기다리지 않도록 하는 요청 제한 시간(밀리초)

ELEVENLABS_TTS_URL = "https://api.elevenlabs.io/v1/text-to-speech"
ELEVENLABS_MODEL_ID = "eleven_multilingual_v2"
ELEVENLABS_OUTPUT_FORMAT = "mp3_44100_128"
WAV_SAMPLE_RATE = "22050"  # same mono 22.05 kHz format that already played on plughw:2,0

SYSTEM_INSTRUCTION = (
    "너는 라즈베리파이 기반 한국어 음성 비서 누고(NUGO)야. "
    "항상 자연스럽고 친절한 한국어로 답하고, 음성으로 듣기 좋게 짧고 명확하게 말해. "
    "확실하지 않은 사실은 확실하지 않다고 말해. 사용자의 집 상태나 방문자 정보를 "
    "실제로 확인하지 않았다면 확인했다고 주장하지 마."
)


def require_program(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise RuntimeError(f"'{name}' 명령어를 찾을 수 없습니다.")
    return path


def record_audio(arecord: str) -> None:
    ASSISTANT_DIR.mkdir(parents=True, exist_ok=True)
    print(f"\n말씀해 주세요 (최대 {RECORD_SECONDS}초). 종료하려면 Ctrl+C를 누르세요.")
    subprocess.run(
        [arecord, "-D", AUDIO_DEVICE, "-f", "S16_LE", "-r", "16000",
         "-c", "1", "-d", str(RECORD_SECONDS), str(INPUT_WAV)],
        check=True,
    )


def recognize_speech() -> str:
    load_dotenv(ENV_FILE)
    client_id = os.getenv("CLOVA_CLIENT_ID")
    client_secret = os.getenv("CLOVA_CLIENT_SECRET")
    if not client_id or not client_secret:
        raise RuntimeError(
            f"CLOVA 키를 찾지 못했습니다. {ENV_FILE}에 "
            "CLOVA_CLIENT_ID와 CLOVA_CLIENT_SECRET을 설정해 주세요."
        )
    headers = {
        "x-ncp-apigw-api-key-id": client_id,
        "x-ncp-apigw-api-key": client_secret,
        "Content-Type": "application/octet-stream",
    }
    print("CLOVA가 음성을 인식하는 중...")
    with INPUT_WAV.open("rb") as audio:
        response = requests.post(STT_URL, headers=headers, data=audio, timeout=60)
    try:
        response.raise_for_status()
        result = response.json()
    except (requests.RequestException, ValueError) as exc:
        detail = response.text[:500] if response is not None else str(exc)
        raise RuntimeError(f"CLOVA STT 요청/응답 오류: {detail}") from exc
    text = result.get("text", "") if isinstance(result, dict) else ""
    if not isinstance(text, str) or not text.strip():
        raise RuntimeError(f"인식된 문장이 없습니다. 응답: {result}")
    return text.strip()


def ask_gemini(chat, user_text: str) -> str:
    print("Gemini가 답변을 생각하는 중...")
    response = None
    for attempt in range(len(GEMINI_RETRY_DELAYS) + 1):
        try:
            response = chat.send_message(user_text)
            break
        except Exception as exc:
            retryable = getattr(exc, "code", None) in (429, 503) or "UNAVAILABLE" in str(exc)
            if not retryable or attempt == len(GEMINI_RETRY_DELAYS):
                raise RuntimeError(
                    f"Gemini 요청에 실패했습니다: {exc}\n"
                    "API 키, 인터넷 연결, 모델 이름 및 API 사용 가능 여부를 확인해 주세요."
                ) from exc
            delay = GEMINI_RETRY_DELAYS[attempt]
            print(f"Gemini 서버가 혼잡합니다. {delay}초 후 다시 시도합니다... "
                  f"({attempt + 1}/{len(GEMINI_RETRY_DELAYS)})")
            time.sleep(delay)
    answer = (getattr(response, "text", None) or "").strip()
    if not answer:
        raise RuntimeError("Gemini가 빈 답변을 반환했습니다.")
    return answer


def synthesize_speech(text: str, api_key: str, voice_id: str) -> None:
    """ElevenLabs API로 음성을 만들어 TTS_MP3에 저장합니다."""
    print("ElevenLabs가 음성을 만드는 중...")
    ASSISTANT_DIR.mkdir(parents=True, exist_ok=True)
    response = requests.post(
        f"{ELEVENLABS_TTS_URL}/{voice_id}",
        params={"output_format": ELEVENLABS_OUTPUT_FORMAT},
        headers={
            "xi-api-key": api_key,
            "Content-Type": "application/json",
            "Accept": "audio/mpeg",
        },
        json={"text": text, "model_id": ELEVENLABS_MODEL_ID},
        timeout=60,
    )
    if response.status_code != 200:
        raise RuntimeError(
            f"ElevenLabs TTS 오류 (HTTP {response.status_code}): {response.text[:500]}"
        )
    if not response.content:
        raise RuntimeError("ElevenLabs가 빈 오디오를 반환했습니다.")
    TTS_MP3.write_bytes(response.content)


def convert_mp3_to_wav(ffmpeg: str) -> None:
    """ffmpeg로 TTS_MP3를 TTS_WAV(16-bit PCM, mono)로 변환합니다."""
    result = subprocess.run(
        [ffmpeg, "-y", "-loglevel", "error", "-i", str(TTS_MP3),
         "-ar", WAV_SAMPLE_RATE, "-ac", "1", "-c:a", "pcm_s16le", str(TTS_WAV)],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg 변환 오류: {result.stderr.strip()[:500]}")


def speak(text: str, eleven_key: str, voice_id: str, ffmpeg: str, aplay: str) -> None:
    if not text.strip():
        return
    print("누고: " + text)
    synthesize_speech(text, eleven_key, voice_id)
    convert_mp3_to_wav(ffmpeg)
    subprocess.run([aplay, "-D", AUDIO_DEVICE, str(TTS_WAV)], check=True)


def main() -> None:
    arecord = require_program("arecord")
    ffmpeg = require_program("ffmpeg")
    aplay = require_program("aplay")
    load_dotenv(ENV_FILE)
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError(
            f"Gemini API 키를 찾지 못했습니다. {ENV_FILE} 파일에 "
            "GEMINI_API_KEY=발급받은키 를 추가해 주세요."
        )
    eleven_key = os.getenv("ELEVENLABS_API_KEY")
    voice_id = os.getenv("ELEVENLABS_VOICE_ID")
    if not eleven_key or not voice_id:
        raise RuntimeError(
            f"ElevenLabs 설정을 찾지 못했습니다. {ENV_FILE} 파일에 "
            "ELEVENLABS_API_KEY와 ELEVENLABS_VOICE_ID를 추가해 주세요."
        )

    def say(text: str) -> None:
        speak(text, eleven_key, voice_id, ffmpeg, aplay)

    model_name = os.getenv("GEMINI_MODEL") or MODEL_NAME  # clova.env에 GEMINI_MODEL=... 로 바꿀 수 있음
    print(f"Gemini 모델: {model_name}")
    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(timeout=GEMINI_TIMEOUT_MS),
    )
    chat = client.chats.create(
        model=model_name,
        config={"system_instruction": SYSTEM_INSTRUCTION},
    )

    print("\n누고 음성 대화를 시작합니다. 한 번에 5초까지 말할 수 있어요.")
    print("종료하려면 음성 인식 결과로 '종료' 또는 '그만'이라고 말하세요.")
    say("안녕하세요. 누고입니다. 무엇을 도와드릴까요?")

    while True:
        try:
            record_audio(arecord)
            user_text = recognize_speech()
            print(f"\n사용자: {user_text}")
            if user_text.strip().lower() in {"종료", "그만", "대화 종료", "끝내", "끝내자"}:
                say("대화를 마칠게요. 필요하면 다시 불러 주세요.")
                break
            answer = ask_gemini(chat, user_text)
            say(answer)
        except KeyboardInterrupt:
            print("\n사용자가 프로그램을 종료했습니다.")
            break
        except (RuntimeError, OSError, subprocess.CalledProcessError, requests.RequestException) as exc:
            print(f"\n오류: {exc}")
            print("다시 시도하려면 Enter, 프로그램 종료는 Ctrl+C를 누르세요.")
            try:
                input()
            except KeyboardInterrupt:
                break
        except Exception as exc:
            print(f"\n예상하지 못한 오류: {exc}")
            print("다시 시도하려면 Enter, 프로그램 종료는 Ctrl+C를 누르세요.")
            try:
                input()
            except KeyboardInterrupt:
                break

    client.close()


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError) as exc:
        print(f"\n오류: {exc}")
        sys.exit(1)