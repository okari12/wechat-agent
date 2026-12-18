"""Public search providers. Search authorization is independent of share adapters."""
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlencode, urlsplit
from xml.etree import ElementTree


def endpoints(query):
    return (("duckduckgo", "https://html.duckduckgo.com/html/?" + urlencode({"q": query})),
            ("bing", "https://www.bing.com/search?" + urlencode({"format": "rss", "q": query})))


class _Results(HTMLParser):
    def __init__(self):
        super().__init__()
        self.found = []
        self.current = ""

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            fields = dict(attrs)
            styles = (fields.get("class") or "").split()
            if "result__a" in styles:
                href = fields.get("href") or ""
                if href.startswith(("//duckduckgo.com/l/", "https://duckduckgo.com/l/", "/l/")):
                    href = parse_qs(urlsplit(href).query).get("uddg", [""])[0]
                self.current = "title"
                self.found.append({"link": href, "title": "", "description": ""})
            elif self.found and "result__snippet" in styles:
                self.current = "description"

    def handle_endtag(self, tag):
        if tag == "a":
            self.current = ""

    def handle_data(self, text):
        if self.current:
            self.found[-1][self.current] += text[:500]


def search_rows(channel, raw):
    if channel == "duckduckgo":
        html = _Results()
        html.feed(raw)
        html.close()
        return html.found[:10]
    if "<!" in raw.replace("<![CDATA[", ""):
        return []
    try:
        root = ElementTree.fromstring(raw)
    except ElementTree.ParseError:
        return []
    return [{k: item.findtext(k, "") for k in ("title", "link", "description")}
            for item in root.findall("./channel/item")[:10]]
