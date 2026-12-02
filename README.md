# experiential-docker

[experientiallabs/experiential](https://github.com/experientiallabs/experiential)
(OpenAI 호환 모델 게이트웨이)을 Docker 이미지로 빌드해 GHCR에 배포하는 레포입니다.

```bash
docker pull ghcr.io/pixelzx0/experiential:latest
```

- 플랫폼: `linux/amd64`, `linux/arm64`
- 태그: `X.Y.Z`(정확한 버전), `X.Y`, `latest`
- 이미지 안의 패키지는 PyPI의 `experiential==X.Y.Z` 그대로입니다.

## 자동 빌드

| 워크플로 | 트리거 | 하는 일 |
| --- | --- | --- |
| `sync-upstream.yml` | 30분마다 / 수동 | upstream에 새 `vX.Y.Z` 릴리스가 생기고 PyPI에 올라오면 이미지를 빌드·푸시하고 이 레포에 같은 태그로 릴리스를 만듭니다. |
| `docker-publish.yml` | 이 레포에서 릴리스 게시 / 수동(`version` 입력) | 해당 버전 이미지를 빌드하고 스모크 테스트 후 푸시합니다. |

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
```

이 레포의 파일은 패키징 스크립트일 뿐이며, Experiential 자체의 라이선스는 upstream의 Apache-2.0을 따릅니다.
