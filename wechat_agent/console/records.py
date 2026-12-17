"""One stable history cursor for both console modes."""
from .server import PublicError


def message_log(conn, before=None, conversation="", *, scope_id=None):
    # Tie-break even and odd keys keep two tables stable across page refreshes.
    stamp, seq = before or (10**12, 2**63-1)
    scope = scope_id or ("group:" if conversation.endswith("@chatroom") else "dm:") + conversation
    rows = conn.execute("""
        WITH incoming AS (
            SELECT m.created_at, m.id*2 AS seq, 'in' AS direction,
                   substr(m.scope_id,instr(m.scope_id,':')+1) AS conversation_id,
                   m.sender_id,m.sender_name,'' AS persona,
                   CASE WHEN m.msg_type IN ('voice','语音') OR i.raw_msg_type IN ('voice','语音')
                        THEN 'voice' ELSE m.msg_type END AS kind,
                   m.content AS text,'received' AS status,'' AS last_error
            FROM normalized_messages m LEFT JOIN inbound_events i ON i.event_id=m.event_id AND i.scope_id=m.scope_id
            WHERE m.is_bot=0 AND (:all_peers OR m.scope_id=:scope)
              AND m.created_at<=:stamp AND (m.created_at,m.id*2)<(:stamp,:seq)
              AND NOT EXISTS (SELECT 1 FROM forgotten_sources f WHERE f.scope_id=m.scope_id
                              AND f.source_event_id=m.event_id)
            ORDER BY m.created_at DESC,m.id DESC LIMIT 21
        ), outgoing AS (
            SELECT o.created_at,o.rowid*2+1 AS seq,'out' AS direction,o.conversation_id,
                   COALESCE(s.account_id,m.account_id,'') AS sender_id,
                   COALESCE(s.nickname,m.sender_name,'') AS sender_name,
                   COALESCE(s.persona,'') AS persona,o.kind,o.text,o.status,o.last_error
            FROM outbound_commands o LEFT JOIN outbound_senders s ON s.command_id=o.command_id
            LEFT JOIN normalized_messages m ON m.is_bot=1 AND m.outbound_command_id=o.command_id
             AND (:all_peers OR m.scope_id=:scope)
            WHERE (:all_peers OR o.conversation_id=:peer)
              AND o.created_at<=:stamp AND (o.created_at,o.rowid*2+1)<(:stamp,:seq)
            ORDER BY o.created_at DESC,o.rowid DESC LIMIT 21
        )
        SELECT * FROM incoming UNION ALL SELECT * FROM outgoing
        ORDER BY created_at DESC,seq DESC LIMIT 21
    """, dict(stamp=float(stamp), seq=int(seq), all_peers=not conversation and scope_id is None, scope=scope, peer=conversation))
    return [dict(row) for row in rows]


def messages(c, scope, before):
    if before is not None and (not isinstance(before, list) or len(before) != 2
                               or type(before[0]) not in (int, float) or not 0 < before[0] < 10**12
                               or type(before[1]) is not int or not 0 <= before[1] < 2**63):
        raise PublicError("记录页已过期，请刷新")
    rows = message_log(c, before, scope["conversation_id"], scope_id=scope["scope_id"])
    items = []
    for row in rows[:20]:
        text = row["text"] if row["direction"] == "in" or row["kind"] == "text" else ""
        items.append(dict(direction=row["direction"], kind=row["kind"], text=text[:4096],
                          name=row["sender_name"], status=row["status"], started=row["created_at"]))
    cursor = [rows[19]["created_at"], rows[19]["seq"]] if len(rows) > 20 else None
    return dict(items=items, before=cursor)
