"""Synthetic builders. Nothing here is real data."""

import io
import json

from PIL import Image

SERIAL = "TESTSERIAL0001"


def photo_name(visit_ms=1700000000000, shot_ms=1700000001000, prefix="abc"):
    return f"{prefix}_{visit_ms}_{shot_ms}_2304_1296_0.jpeg"


def jpeg_bytes(color=(120, 160, 90), size=(16, 9)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG")
    return buf.getvalue()


def raw_event(alarm_id="alarm-0001", alert_ms=1700000000000, pic=None, labels=("House Finch (male)",),
              type_=1, label_mask=0, ai_status=2, **extra):
    objects = [{"desc": d, "track": i + 1, "confidence": 90} for i, d in enumerate(labels)]
    # The shape Birdfy sends: label groups by video frame, and where the recording is stored.
    description = json.dumps({"aiLabels": {"0": [{"name": "bird", "objects": objects}]},
                              "recordDir": f"test-video:dir/{alarm_id}/",
                              "aiRecordDir": f"test-pic:dir/{alarm_id}/"})
    event = {
        "alarmId": alarm_id,
        "alertTime": alert_ms,
        "pic": pic or f"https://example.com/photos/{photo_name(alert_ms, alert_ms)}?X-Amz-Signature=abc",
        "pictureList": None,
        "type": type_,
        "labelMask": label_mask,
        "aiRecognitionStatus": ai_status,
        "description": description,
    }
    event.update(extra)
    return event
