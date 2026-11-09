"""移动端哈希对照数据的守护测试。

``mobile/test/fixtures/hash_vectors.json`` 是桌面端与移动端（Dart/Swift/Kotlin）之间的
去重契约：服务端按 (用户, 空间, content_hash) 去重，两端哈希不一致就会产生重复条目。
这里保证两件事：
1. 已提交的对照数据与当前 ``utils.hash_utils.compute_content_hash`` 的输出一致，
   有人改了哈希算法就会在这里失败，提醒同步更新移动端。
2. 关键边界（不归一化 Unicode、不改换行、不 trim）确实被样本覆盖。
"""

import importlib.util
import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "gen_hash_vectors.py"
FIXTURE = REPO_ROOT / "mobile" / "test" / "fixtures" / "hash_vectors.json"


def _load_generator():
    spec = importlib.util.spec_from_file_location("gen_hash_vectors", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_committed_vectors_match_current_hash_algorithm():
    generator = _load_generator()
    expected = generator.render(generator.build_vectors())
    assert FIXTURE.read_text(encoding="utf-8") == expected, (
        "hash_vectors.json 已过期：请运行 python3 scripts/gen_hash_vectors.py，"
        "并确认移动端的哈希实现仍与桌面端一致"
    )


def test_vectors_cover_hashing_pitfalls():
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    by_name = {v["name"]: v["expected"] for v in data["vectors"]}

    # Unicode 归一化前后必须得到不同哈希（各端不能偷偷 normalize）
    assert by_name["nfc_e_acute"] != by_name["nfd_e_acute"]
    # 换行不能被统一
    assert by_name["crlf"] != by_name["lf"]
    # 首尾空白不能被 trim
    assert by_name["trailing_whitespace"] != by_name["ascii"]
    # 所有哈希都是 32 位小写十六进制
    for v in data["vectors"]:
        assert len(v["expected"]) == 32
        assert v["expected"] == v["expected"].lower()
        int(v["expected"], 16)
