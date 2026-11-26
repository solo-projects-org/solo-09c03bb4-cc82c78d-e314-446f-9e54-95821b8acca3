"""pytest 全局引导：在导入 app 之前把默认 SQLite 指向临时文件，避免污染仓库。

注意：这里**不**放全局 autouse 清表夹具，以免影响一并运行的其它测试模块。
抽查测试 test_audit.py 使用自己的专用 DB 并在模块内清表。
"""

from __future__ import annotations

import os
import tempfile

_TMP_DIR = tempfile.mkdtemp(prefix="audit-test-session-")
os.environ.setdefault("AUDIT_DB_PATH", os.path.join(_TMP_DIR, "session.db"))
