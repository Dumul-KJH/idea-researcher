import signal
import sys

if len(sys.argv) > 1 and sys.argv[1] == "run":  # 화면 없이 명령 한 줄로 조사
    from .cli import main as run
    sys.exit(run(sys.argv[2:]))

if len(sys.argv) > 1 and sys.argv[1] == "export":  # 저장된 결과를 Markdown으로 (AI를 부르지 않는다)
    from .export import main as export
    sys.exit(export(sys.argv[2:]))

from .server import main


def _quit(*_):
    raise KeyboardInterrupt


signal.signal(signal.SIGINT, _quit)
signal.signal(signal.SIGTERM, _quit)
main()
