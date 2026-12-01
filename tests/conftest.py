# Copyright (c) 2026 Mohamed Hossam el-din and crosstalk-mcp contributors
# Copyright (c) 2026 agentcasts-mcp contributors
# Derived from https://github.com/Humbre-tonto/crosstalk-mcp; modified for agentcasts-mcp. See NOTICE.
import sys
from pathlib import Path

python_dir = Path(__file__).parent.parent / "mcp"
sys.path.insert(0, str(python_dir))
