
#!/usr/bin/env python3
"""NUGO camera motion detection and visitor photo capture."""

from datetime import datetime
from pathlib import Path
import time

import cv2
from picamera2 import Picamera2


# 저장 위치
ASSISTANT_DIR = Path.home() / "assistant"
PHOTO_DIR = ASSISTANT_DIR / "visitor_photos"

# 카메라 설정
CAMERA_WIDTH = 640
CAMERA_HEIGHT = 480
FRAME_RATE = 10

# 모션 감지 설정
MIN_MOTION_AREA = 2500
MOTION_CONFIRM_FRAMES = 3
COOLDOWN_SECONDS = 15
WARMUP_SECONDS = 3

# 움직임 감지용 프레임 축소 크기
DETECT_WIDTH = 320
DETECT_HEIGHT = 240

# 밝기 변화와 카메라 노이즈 완화
BLUR_SIZE = (21, 21)
THRESHOLD_VALUE = 25


def create_camera():
    """Initialize the CSI camera."""
    camera = Picamera2()

    config = camera.create_video_configuration(
        main={
            "size": (CAMERA_WIDTH, CAMERA_HEIGHT),
            "format": "RGB888",
        },
        controls={
            "FrameRate": FRAME_RATE,
        },
    )

    camera.configure(config)
    camera.start()

    # 카메라 노출과 화이트밸런스 안정화 대기
    time.sleep(WARMUP_SECONDS)

    return camera


def prepare_frame(frame):
    """Create a small grayscale frame for motion detection."""
    small = cv2.resize(
        frame,
        (DETECT_WIDTH, DETECT_HEIGHT),
    )

    gray = cv2.cvtColor(small, cv2.COLOR_RGB2GRAY)

    gray = cv2.GaussianBlur(
        gray,
        BLUR_SIZE,
        0,
    )

    return gray


def save_visitor_photo(camera):
    """Save a full-resolution visitor snapshot."""
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")

    PHOTO_DIR.mkdir(parents=True, exist_ok=True)

    photo_path = PHOTO_DIR / f"visitor_{timestamp}.jpg"

    # Capture a fresh frame from the camera.
    frame = camera.capture_array()

    # Picamera2 is configured with RGB888.
    frame_bgr = cv2.cvtColor(frame, cv2.COLOR_RGB2BGR)

    success = cv2.imwrite(
        str(photo_path),
        frame_bgr,
        [cv2.IMWRITE_JPEG_QUALITY, 90],
    )

    if success:
        print(f"[PHOTO] Saved: {photo_path}", flush=True)
        return photo_path

    print("[ERROR] Failed to save photo.", flush=True)
    return None


def main():
    ASSISTANT_DIR.mkdir(parents=True, exist_ok=True)
    PHOTO_DIR.mkdir(parents=True, exist_ok=True)

    camera = None

    try:
        camera = create_camera()

        print("[NUGO] Camera motion detection started.", flush=True)
        print("[NUGO] Move in front of the camera to test.", flush=True)
        print("[NUGO] Press Ctrl+C to stop.", flush=True)

        previous_gray = None
        consecutive_motion = 0
        last_event_time = 0.0

        while True:
            frame = camera.capture_array()
            gray = prepare_frame(frame)

            if previous_gray is None:
                previous_gray = gray
                time.sleep(1.0 / FRAME_RATE)
                continue

            difference = cv2.absdiff(previous_gray, gray)

            _, threshold = cv2.threshold(
                difference,
                THRESHOLD_VALUE,
                255,
                cv2.THRESH_BINARY,
            )

            threshold = cv2.dilate(
                threshold,
                None,
                iterations=2,
            )

            contours, _ = cv2.findContours(
                threshold,
                cv2.RETR_EXTERNAL,
                cv2.CHAIN_APPROX_SIMPLE,
            )

            largest_area = max(
                (
                    cv2.contourArea(contour)
                    for contour in contours
                ),
                default=0,
            )

            now = time.monotonic()

            if largest_area >= MIN_MOTION_AREA:
                consecutive_motion += 1
            else:
                consecutive_motion = 0

            cooldown_finished = (
                now - last_event_time >= COOLDOWN_SECONDS
            )

            if (
                consecutive_motion >= MOTION_CONFIRM_FRAMES
                and cooldown_finished
            ):
                print(
                    f"[MOTION] Detected movement "
                    f"(area={largest_area:.0f})",
                    flush=True,
                )

                save_visitor_photo(camera)
                last_event_time = now
                consecutive_motion = 0

            previous_gray = gray
            time.sleep(1.0 / FRAME_RATE)

    except KeyboardInterrupt:
        print("\n[NUGO] Camera monitoring stopped.", flush=True)

    finally:
        if camera is not None:
            camera.stop()
            camera.close()

        cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
