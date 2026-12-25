"""Печатает упавшие тесты как аннотацию GitHub Actions: failed_tests.py <журнал manage.py test>."""

import re
import sys
from pathlib import Path

log = Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace")
# Отчёт об ошибках идёт после первой черты; до неё в журнале обычные сообщения приложения.
report = log.partition("\n" + "=" * 70)[2]
lines = [line for line in report.splitlines() if re.match(r"(ERROR|FAIL): |[\w.]+(Error|Exception)\b", line)]
print("::error::" + "%0A".join(line.replace("%", "%25") for line in lines or log.splitlines()[-15:])[:3500])
