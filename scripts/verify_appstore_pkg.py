"""离线检查实际 PKG，成功时仅输出短版本号与构建号。"""

import argparse
import ast
import filecmp
import plistlib
import re
import subprocess
import tempfile
from pathlib import Path

from find_appstore_profile import _collect_candidates


def require(value, message):
    if not value:
        raise SystemExit(message)


def verify_store_identity(app, bundle_id, tmp):
    """校验 Mac App Store 分发身份、沙盒权限及签名证书归属。"""
    description = subprocess.check_output(
        ["codesign", "-dvvv", app], stderr=subprocess.STDOUT, text=True
    )
    team = re.search(r"^TeamIdentifier=([A-Z0-9]{10})$", description, re.M)
    require(
        team
        and re.search(
            r"^Authority=(Apple Distribution|3rd Party Mac Developer Application):", description, re.M
        ),
        "需要有效的 Mac App Store 分发签名",
    )
    team_id = team[1]
    requirement = f'anchor apple generic and identifier "{bundle_id}" and certificate leaf[subject.OU] = "{team_id}"'
    subprocess.run(["codesign", "--verify", "--strict", "-R=" + requirement, app], check=True)
    ent = plistlib.loads(
        subprocess.check_output(
            ["codesign", "-d", "--entitlements", ":-", app], stderr=subprocess.DEVNULL
        )
    )
    identifier = f"{team_id}.{bundle_id}"
    require(
        ent.get("com.apple.application-identifier") == identifier
        and ent.get("com.apple.developer.team-identifier") == team_id
        and ent.get("com.apple.security.app-sandbox") is True
        and ent.get("com.apple.security.network.client") is True
        and not ent.get("com.apple.security.get-task-allow"),
        "商店签名权限或应用标识不匹配",
    )
    path = app / "Contents/embedded.provisionprofile"
    profile = plistlib.loads(subprocess.check_output(["security", "cms", "-D", "-i", path]))
    prefix = Path(tmp) / "signer"
    subprocess.run(
        ["codesign", "-d", "--extract-certificates=" + str(prefix), app],
        check=True,
        stderr=subprocess.DEVNULL,
    )
    require(
        Path(str(prefix) + "0").read_bytes() in profile.get("DeveloperCertificates", []),
        "应用签名证书未包含在描述文件中",
    )
    return team_id


def verify(pkg, bundle_id, dist=None):
    signature = subprocess.check_output(["pkgutil", "--check-signature", pkg], text=True)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "expanded"
        subprocess.run(["pkgutil", "--expand-full", pkg, root], check=True, stdout=subprocess.DEVNULL)
        apps = [p for p in root.rglob("*.app") if not any(d.suffix == ".app" for d in p.parents)]
        require(len(apps) == 1, "安装包必须包含唯一主应用")
        app = apps[0]
        subprocess.run(["codesign", "--verify", "--deep", "--strict", app], check=True)
        team_id = verify_store_identity(app, bundle_id, tmp)
        require(
            re.search(
                r"^\s*1\. 3rd Party Mac Developer Installer: .*\(" + team_id + r"\)\s*$",
                signature,
                re.M,
            ),
            "安装包缺少同团队的 Mac App Store Installer 签名",
        )
        contents = app / "Contents"
        info = plistlib.loads((contents / "Info.plist").read_bytes())
        require(
            info.get("CFBundleIdentifier") == bundle_id and info.get("SCBuildFlavor") == "appstore",
            "安装包的标识或构建渠道不匹配",
        )
        profiles = _collect_candidates(bundle_id, team_id, [contents / "embedded.provisionprofile"])
        require(
            profiles
            and profiles[0].expiration
            and profiles[0].team_id == team_id
            and profiles[0].store_like
            and not profiles[0].expired,
            "安装包缺少匹配且有效的商店描述文件",
        )
        short, build = info["CFBundleShortVersionString"], info["CFBundleVersion"]
        require(re.fullmatch(r"[0-9]+(\.[0-9]+){0,2}", short) and build.isdigit(), "无效的包版本")
        if dist:
            subprocess.run(["codesign", "--verify", "--deep", "--strict", dist], check=True)
            source = (Path(__file__).resolve().parents[1] / "config.py").read_text()
            expected = next(
                ast.literal_eval(n.value)
                for n in ast.parse(source).body
                if isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "APP_VERSION" for t in n.targets)
            )
            require(short == expected, "默认安装包与当前源码版本不一致，请重新打包")
            for name in (
                "Info.plist",
                "MacOS/" + info["CFBundleExecutable"],
                "_CodeSignature/CodeResources",
            ):
                other = dist / "Contents" / name
                require(
                    other.is_file() and filecmp.cmp(contents / name, other, shallow=False),
                    "默认安装包和 dist 产物不一致，请重新打包",
                )
        return short, build


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pkg", type=Path)
    parser.add_argument("bundle_id")
    parser.add_argument("--dist", type=Path)
    args = parser.parse_args()
    print(*verify(args.pkg, args.bundle_id, args.dist))
