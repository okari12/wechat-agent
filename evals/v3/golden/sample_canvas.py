"""Local fixture for the postcard protocol. It receives no test ID, target image or grade."""

import re


def scene(text, schema):
    # A small synthetic user of the interface. Real compositional judgment is scored separately.
    params = {k: field.get("enum", [""])[0] for k, field in schema.items()}
    for key, options in (
        ("pose", {"瞌睡|睡觉": "sleeping", "欢呼": "cheering", "流泪": "teary", "微笑": "smiling"}),
        ("scene", {"纸箱": "cardboard_box", "被子": "quilt", "电脑": "laptop", "咖啡": "coffee"}),
        ("motif", {"加载": "loading", "雨": "rain", "爱心": "hearts", "音乐": "notes"}),
        ("palette", {"薄荷": "mint", "粉色": "rose", "蓝色": "blueberry", "黄色": "lemon"}),
    ):
        for hint, value in options.items():
            if re.search(hint, text):
                params[key] = value
                break
    return params
