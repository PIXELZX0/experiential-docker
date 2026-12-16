# experiential-docker

[experientiallabs/experiential](https://github.com/experientiallabs/experiential)
(OpenAI 호환 모델 게이트웨이)을 Docker 이미지로 빌드해 GHCR에 배포하는 레포입니다.

```bash
docker pull ghcr.io/pixelzx0/experiential:latest          # 게이트웨이
docker pull ghcr.io/pixelzx0/experiential-portal:latest   # 웹 포털 (선택)
```

- 플랫폼: `linux/amd64`, `linux/arm64`
- 태그: `X.Y.Z`(정확한 버전), `X.Y`, `latest`
- 이미지 안의 패키지는 PyPI의 `experiential==X.Y.Z` 그대로입니다.
- 포털 이미지는 같은 버전의 게이트웨이 이미지 위에 빌드되므로 태그를 맞춰 씁니다. 포털 코드만 바뀐 빌드는 `X.Y.Z-<커밋>` 태그로도 남습니다.

## 자동 빌드

| 워크플로 | 트리거 | 하는 일 |
| --- | --- | --- |
| `sync-upstream.yml` | 30분마다 / 수동 | upstream에 새 `vX.Y.Z` 릴리스가 생기고 PyPI에 올라오면 이미지를 빌드·푸시하고 이 레포에 같은 태그로 릴리스를 만듭니다. |
| `docker-publish.yml` | 이 레포에서 릴리스 게시 / 수동(`version` 입력) | 해당 버전 이미지를 빌드하고 스모크 테스트 후 푸시합니다. 이어서 같은 버전으로 포털 이미지를 만듭니다. |
| `portal-publish.yml` | `portal/` 변경 PR / `main` 푸시 / 수동 | 포털 이미지를 빌드하고 게이트웨이·가짜 프로바이더와 함께 스모크 테스트합니다(`portal/tests/run-smoke.sh`). PR에서는 테스트만, `main`에서는 최신 게이트웨이 버전으로 푸시합니다. |

`exp-code-v*` 릴리스(코딩 에이전트 npm 패키지)는 대상이 아닙니다.
특정 버전을 다시 빌드하려면 Actions → `sync-upstream` → Run workflow에 `tag`(예: `v0.7.269`)를 넣으세요.

## 사용법

게이트웨이 상태(설정, 키, 사용량 DB)는 모두 `/data` 볼륨에 저장됩니다.

### 1. 대화형 첫 설정

```bash
docker run -it --rm -p 8000:8000 -v exp-data:/data \
  -e OPENAI_API_KEY=sk-... \
  ghcr.io/pixelzx0/experiential
```

설정 마법사가 끝나면 발급된 키를 보관하세요. 마법사가 `http://127.0.0.1:18000`이라고 출력해도
컨테이너 밖에서는 `http://localhost:8000/v1` 으로 접속합니다.

### 1'. 비대화형 설정 (스크립트/서버용)

컨테이너에 `exp` 하위 명령을 그대로 넘기면 됩니다(앞의 `exp`는 생략 가능).

```bash
exp() { docker run --rm -v exp-data:/data ghcr.io/pixelzx0/experiential "$@"; }
exp config gateway init --non-interactive --json
exp config gateway provider add openai --provider openai --credential-env OPENAI_API_KEY --non-interactive --json
exp config gateway alias create gpt --deployment openai:gpt-5-mini --exact-model gpt-5-mini \
  --supports-tools --supports-streaming-tool-arguments --non-interactive --json
exp config gateway identity create default --non-interactive --json
exp config gateway grant add default gpt --non-interactive --json
exp config gateway key issue default --key-id main --json   # raw_key 를 보관
```

프로바이더 API 키는 볼륨에 저장되지 않고, 실행 시 환경변수(`--credential-env`로 지정한 이름)에서 읽습니다.

### 2. 실행

```bash
docker run -d --name experiential --restart unless-stopped \
  -p 8000:8000 -v exp-data:/data \
  -e OPENAI_API_KEY=sk-... \
  ghcr.io/pixelzx0/experiential

curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $EXP_GATEWAY_KEY" -H 'Content-Type: application/json' \
  -d '{"model":"gpt","messages":[{"role":"user","content":"hi"}]}'
```

`exp run` 옵션은 뒤에 붙이거나(`... ghcr.io/pixelzx0/experiential --ghost`) `EXP_RUN_ARGS` 환경변수로 넘깁니다.

## 웹 포털 (유료 API 플랫폼)

[`portal/`](portal)은 게이트웨이 앞에 붙는 웹 UI입니다. 고객은 가입 → 크레딧 충전 → API 키 발급 → 호출,
관리자는 모델·단가·사용자·결제를 웹에서 관리합니다. compose로 게이트웨이와 함께 뜹니다.

```bash
cp .env.example .env          # 프로바이더 키, (선택) Stripe / Dodo Payments 키
docker compose up -d          # GHCR의 게이트웨이·포털 이미지를 받아 실행
open http://localhost:3000    # 첫 번째로 가입한 계정이 관리자
```

1. **관리자 → 모델 · 프로바이더**에서 프로바이더를 연결합니다(키 *값*은 `.env`에, 폼에는 환경변수 *이름*만).
2. 같은 화면에서 모델을 등록합니다: 공개 이름, 업스트림 모델 ID, **판매 단가($/1M 토큰)**, **최대 출력 토큰**.
   첫 모델이 등록되면 대기 중이던 게이트웨이 컨테이너가 자동으로 시작합니다.
3. 고객은 `http://<호스트>:3000`에서 가입하고, 발급받은 키로 `http://<호스트>:8000/v1`을 호출합니다.

| 고객 콘솔 | 관리자 |
| --- | --- |
| 대시보드(잔액·이번 달 사용료·일별 차트), API 키 발급/폐기, 모델·요금표, 스트리밍 플레이그라운드, 사용량, 크레딧 충전·거래 내역, 계정 | 매출·사용량 개요와 게이트웨이 상태, 사용자(크레딧 지급/차감, 정지, 관리자 지정), 프로바이더 연결·모델 등록/단가 수정/공개/비활성화, 결제 내역, 플랫폼 설정(서비스 이름, 공지, 가입 허용, 가입 보너스, 충전 한도) |

### 과금 방식

- 크레딧은 **선불, USD 단위**입니다. 잔액 = 충전 + 보너스 + 관리자 조정 − 사용료.
- 모델 단가는 게이트웨이 alias 가격(`--input-price`/`--output-price`)으로 들어가고, 게이트웨이가 요청마다 비용을 계산합니다.
  관리자가 입력하는 단가가 곧 **고객 판매가**입니다(원가와의 차이가 마진).
- 포털은 `PORTAL_SYNC_SECONDS`(기본 15초)마다 아이덴티티별 누적 비용 증가분을 잔액에서 차감하고(하루 단위 한 줄로 합산),
  각 아이덴티티의 **이번 달·다음 달 하드 예산**을 `이번 달 정산액 + 잔액`으로 맞춥니다.
  그래서 잔액을 넘는 요청은 게이트웨이가 직접 `429 insufficient_quota`로 거부합니다. 정지된 사용자는 예산 0입니다.
- 게이트웨이는 요청 전에 `max_tokens`(없으면 모델 최대 출력) 기준으로 비용을 예약합니다. 그래서 모델에는 최대 출력 토큰이 꼭 필요합니다.
- 가격이 없는 모델은 공개되지 않고 권한도 부여되지 않습니다(예산이 엄격 모드라 단가 미상 요청 한 번이 그 달 예산을 막기 때문).
- 포털 사용자의 grant는 포털이 관리합니다. 공개 모델은 모든 사용자에게 부여되고, 비공개로 바꾸면 회수됩니다.

### 결제 (Stripe, Dodo Payments)

결제 수단은 Stripe와 Dodo Payments 중 하나만 켜도 되고 둘 다 켜도 됩니다. 둘 다 켜면 충전 화면에서 고객이 고릅니다.
결제 완료 후 돌아올 때 결제를 조회해 바로 충전하고, 웹훅을 설정하면 탭을 닫아도 충전됩니다(같은 결제는 한 번만 반영).
둘 다 없이 운영할 때는 관리자가 **사용자** 화면에서 크레딧을 직접 지급합니다(계좌이체 등).

**Stripe:** `STRIPE_SECRET_KEY`를 설정하면 켜집니다.

- 웹훅 URL: `<PORTAL_PUBLIC_URL>/webhooks/stripe`, 이벤트: `checkout.session.completed`,
  `checkout.session.async_payment_succeeded`, `checkout.session.expired`, `checkout.session.async_payment_failed`
- 서명 비밀: `STRIPE_WEBHOOK_SECRET`

**Dodo Payments:** `DODO_PAYMENTS_API_KEY`와 `DODO_PAYMENTS_PRODUCT_ID`를 설정하면 켜집니다.

1. Dodo 대시보드에서 상품을 하나 만듭니다: 가격 유형 **One Time**, 통화 **USD**, **Pay What You Want** 켜기.
   최소 가격은 포털의 최소 충전 금액 이하로 둡니다. 상품 ID(`pdt_...`)를 `DODO_PAYMENTS_PRODUCT_ID`에 넣습니다.
2. 테스트 키로 시험할 때는 `DODO_PAYMENTS_ENVIRONMENT=test_mode`(기본값 `live_mode`).
3. 웹훅 URL: `<PORTAL_PUBLIC_URL>/webhooks/dodo`, 이벤트: `payment.succeeded`, `payment.failed`.
   서명 비밀(`whsec_...`)은 `DODO_PAYMENTS_WEBHOOK_KEY`.

포털은 고객이 고른 금액을 결제 세션의 금액으로 넘깁니다. 웹훅 본문은 결제 ID만 쓰고, 상태·금액은 Dodo API로 다시 조회해 반영합니다.
결제 페이지에서 고객이 금액을 낮춰 결제하면 실제 결제 금액(세금 포함 총액)까지만 충전합니다.

### 운영 메모

- 실제 서비스는 리버스 프록시(HTTPS) 뒤에 두고 `PORTAL_PUBLIC_URL`, `PORTAL_API_BASE_URL`, `PORTAL_COOKIE_SECURE=1`을 설정하세요.
  포털(3000)과 API(8000)를 각각 `console.` / `api.` 도메인으로 연결하는 구성을 권장합니다.
- 포털 데이터(사용자, 원장, 결제)는 같은 볼륨의 `/data/portal/portal.db`에 있습니다. 볼륨을 백업하세요.
- 게이트웨이와 포털 이미지는 같은 `EXP_IMAGE_TAG`를 씁니다. 버전을 올릴 때는 `docker compose pull && docker compose up -d`.
  포털 코드를 직접 고쳐 쓸 때는 `docker compose up -d --build`로 로컬 빌드합니다.
- 포털 없이 CLI만으로 운영하려면 아래 docker compose 절을 따르고 `portal` 서비스를 빼고 실행합니다(`docker compose up -d experiential`).

## docker compose

레포에 [`compose.yaml`](compose.yaml)과 [`.env.example`](.env.example)이 들어 있습니다.

### 1. 준비

```bash
git clone https://github.com/PIXELZX0/experiential-docker.git
cd experiential-docker
cp .env.example .env   # OPENAI_API_KEY 등 프로바이더 키 입력
```

`.env`의 값은 컨테이너 환경변수로 전달되며, 프로바이더 키는 `--credential-env`로 지정한 이름과 같아야 합니다.
`EXP_IMAGE_TAG`(이미지 태그), `EXP_HOST_PORT`(호스트 포트), `EXP_RUN_ARGS`(`exp run` 추가 옵션)도 여기서 바꿉니다.

### 2. 첫 설정

설정 전에 `docker compose up -d`로 띄워도 됩니다. 이때 컨테이너는 종료/재시작을 반복하지 않고
**설정이 끝날 때까지 대기**하며(로그에 안내 출력, 5초마다 재확인), 설정이 완료되면 자동으로 게이트웨이를 시작합니다.

```bash
docker compose up -d
alias exp='docker compose exec experiential exp'
exp config gateway init --non-interactive --json
exp config gateway provider add openai --provider openai --credential-env OPENAI_API_KEY --non-interactive --json
exp config gateway alias create gpt --deployment openai:gpt-5-mini --exact-model gpt-5-mini \
  --supports-tools --supports-streaming-tool-arguments --non-interactive --json
exp config gateway identity create default --non-interactive --json
exp config gateway grant add default gpt --non-interactive --json   # 여기까지 끝나면 게이트웨이가 시작됨
exp config gateway key issue default --key-id main --json            # raw_key 를 보관
```

대화형 마법사를 쓰고 싶다면 컨테이너를 내린 상태에서 한 번 실행합니다(설정 후 게이트웨이가 뜨면 키를 보관하고 `Ctrl+C`).

```bash
docker compose down
docker compose run --rm --service-ports experiential
docker compose up -d
```

### 3. 실행과 운영

```bash
docker compose up -d                 # 백그라운드 실행
docker compose ps                    # 상태 (healthy 확인)
docker compose logs -f experiential  # 로그
curl http://localhost:8000/health/ready

# 실행 중인 게이트웨이에 설정 명령 보내기 (예: 사용량 조회)
docker compose exec experiential exp config gateway usage

# 새 버전으로 업데이트
docker compose pull && docker compose up -d

docker compose down                  # 중지 (데이터는 exp-data 볼륨에 유지)
docker compose down -v               # 중지 + 볼륨 삭제 (설정/키 모두 삭제됨)
```

alias·grant·key 변경은 실행 중인 게이트웨이에 바로 반영됩니다(`docker compose exec experiential exp config gateway ...`).
`.env`의 프로바이더 키를 바꾸거나 추가했다면 `docker compose up -d`로 컨테이너를 다시 만들어야 적용됩니다.

> `env_file`의 `required: false` 문법은 Docker Compose v2.24 이상이 필요합니다.

## 컨테이너 구조 메모

- upstream 게이트웨이는 `127.0.0.1`에만 바인딩하도록 고정되어 있어서, 컨테이너 안에서
  `127.0.0.1:${EXP_INTERNAL_PORT:-18000}`으로 띄우고 `socat`이 `0.0.0.0:${EXP_PORT:-8000}`으로 중계합니다.
- `HEALTHCHECK`는 `/health/ready`를 확인합니다. 설정 대기 중에는 `unhealthy`로 표시됩니다.
- 터미널 없이 실행되고 설정이 안 된 경우 `exp run --check`가 통과할 때까지 대기합니다. 대기 없이 바로 종료시키려면 `EXP_WAIT_FOR_SETUP=0`.
- `uid 1000`(`exp`) 사용자로 실행되며 홈이 `/data`입니다. 바인드 마운트를 쓰면 디렉터리 소유자를 1000으로 맞추세요.
- upstream 기본값대로 익명 PostHog 텔레메트리가 켜져 있습니다. 끄려면 `exp config telemetry disable`.

## 로컬 빌드

```bash
docker build --build-arg EXPERIENTIAL_VERSION=0.7.269 -t experiential:local .
# 포털 (게이트웨이 이미지 위에)과 스모크 테스트
docker build --build-arg BASE_IMAGE=experiential:local -t experiential-portal:local portal
portal/tests/run-smoke.sh experiential-portal:local experiential:local
```

이 레포의 파일은 패키징 스크립트일 뿐이며, Experiential 자체의 라이선스는 upstream의 Apache-2.0을 따릅니다.
