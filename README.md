# PowerMatch 대결 서버

PowerMatch 원격 대결용 중계 서버입니다. 파이썬 표준 라이브러리만 씁니다.

- 시작 명령: `python pm_relay.py`
- 빌드 명령: `pip install -r requirements.txt`
- 상태 확인 주소: `/api/hello`
- 환경 변수 `PORT` 를 읽어 `0.0.0.0` 으로 엽니다(Render 가 알려 줍니다).
- 선택: 환경 변수 `RELAY_KEY` 를 정하면 그 열쇠를 아는 사람만 방을 만들 수 있습니다.
