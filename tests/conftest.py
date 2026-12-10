"""테스트 공통 설정. 저장소 맨 위 폴더를 import 경로에 넣어서 config, db 같은 파일을 바로 불러온다."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
