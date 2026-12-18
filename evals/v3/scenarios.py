"""Only synthetic inputs. One clock and one message set for both implementations."""
from datetime import datetime, timedelta, timezone

CN = timezone(timedelta(hours=8))
FRIDAY = datetime(2026, 12, 18, 21, tzinfo=CN)
MONDAY = datetime(2026, 12, 7, tzinfo=CN)
MONTHLY = "每个月4号提醒发月报"
WEEKLY = "每周五晚上九点发本群周报长图"


def history(skewed: bool):
    counts = (2, 2, 0, 2, 2, 2, 4190) if skewed else (600,) * 7
    for day, count in enumerate(counts):
        for i in range(count):
            date = MONDAY + timedelta(days=day, seconds=i * 86400 // count)
            speaker = f"member-{i % 12}"
            text = "确认周五完成校对" if i == 0 else f"校对进度 {day + 1}-{i}"
            yield f"e-{day}-{i}", speaker, text, int(date.timestamp() * 1000)
