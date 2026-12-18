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


# Source numbers refer to chronological text and share cards. Media contributes to totals only.
DATA = (
    (0, 9, "甲", "周五前先把导出流程走一遍，谁来测中文文件名？"),
    (0, 9, "乙", "我测一下带空格的路径。"),
    (0, 10, "丙", "我负责核对导出后的数量。"),
    (1, 18, "乙", "我复现了，目录里带空格时导出失败。"),
    (1, 18, "甲", "把目录名和文件名分开测一下。"),
    (1, 18, "乙", "文件名用中文没问题，确实是目录名。"),
    (2, 11, "甲", "换了输出目录，中文和空格都能正常导出了。"),
    (2, 15, "丙", "这次导出了 24 份，数量也对得上。"),
    (3, 9, "丁", "同名文件会不会直接覆盖？"),
    (3, 10, "乙", "先别关问题，等周五再测一次。"),
    (4, 17, "甲", "新版本已经放到原来的地方了。"),
    (4, 18, "丙", "我检查了重复文件和覆盖选项，结果都正确。"),
    (4, 18, "乙", "我原来那条带空格的路径也能用了。"),
    (4, 18, "甲", "那这个问题可以关了。"),
    (5, 12, "丁", "能把导出步骤写到说明里吗？"),
    (5, 19, "甲", "最好也写清楚同名文件怎么处理。"),
    (6, 16, "丙", "我来补说明，周一一起看。"),
    (6, 18, "乙", "周一我再照着说明试一遍。"),
)
