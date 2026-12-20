from .support import ANALYSIS, Model, service_inputs


def test_voice_chart_and_report_share_one_planner_and_preserve_source_boundaries(monkeypatch):
    from evals.v3.creation import evaluate

    provider = Model()
    from evals.v3 import creation

    from .native_support import result as observation
    from .native_support import tools

    service_inputs(
        monkeypatch,
        creation,
        lambda app, scope, msg: {
            "report_image": {"action": "render"},
            "transcribe": {"action": "transcribe"},
        }.get(msg.key),
    )

    def chart(kind, title, unit, rows, caption):
        def image():
            output = observation(provider.calls[-1], "calc")
            assert output["value"] == rows
            return next(i["asset_id"] for i in output["assets"] if i["kind"] == "image")

        return [tools(("calc", "sandbox", {"code": repr(rows), "outputs": {"kind": kind, "title": title, "unit": unit}})),
                lambda: tools(("peek", "web_fetch", {"target": image()})),
                lambda: tools(("send", "attach", {"asset_ids": [image()]})), caption]

    provider.replies = [
        *chart("line", "净增人数", "人", [["周一", -12], ["周二", 0], ["周三", 43]], "净增人数分别是 -12、0、43 人。"),
        *chart("bar", "区域比例", "%", [["东区", 27.1], ["西区", 72.9]], "东区 27.1%，西区 72.9%。"),
        tools(("report", "group_report", {"period": "today", "format": "text"})),
        "好",
        ANALYSIS,
        tools(("speak", "voice", {"text": "下午好"})),
        "好",
        "温水浇灌。",
    ]
    result = evaluate(provider)
    assert result["passed"] == len(result["checks"]) == 8, result
    assert result["calls"] == 14 and "温水" not in str(result) and "净增" not in str(result)
