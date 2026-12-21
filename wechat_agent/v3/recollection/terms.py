"""One token space for visible search passages and links between topic candidates."""

import re
from hashlib import blake2s

_PART = re.compile(r"[\u3400-\u9fff]+|[a-z0-9]+", re.ASCII)


def tokens(value):
    for part in _PART.findall(value):
        if len(part) == 1 or part.isascii():
            yield part
        else:
            for i in range(len(part) - 1):
                yield part[i : i + 2]


def _posting(scope, gram):
    # Make postings incomparable across groups. A collision can only add a candidate.
    return blake2s((scope + gram).encode(), digest_size=10).hexdigest()


def postings(scope, text):
    """Index adjacent code points including English/numeric substrings, never raw testimony."""
    grams = {word[i:i+2] for word in tokens(text.casefold()) for i in range(len(word)-1)}
    return " ".join(_posting(scope, gram) for gram in sorted(grams))


def probes(scope, query):
    """One necessary bigram per possible match. Original text decides every actual match."""
    grams = {word[:2] for word in tokens(query.casefold()) if len(word) >= 2}
    return " OR ".join(_posting(scope, gram) for gram in sorted(grams))
