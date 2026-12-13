#!/usr/bin/env python3
"""4번 통합 1단계 테스트: Picamera2가 카메라를 열고
(1) H264 영상을 MediaMTX로 보내면서 (2) 동시에 분석용 프레임도 받을 수 있는지 확인."""
import time

from picamera2 import Picamera2
from picamera2.encoders import H264Encoder
from picamera2.outputs import FfmpegOutput

RTSP_URL = "rtsp://127.0.0.1:8554/cam"  # 같은 Pi 안의 MediaMTX 주소

camera = Picamera2()
config = camera.create_video_configuration(
    main={"size": (1280, 720), "format": "RGB888"},  # RGB888 = OpenCV용 BGR 순서
    controls={"FrameRate": 15},
)
camera.configure(config)

# 하드웨어 H264 압축. repeat=True: 중간에 접속한 브라우저도 바로 영상을 볼 수 있게 함
encoder = H264Encoder(bitrate=1_500_000, repeat=True, iperiod=15)
output = FfmpegOutput(f"-f rtsp -rtsp_transport tcp {RTSP_URL}")
camera.start_recording(encoder, output)
print("[테스트] MediaMTX로 영상 전송 시작. 종료: Ctrl+C", flush=True)

try:
    while True:
        frame = camera.capture_array("main")  # 영상 전송 중에 분석용 프레임 받기
        print(f"[테스트] 분석용 프레임 OK: {frame.shape}", flush=True)
        time.sleep(2)
except KeyboardInterrupt:
    print("\n[테스트] 종료합니다.")
finally:
    camera.stop_recording()
    camera.close()