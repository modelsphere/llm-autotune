"""The vocabulary probe's env scan, on a small sglang-shaped tree."""

from app.control.engines import vocab_probe

ENVIRON = '''
class Envs:
    # Whether to do the thing.
    SGLANG_DECLARED = EnvBool(False)
'''

# How sglang 0.5.19 reads its tuned MoE table directory: the name on the line
# after the call. A line-by-line scan missed it, and the platform then refused
# env.SGLANG_MOE_CONFIG_DIR as a variable the engine does not read.
MOE = '''
import os

def get_config_file_name():
    config_dir = os.environ.get(
        "SGLANG_MOE_CONFIG_DIR", os.path.dirname(os.path.realpath(__file__))
    )
    one_line = os.getenv("SGLANG_ONE_LINE", "0")
    helper = get_bool_env_var("SGLANG_HELPER")
    string_helper = get_str_env_var(
        "SGLANG_STRING_HELPER"
    )
    return config_dir
'''

RETIRED = '''
import os
if os.environ.get("SGLANG_OLD_SWITCH"):
    raise ValueError("SGLANG_OLD_SWITCH has been removed")
'''


def test_env_reads_wrapped_over_lines_are_found(tmp_path):
    srt = tmp_path / "srt"
    (srt / "layers").mkdir(parents=True)
    (srt / "environ.py").write_text(ENVIRON)
    (srt / "layers" / "moe_config.py").write_text(MOE)
    (srt / "layers" / "old.py").write_text(RETIRED)
    notes: list[str] = []
    entries = vocab_probe.sglang_env(str(tmp_path), notes)
    names = {e["name"]: e for e in entries}
    for name in ("SGLANG_DECLARED", "SGLANG_MOE_CONFIG_DIR", "SGLANG_ONE_LINE", "SGLANG_HELPER",
                 "SGLANG_STRING_HELPER"):
        assert name in names, name
    assert "SGLANG_OLD_SWITCH" not in names
    # Its line is the name's, and its help is the code around it.
    moe = names["SGLANG_MOE_CONFIG_DIR"]
    assert moe["where"] == "srt/layers/moe_config.py:6"
    assert "os.environ.get(" in moe["help"]
