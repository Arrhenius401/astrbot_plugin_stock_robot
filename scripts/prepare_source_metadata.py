"""从官方归档生成插件携带的版本元数据，不保存或发布主仓源码。"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import tempfile
import urllib.request
import zipfile
from pathlib import Path


def prepare(root: Path) -> None:
    tree = ast.parse((root / "main.py").read_text("utf-8"))
    tag = next(
        ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "MANAGED_RELEASE_TAG"
                for target in node.targets)
    )
    if not isinstance(tag, str) or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
        raise ValueError("插件须绑定正式版本标签")
    url = f"https://codeload.github.com/Arrhenius401/stock_robot/zip/refs/tags/{tag}"
    digest = hashlib.sha256()
    with tempfile.TemporaryDirectory() as directory:
        archive = Path(directory) / "source.zip"
        with urllib.request.urlopen(url, timeout=60) as response, archive.open("wb") as output:
            if not response.url.startswith("https://codeload.github.com/"):
                raise ValueError("官方归档重定向地址异常")
            while chunk := response.read(64 * 1024):
                digest.update(chunk)
                output.write(chunk)
        with zipfile.ZipFile(archive) as bundle:
            commit = bundle.comment.decode("ascii")
            if not re.fullmatch(r"[0-9a-f]{40}", commit) or bundle.testzip() is not None:
                raise ValueError("官方归档提交或完整性校验失败")
            names = bundle.namelist()
            if not all(any(name.endswith('/' + required) for name in names)
                       for required in ("pyproject.toml", "requirements-core.lock.txt")):
                raise ValueError("官方归档缺少安装入口")
    metadata = {"tag": tag, "commit": commit, "sha256": digest.hexdigest()}
    (root / "source-release.json").write_text(
        json.dumps(metadata, indent=2) + "\n", encoding="utf-8",
    )
    print(f"已生成 {tag} 的版本元数据，主仓源码未进入插件包")


if __name__ == "__main__":
    prepare(Path(__file__).resolve().parent.parent)
