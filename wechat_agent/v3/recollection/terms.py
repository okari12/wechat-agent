"""One token space for visible search passages and links between topic candidates."""

import re

_PART = re.compile(r"[\u3400-\u9fff]+|[a-z0-9]+", re.ASCII)


def tokens(value):
    for part in _PART.findall(value):
        if len(part) == 1 or part.isascii():
            yield part
        else:
            for i in range(len(part) - 1):
                yield part[i : i + 2]
