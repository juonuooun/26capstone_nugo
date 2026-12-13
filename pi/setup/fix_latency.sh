#!/usr/bin/env bash
# NUGO 라이브 지연 줄이기 (Pi에서 실행): bash fix_latency.sh
# 영상(/cam_video) + 마이크를 합쳐 /cam을 만드는 ffmpeg를 저지연 설정으로 바꿉니다.
#   - 입력 분석·버퍼링 최소화 (-fflags nobuffer, -analyzeduration/-probesize 축소)
#   - 영상·소리 모두 실제 시각 기준으로 맞춰 서로 기다리느라 쌓이는 지연 제거
#   - 소리는 저지연 Opus(20ms 프레임)
# 되돌리기: cp ~/mediamtx/mediamtx.yml.before_latency ~/mediamtx/mediamtx.yml
set -euo pipefail
MTX_YML="$HOME/mediamtx/mediamtx.yml"
cp "$MTX_YML" "$MTX_YML.before_latency"
sed -i '/^paths:/,$d' "$MTX_YML"
cat >> "$MTX_YML" <<'EOF'
paths:
  # delivery_monitor.py가 보내는 카메라 영상(소리 없음)
  cam_video:
    source: publisher
  # 영상 + 마이크 소리를 합친 라이브 주소 (저지연 설정)
  cam:
    runOnInit: >-
      ffmpeg -loglevel warning
      -fflags nobuffer -flags low_delay -probesize 500000 -analyzeduration 500000
      -use_wallclock_as_timestamps 1 -rtsp_transport tcp -i rtsp://127.0.0.1:8554/cam_video
      -fflags nobuffer -thread_queue_size 64 -f alsa -ac 1 -ar 48000 -i nugo_mic
      -map 0:v -map 1:a -c:v copy
      -c:a libopus -b:a 32k -application lowdelay -frame_duration 20
      -max_delay 0 -muxdelay 0 -muxpreload 0
      -f rtsp -rtsp_transport tcp rtsp://127.0.0.1:$RTSP_PORT/$MTX_PATH
    runOnInitRestart: yes
EOF
grep -n "webrtcAdditionalHosts" "$MTX_YML" | head -1
sudo systemctl restart nugo-mediamtx
echo "적용 완료. 10초 뒤 라이브 화면을 새로고침하세요."