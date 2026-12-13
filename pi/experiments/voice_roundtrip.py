#!/usr/bin/env python3
"""라즈베리파이에서 마이크 -> CLOVA STT -> 한국어 TTS -> reSpeaker 스피커를 통합 테스트합니다."""

from pathlib import Path
import os
import shutil
import subprocess
import sys

import requests
from dotenv import load_dotenv

# 앞선 테스트에서 정상 작동한 reSpeaker 장치 번호
AUDIO_DEVICE = "plughw:2,0"
ASSISTANT_DIR = Path.home() / "assistant"
INPUT_WAV = ASSISTANT_DIR / "voice_input.wav"
TTS_WAV = ASSISTANT_DIR / "voice_reply.wav"
ENV_FILE = Path.home() / ".config" / "assistant" / "clova.env"
STT_URL = "https://naveropenapi.apigw.ntruss.com/recog/v1/stt?lang=Kor"


def check_program(name: str) -> str:
    path = shutil.which(name)
    if not path:
        print(f"오류: '{name}' 명령어를 찾을 수 없습니다.")
        sys.exit(1)
    return path


def record_audio(arecord: str) -> None:
    ASSISTANT_DIR.mkdir(parents=True, exist_ok=True)
    print("\n5초 동안 말씀해 주세요. 예: 오늘 날씨가 어때?")
    try:
        subprocess.run(
            [arecord, "-D", AUDIO_DEVICE, "-f", "S16_LE", "-r", "16000",
             "-c", "1", "-d", "5", str(INPUT_WAV)],
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        raise RuntimeError("녹음에 실패했습니다. 마이크 장치와 연결을 확인해 주세요.") from exc


def recognize_speech() -> str:
    load_dotenv(ENV_FILE)
    client_id = os.getenv("CLOVA_CLIENT_ID")
    client_secret = os.getenv("CLOVA_CLIENT_SECRET")
    if not client_id or not client_secret:
        raise RuntimeError(
            f"CLOVA API 키를 찾지 못했습니다. {ENV_FILE} 파일에 "
            "CLOVA_CLIENT_ID와 CLOVA_CLIENT_SECRET이 설정되어 있는지 확인해 주세요."
        )
    headers = {
        "x-ncp-apigw-api-key-id": client_id,
        "x-ncp-apigw-api-key": client_secret,
        "Content-Type": "application/octet-stream",
    }
    print("음성을 글자로 변환하는 중...")
    try:
        with INPUT_WAV.open("rb") as audio_file:
            response = requests.post(
                STT_URL, headers=headers, data=audio_file, timeout=60
            )
        response.raise_for_status()
        result = response.json()
    except requests.RequestException as exc:
        raise RuntimeError(f"CLOVA STT 요청에 실패했습니다: {exc}") from exc
    except ValueError as exc:
        raise RuntimeError("CLOVA 응답을 JSON으로 읽지 못했습니다.") from exc

    text = result.get("text", "") if isinstance(result, dict) else ""
    if not isinstance(text, str) or not text.strip():
        raise RuntimeError(f"인식된 문장이 없습니다. CLOVA 응답: {result}")
    return text.strip()


def speak(text: str, espeak: str, aplay: str) -> None:
    print("인식한 문장을 스피커로 읽습니다...")
    try:
        subprocess.run(
            [espeak, "-v", "ko", "-s", "140", "-w", str(TTS_WAV), text],
            check=True,
        )
        subprocess.run([aplay, "-D", AUDIO_DEVICE, str(TTS_WAV)], check=True)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"음성 생성 또는 재생에 실패했습니다 (코드 {exc.returncode}).") from exc


def main() -> None:
    arecord = check_program("arecord")
    espeak = check_program("espeak-ng")
    aplay = check_program("aplay")

    try:
        record_audio(arecord)
        recognized_text = recognize_speech()
        print(f"\n인식 결과: {recognized_text}\n")
        speak(recognized_text, espeak, aplay)
        print("\n통합 테스트 완료! 마이크 -> STT -> TTS -> 스피커가 연결됐습니다.")
    except (RuntimeError, OSError) as exc:
        print(f"\n오류: {exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()
