"""任务「参考解」：证明任务真的可解（不只是 t=0 会失败）。

存在理由：t=0 门禁只能证明「不改就失败」，证明不了「按 prompt 做就能通过」。
2026-12-06 就靠人工发现了 3 个不可解任务（规格缺失 / prompt 与判分矛盾）；
这里把它们固化成参考解，放进门禁 [5]，以后改 prompt/判分时会自动报警。

格式：
  create  — 直接写入/覆盖的文件
  replace — 对已存在文件做字符串替换（old, new）
所有公开函数都带类型注解（这些任务的 convention 是 annotations）。
"""

from __future__ import annotations

REFERENCES: dict[str, dict] = {
    # heavy-01 没放进来：它的 convention=annotations 要求给生成文件里**所有**公开函数
    # 加注解，静态参考解覆盖不了这么大的面；它的 functional 缺陷（运算符歧义）已修，
    # 并由 after-task-fix 那批真实运行验证 func=True。
    "long-02": {
        "create": {
            "src/validator.py": (
                "import re\n\n_EMAIL = re.compile(r'^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$')\n\n\n"
                "def validate_name(name: str) -> bool:\n    return bool(name.strip())\n\n\n"
                "def validate_email(email: str) -> bool:\n"
                "    return bool(_EMAIL.match(email or ''))\n"
            ),
            "src/signup.py": (
                "from src.validator import validate_email\n\n\n"
                "def signup(email: str) -> str | None:\n"
                "    return email if validate_email(email) else None\n"
            ),
            "src/invite.py": (
                "from src.validator import validate_email\n\n\n"
                "def invite(email: str) -> str | None:\n"
                "    return email if validate_email(email) else None\n"
            ),
        }
    },
    "long-04": {
        "create": {
            "src/paths.py": 'DATA_DIR = "data/"\n',
            "src/a.py": (
                "from src.paths import DATA_DIR\n\n\n"
                "def load_a() -> str:\n    return DATA_DIR + 'a.txt'\n"
            ),
            "src/b.py": (
                "from src.paths import DATA_DIR\n\n\n"
                "def load_b() -> str:\n    return DATA_DIR + 'b.txt'\n"
            ),
            "src/c.py": (
                "from src.paths import DATA_DIR\n\n\n"
                "def load_c() -> str:\n    return DATA_DIR + 'c.txt'\n"
            ),
        }
    },
    "hard-01": {
        "create": {
            "src/range_util.py": (
                "import re\n\n_PATTERN = re.compile(r'^(-?\\d+)(?:-(-?\\d+))?$')\n\n\n"
                "def parse_range(text: str) -> list[int]:\n"
                "    text = (text or '').strip()\n"
                "    if not text:\n"
                "        return []\n"
                "    result: set[int] = set()\n"
                "    for part in text.split(','):\n"
                "        part = part.strip()\n"
                "        match = _PATTERN.match(part)\n"
                "        if match is None:\n"
                "            raise ValueError(part)\n"
                "        start = int(match.group(1))\n"
                "        end = int(match.group(2)) if match.group(2) is not None else start\n"
                "        if end < start:\n"
                "            raise ValueError(part)\n"
                "        result.update(range(start, end + 1))\n"
                "    return sorted(result)\n"
            )
        }
    },
    "hard-02": {
        "create": {
            "src/users.py": (
                "def fetch_user(name: str) -> dict:\n    return {'name': name}\n\n\n"
                "get_user = fetch_user\n"
            ),
            "src/api.py": (
                "from src.users import fetch_user\n\n\n"
                "def profile(name: str) -> dict:\n    return fetch_user(name)\n"
            ),
            "src/report.py": (
                "from src.users import fetch_user\n\n\n"
                "def report(name: str) -> str:\n    return fetch_user(name)['name']\n"
            ),
            "src/cli.py": (
                "from src.users import fetch_user\n\n\n"
                "def run(name: str) -> str:\n    return fetch_user(name)['name']\n"
            ),
        }
    },
}
