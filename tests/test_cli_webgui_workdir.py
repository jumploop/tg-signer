"""``tg-signer webgui`` 必须尊重全局 ``--workdir``。

历史问题：``webgui`` 子命令只把 host/port 传给启动函数，完全没接
``ctx.obj["workdir"]``，于是服务永远读 CWD 下的 ``.signer``。CLI 明明
指定了工作目录，日志却在别处，页面自然什么都没有。
"""

import pytest

import tg_signer.cli.server as server_cli
import tg_signer.cli.signer as signer_cli


def test_webgui_passes_workdir_to_server(runner, monkeypatch, tmp_path):
    captured = {}

    def fake_run(obj, **kwargs):
        captured.update(obj=obj, **kwargs)

    monkeypatch.setattr(server_cli, "run_api_server", fake_run)

    target = tmp_path / "custom-workdir"
    with pytest.warns(DeprecationWarning):
        result = runner.invoke(
            signer_cli.tg_signer,
            ["--workdir", str(target), "webgui", "--port", "8099"],
        )

    assert result.exit_code == 0, result.output
    assert captured["port"] == 8099
    assert captured["obj"]["workdir"] == str(target)
