"""打包前把 workbench 的补丁版本 +1（build-dmg.sh / build-exe.cmd 共用）。

用法：从仓库根目录执行（build 脚本已先 cd 到根目录）。
0.2.0 → 0.2.1；要升 minor / major 直接手改 workbench/__init__.py。
"""

import re
from pathlib import Path

path = Path("workbench/__init__.py")
if not path.is_file():
    raise SystemExit("[ERROR] 找不到 workbench/__init__.py（请从仓库根目录运行）")
text = path.read_text(encoding="utf-8")
match = re.search(r'__version__\s*=\s*"(\d+)\.(\d+)\.(\d+)"', text)
if not match:
    raise SystemExit('[ERROR] 未在 workbench/__init__.py 找到 __version__ = "x.y.z"')
major, minor, patch = (int(x) for x in match.groups())
new = f"{major}.{minor}.{patch + 1}"
path.write_text(re.sub(r'__version__\s*=\s*"[^"]+"', f'__version__ = "{new}"', text, count=1),
                encoding="utf-8")
print(f"    {major}.{minor}.{patch} -> {new}")
