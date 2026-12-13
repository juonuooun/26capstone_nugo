#!/usr/bin/env python3
"""라즈베리파이 + reSpeaker에서 한국어 로컬 TTS를 시험합니다."""

from pathlib import Path
import shutil
import subprocess
import sys

# 현재 연결에서 소리가 났던 reSpeaker 출력 장치
AUDIO_DEVICE = "plughw:2,0"
OUTPUT_WAV = Path.home() / "assistant" / "tts_test.wav"
TEST_TEXT = "안녕하세요. 누고입니다. 한국어 음성 출력 테스트입니다."


def speak(text: str) -> None:
    if not text.strip():
        raise ValueError("읽을 문장이 비어 있습니다.")

    espeak = shutil.which("espeak-ng")
    aplay = shutil.which("aplay")

    if espeak is None:
        print("오류: espeak-ng가 설치되어 있지 않습니다.")
        print("라즈베리파이 터미널에서 실행하세요: sudo apt update && sudo apt install -y espeak-ng")
        sys.exit(1)
    if aplay is None:
        print("오류: aplay를 찾을 수 없습니다. ALSA 유틸리티 설치를 확인하세요.")
        sys.exit(1)

    OUTPUT_WAV.parent.mkdir(parents=True, exist_ok=True)

    try:
        # 한국어 음성을 WAV 파일로 생성합니다. 속도는 분당 약 140단어입니다.
        subprocess.run(
            [espeak, "-v", "ko", "-s", "140", "-w", str(OUTPUT_WAV), text],
            check=True,
        )
        print(f"생성 완료: {OUTPUT_WAV}")
        print("reSpeaker 스피커로 재생합니다...")
        subprocess.run([aplay, "-D", AUDIO_DEVICE, str(OUTPUT_WAV)], check=True)
        print("재생이 끝났습니다.")
    except subprocess.CalledProcessError as exc:
        print(f"음성 생성 또는 재생에 실패했습니다 (종료 코드 {exc.returncode}).")
        print("한국어 음성 지원 확인: espeak-ng --voices=ko")
        print("출력 장치 확인: aplay -l")
        sys.exit(exc.returncode or 1)


if __name__ == "__main__":
    # 나중에는 speak("AI가 만든 답변")처럼 호출할 수 있습니다.
    speak(TEST_TEXT)
