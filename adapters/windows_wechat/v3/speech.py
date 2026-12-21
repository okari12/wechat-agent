"""Export an exact local voice clip. Only the SDK voice API writes into this temporary directory."""
from __future__ import annotations

import os
import stat
import wave
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from wechat_agent.v3.contracts import Rejected
from wechat_agent.v3.media import audio

from ..managed import _redirect
from .inbound import check_account, directory
from .messages import decode, numeric, row_key


def _read(folder, path):
    path = Path(path)
    if path.parent != folder or path.suffix.lower() not in (".wav", ".silk"):
        return None
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or _redirect(info) or info.st_nlink != 1
            or not 0 < info.st_size <= audio.MAX_WAV):
        return None
    with path.open("rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            return None
        data = stream.read(audio.MAX_WAV + 1)
    if len(data) != info.st_size or path.lstat() != info:
        return None
    if path.suffix.lower() == ".silk":
        import pysilk
        pcm = pysilk.decode(data, sample_rate=audio.RATE)
        if not pcm or len(pcm) > audio.RATE*2*audio.MAX_SECONDS:
            return None
        out = BytesIO()
        with wave.open(out, "wb") as dst:
            dst.setparams((1, 2, audio.RATE, 0, "NONE", ""))
            dst.writeframes(pcm)
        data = out.getvalue()
    return audio.normalize(data)


class VoiceExport:
    def __init__(self, chat, scope, download, *, alias=lambda key: key):
        self.chat, self.scope = chat, scope
        self.download, self.alias = download, alias

    def _slot(self, key, actor):
        chat, scope = self.chat, self.scope
        people = directory(chat, scope, check_account(chat, scope))
        selected = []
        for row in chat.get_messages(scope.peer, limit=2048) or ():
            if row.get("type") != "语音" or self.alias(row_key(row)) != key:
                continue
            source = decode(scope, row, people)
            if not source or source.actor != actor:
                return
            selected.append(row)
        if len(selected) != 1:
            return
        source = selected[0]
        local, server = numeric(source.get("local_id")), numeric(source.get("server_id"))
        if not local or not server:
            return
        slots = [r for r in chat.get_voice_rows(scope.peer, limit=500) or ()
                 if numeric(r.get("server_id")) == server]
        if len(slots) != 1:
            return
        row = slots[0]
        shard = row.get("shard")
        if (not shard or numeric(row.get("local_id")) != local or row.get("download_status") in (0, "0")
                or source.get("shard") and shard != source["shard"]):
            return
        return int(local), shard

    def __call__(self, key, actor):
        try:
            slot = self._slot(key, actor)
            if not slot:
                return None
            with TemporaryDirectory(prefix="wechat-v3-clip-") as folder:
                check_account(self.chat, self.scope)
                path = self.download(self.scope.peer, slot[0], shard=slot[1], save_dir=folder, to_wav=True)
                if not path:
                    return None
                data = _read(Path(folder), path)
                if self._slot(key, actor) != slot:
                    return None
                check_account(self.chat, self.scope)
                return data
        except (ImportError, OSError, TypeError, ValueError, RuntimeError, Rejected):
            return None
