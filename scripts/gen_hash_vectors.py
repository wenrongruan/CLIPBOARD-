#!/usr/bin/env python3
"""生成内容哈希对照数据，供移动端（Dart / Swift / Kotlin）单测逐条比对。

服务端按 (用户, 空间, content_hash) 唯一键去重，所以手机端算出的哈希必须与桌面端
``utils.hash_utils.compute_content_hash`` 逐字节一致，否则同一段内容会在两端各存一份。

用法::

    python3 scripts/gen_hash_vectors.py            # 重新生成 mobile/test/fixtures/hash_vectors.json
    python3 scripts/gen_hash_vectors.py --check    # 只校验已提交的文件是否最新（不写文件）
"""

from __future__ import annotations

import argparse
import base64
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from utils.hash_utils import compute_content_hash  # noqa: E402

DEFAULT_OUT = REPO_ROOT / "mobile" / "test" / "fixtures" / "hash_vectors.json"

# 1x1 透明 PNG：保证样本里有一份"真实图片字节"。
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA"
    "60e6kgAAAABJRU5ErkJggg=="
)

# 文本样本。重点覆盖各端字符串实现容易出错的地方：
# - Dart 字符串是 UTF-16，必须先 utf8 编码再哈希（emoji 是代理对）
# - 不能做任何 Unicode 归一化（NFC / NFD 的哈希必须不同）
# - 不能 trim，也不能把 \r\n 换成 \n
_TEXT_CASES = [
    ("empty", ""),
    ("ascii", "hello world"),
    ("chinese", "共享剪贴板：复制过的东西，再也不用找第二遍。"),
    ("emoji_surrogate_pair", "👍🏽 ok 🎉"),
    ("crlf", "line1\r\nline2\r\n"),
    ("lf", "line1\nline2\n"),
    ("trailing_whitespace", "text with trailing spaces   \t"),
    ("leading_whitespace", "   \tleading"),
    ("nfc_e_acute", "café"),
    ("nfd_e_acute", "café"),
    ("nul_char", "a\x00b"),
    ("url", "https://www.jlike.com/account.html?payment=success&x=1#frag"),
    ("json", '{"k": "v", "n": [1, 2, 3]}'),
    ("mixed_scripts", "English 中文 日本語 한국어 العربية עברית"),
]

# 大文本不直接写进 JSON（太占体积），用 unit * repeat 描述，各端测试时自行展开。
_REPEAT_CASES = [
    ("repeat_100kb_ascii", "abcdefghij", 10_000),
    ("repeat_chinese", "剪贴板", 5_000),
]


def build_vectors() -> dict:
    vectors = []

    for name, text in _TEXT_CASES:
        vectors.append(
            {
                "name": name,
                "kind": "text",
                "text": text,
                "expected": compute_content_hash(text),
            }
        )

    for name, unit, repeat in _REPEAT_CASES:
        vectors.append(
            {
                "name": name,
                "kind": "text_repeat",
                "unit": unit,
                "repeat": repeat,
                "expected": compute_content_hash(unit * repeat),
            }
        )

    byte_cases = [
        ("bytes_0_to_255", bytes(range(256))),
        ("bytes_tiny_png", _TINY_PNG),
        ("bytes_single_zero", b"\x00"),
    ]
    for name, data in byte_cases:
        vectors.append(
            {
                "name": name,
                "kind": "bytes",
                "base64": base64.b64encode(data).decode("ascii"),
                "expected": compute_content_hash(data),
            }
        )

    return {
        "_comment": (
            "由 scripts/gen_hash_vectors.py 生成，勿手改。"
            "算法：sha256(utf8(text) 或原始字节).hexdigest()[:32]，对应 utils/hash_utils.py。"
        ),
        "algorithm": "sha256-hex-first-32",
        "vectors": vectors,
    }


def render(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="输出路径")
    parser.add_argument("--check", action="store_true", help="只校验，不写文件")
    args = parser.parse_args()

    rendered = render(build_vectors())

    if args.check:
        if not args.out.exists():
            print(f"缺少对照数据：{args.out}", file=sys.stderr)
            return 1
        if args.out.read_text(encoding="utf-8") != rendered:
            print(
                f"{args.out} 与当前 hash_utils 的输出不一致，请重新运行 gen_hash_vectors.py",
                file=sys.stderr,
            )
            return 1
        print("hash vectors 已是最新")
        return 0

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(rendered, encoding="utf-8")
    print(f"已写入 {args.out}（{len(json.loads(rendered)['vectors'])} 条）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
